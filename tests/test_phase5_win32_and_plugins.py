"""Regression tests for Phase 5: Win32 64-bit handles, process_manager, calculator DoS, and plugin lifecycle."""

import ctypes
from ctypes import wintypes
import os
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import actions  # noqa: E402
import plugin_loader  # noqa: E402
import win32_utils  # noqa: E402
from plugins import (  # noqa: E402
    calculator_converter,
    calendar_gmail,
    game_autoplay,
    process_manager,
    security_camera,
)


class _DummyFunc:
    def __init__(self):
        self.argtypes = None
        self.restype = None


class _DummyDll:
    def __init__(self, names):
        for name in names:
            setattr(self, name, _DummyFunc())


class TestWin32Prototypes(unittest.TestCase):
    def test_configure_user32_sets_64bit_hwnd_prototypes(self):
        names = [
            "GetForegroundWindow", "IsWindow", "IsWindowVisible", "IsIconic",
            "GetWindowRect", "GetClientRect", "ClientToScreen",
            "GetWindowTextLengthW", "GetWindowTextW", "GetClassNameW",
            "GetWindowThreadProcessId", "ShowWindow", "ShowWindowAsync",
            "SetForegroundWindow", "SetWindowPos", "PostMessageW",
            "EnumWindows", "GetAsyncKeyState", "MapVirtualKeyW",
            "SetCursorPos", "SendInput",
        ]
        dll = _DummyDll(names)
        win32_utils.configure_user32(dll)
        self.assertEqual(dll.GetForegroundWindow.restype, wintypes.HWND)
        self.assertEqual(dll.SetWindowPos.argtypes[0], wintypes.HWND)
        self.assertEqual(dll.SetWindowPos.argtypes[1], wintypes.HWND)
        self.assertEqual(dll.ShowWindow.argtypes[0], wintypes.HWND)
        self.assertEqual(dll.SetForegroundWindow.argtypes[0], wintypes.HWND)
        self.assertEqual(dll.PostMessageW.argtypes[0], wintypes.HWND)
        self.assertEqual(dll.GetWindowRect.argtypes[0], wintypes.HWND)
        self.assertEqual(dll.EnumWindows.argtypes[0], win32_utils.WNDENUMPROC)
        self.assertIsInstance(win32_utils.HWND_TOPMOST, wintypes.HWND)
        self.assertIsInstance(win32_utils.HWND_NOTOPMOST, wintypes.HWND)

    def test_configure_kernel32_and_shell32_prototypes(self):
        k32 = _DummyDll(["GetConsoleWindow"])
        s32 = _DummyDll(["SHEmptyRecycleBinW"])
        win32_utils.configure_kernel32(k32)
        win32_utils.configure_shell32(s32)
        self.assertEqual(k32.GetConsoleWindow.restype, wintypes.HWND)
        self.assertEqual(s32.SHEmptyRecycleBinW.restype, ctypes.c_uint32)
        self.assertEqual(s32.SHEmptyRecycleBinW.argtypes[0], wintypes.HWND)


class _FakeProc:
    def __init__(self, pid: int, name: str):
        self.pid = pid
        self.info = {"pid": pid, "name": name}
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


class TestProcessManagerSafety(unittest.TestCase):
    def test_kill_process_rejects_single_char_and_protected_names(self):
        self.assertIn("2 characters", process_manager.kill_process("a"))
        self.assertIn("critical", process_manager.kill_process("svchost").lower())
        self.assertIn("critical", process_manager.kill_process("Alyssa.exe").lower())

    def test_kill_process_no_reverse_match_and_excludes_self_and_system(self):
        procs = [
            _FakeProc(os.getpid(), "powershell.exe"),
            _FakeProc(200, "sh.exe"),
            _FakeProc(201, "svchost.exe"),
            _FakeProc(202, "explorer.exe"),
            _FakeProc(203, "Alyssa.exe"),
            _FakeProc(204, "powershell.exe"),
        ]
        with mock.patch.object(process_manager.psutil, "process_iter", return_value=procs):
            reply = process_manager.kill_process("powershell", confirmed=True)

        self.assertIn("Closed 1", reply)
        self.assertFalse(procs[0].terminated)  # own PID excluded
        self.assertFalse(procs[1].terminated)  # "sh" must NOT reverse-match "powershell"
        self.assertFalse(procs[2].terminated)
        self.assertFalse(procs[3].terminated)
        self.assertFalse(procs[4].terminated)
        self.assertTrue(procs[5].terminated)

    def test_kill_process_confirmation_lists_distinct_executables(self):
        procs = [
            _FakeProc(301, "chrome.exe"),
            _FakeProc(302, "chromedriver.exe"),
        ]
        seen = {}

        def _cb(name, desc, args):
            seen["desc"] = desc
            return False

        with mock.patch.object(process_manager.psutil, "process_iter", return_value=procs), \
                mock.patch.object(actions, "_critical_confirmation_callback", _cb):
            reply = process_manager.kill_process("chrome", confirmed=False)

        self.assertEqual(reply, "Cancelled by user.")
        self.assertIn("chrome.exe", seen["desc"])
        self.assertIn("chromedriver.exe", seen["desc"])

    def test_clean_temp_files_skips_meipass_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = os.path.join(tmp, "temp")
            outside_root = os.path.join(tmp, "outside")
            meipass_dir = os.path.join(temp_root, "_MEI12345")
            os.makedirs(meipass_dir)
            os.makedirs(outside_root)

            deletable = os.path.join(temp_root, "junk.tmp")
            protected = os.path.join(meipass_dir, "runtime.dll")
            outside_file = os.path.join(outside_root, "keep.txt")
            for p in (deletable, protected, outside_file):
                with open(p, "w", encoding="utf-8") as f:
                    f.write("data")

            link_file = os.path.join(temp_root, "link.txt")
            link_dir = os.path.join(temp_root, "link_dir")
            try:
                os.symlink(outside_file, link_file)
                os.symlink(outside_root, link_dir, target_is_directory=True)
                symlinks_created = True
            except OSError:
                symlinks_created = False

            with mock.patch.dict(os.environ, {"TEMP": temp_root, "TMP": temp_root}), \
                    mock.patch.object(sys, "_MEIPASS", meipass_dir, create=True):
                reply = process_manager.clean_temp_files(confirmed=True)

            self.assertIn("Cleaned 1", reply)
            self.assertFalse(os.path.exists(deletable))
            self.assertTrue(os.path.exists(protected))
            self.assertTrue(os.path.exists(outside_file))
            if symlinks_created:
                self.assertTrue(os.path.islink(link_file))

    def test_empty_recycle_bin_handles_signed_e_fail(self):
        fake_shell = mock.Mock()
        fake_shell.SHEmptyRecycleBinW = mock.Mock(return_value=-2147467259)  # signed 0x80004005
        with mock.patch.object(process_manager, "_shell32", fake_shell):
            reply = process_manager.empty_recycle_bin(confirmed=True)
        self.assertIn("already empty", reply.lower())


class TestCalculatorSafety(unittest.TestCase):
    def test_blocks_exponentiation_dos(self):
        reply = calculator_converter.calculate_math("9**9**9")
        self.assertIn("Couldn't calculate", reply)

    def test_blocks_bool_constants_and_huge_ast(self):
        self.assertIn("Couldn't calculate", calculator_converter.calculate_math("True + 1"))
        self.assertIn("Couldn't calculate", calculator_converter.calculate_math("1 + " * 150 + "1"))
        self.assertIn("Invalid number", calculator_converter.convert_units(True, "m", "km"))
        self.assertIn("Invalid number", calculator_converter.convert_units(float("nan"), "m", "km"))

    def test_malformed_percentage_returns_error_instead_of_raising(self):
        reply = calculator_converter.calculate_math("1.2.3% of 5")
        self.assertIn("Couldn't calculate", reply)


class TestBackgroundPluginHygiene(unittest.TestCase):
    def test_calendar_check_watch_never_runs_interactive_oauth(self):
        fake_flow_cls = mock.Mock()
        with mock.patch.object(calendar_gmail, "_GOOGLE_LIBS_AVAILABLE", True), \
                mock.patch.object(calendar_gmail, "Credentials", mock.Mock()), \
                mock.patch.object(calendar_gmail, "InstalledAppFlow", fake_flow_cls), \
                mock.patch.object(calendar_gmail, "Request", mock.Mock()), \
                mock.patch.object(calendar_gmail, "build", mock.Mock()), \
                mock.patch.object(calendar_gmail, "_load_token_info", return_value=None), \
                mock.patch.object(calendar_gmail, "_find_credentials_path", return_value="/fake/credentials.json"):
            calendar_gmail._service_cache_for_thread().clear()
            result = calendar_gmail.check_watch()

        self.assertIsNone(result)
        fake_flow_cls.from_client_secrets_file.assert_not_called()

    def test_calendar_service_cache_is_isolated_per_thread(self):
        built = []

        def _fake_build(name, version, credentials=None):
            svc = object()
            built.append((threading.get_ident(), svc))
            return svc

        results = {}

        def _worker(key):
            results[key] = calendar_gmail._get_service("calendar", "v3")

        with mock.patch.object(calendar_gmail, "_GOOGLE_LIBS_AVAILABLE", True), \
                mock.patch.object(calendar_gmail, "build", side_effect=_fake_build), \
                mock.patch.object(calendar_gmail, "_get_credentials", return_value=object()):
            t1 = threading.Thread(target=_worker, args=("t1",))
            t2 = threading.Thread(target=_worker, args=("t2",))
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertIsNotNone(results["t1"])
        self.assertIsNotNone(results["t2"])
        self.assertIsNot(results["t1"], results["t2"])

    def test_security_camera_snapshot_uses_cached_frame_when_armed(self):
        fake_cv2 = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(security_camera, "cv2", fake_cv2), \
                    mock.patch.object(security_camera, "_armed", True), \
                    mock.patch.object(security_camera, "_latest_frame", "cached-frame"), \
                    mock.patch.object(os.path, "expanduser", return_value=tmp):
                reply = security_camera.capture_camera_snapshot()

        self.assertIn("Saved a snapshot", reply)
        fake_cv2.VideoCapture.assert_not_called()
        fake_cv2.imwrite.assert_called_once()

    def test_game_autoplay_press_and_drag_always_release_on_exception(self):
        sent = []
        with mock.patch.object(game_autoplay, "_send", side_effect=lambda *args: sent.append(args)), \
                mock.patch.object(game_autoplay, "_key_event", side_effect=lambda vk, up: (vk, up)), \
                mock.patch.object(game_autoplay, "_mouse_event", side_effect=lambda flags, dx=0, dy=0: flags), \
                mock.patch.object(game_autoplay, "_move_to"), \
                mock.patch.object(game_autoplay.time, "sleep", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                game_autoplay._press([0x41], 0.1)
        self.assertEqual(sent, [((0x41, False),), ((0x41, True),)])

        sent.clear()
        calls = {"n": 0}

        def _sleep_second(_dt):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("boom")

        with mock.patch.object(game_autoplay, "_send", side_effect=lambda *args: sent.append(args)), \
                mock.patch.object(game_autoplay, "_mouse_event", side_effect=lambda flags, dx=0, dy=0: flags), \
                mock.patch.object(game_autoplay, "_move_to"), \
                mock.patch.object(game_autoplay.time, "sleep", side_effect=_sleep_second):
            with self.assertRaises(RuntimeError):
                game_autoplay._drag(0, 0, 10, 10)
        self.assertEqual(sent, [(0x0002,), (0x0004,)])

    def test_plugin_loader_calls_on_unload_before_reload(self):
        unloaded = []
        mod = types.SimpleNamespace(__name__="dummy_plugin", on_unload=lambda: unloaded.append(True))
        saved = list(plugin_loader._loaded_modules)
        try:
            plugin_loader._loaded_modules = [mod]
            with mock.patch.object(plugin_loader.config, "PLUGINS_ENABLED", False):
                plugin_loader.load_plugins()
            self.assertEqual(unloaded, [True])
        finally:
            plugin_loader._loaded_modules = saved


if __name__ == "__main__":
    unittest.main()
