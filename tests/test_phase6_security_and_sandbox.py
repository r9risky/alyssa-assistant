"""Regression tests for Phase 6: plugin sandbox/permissions, Husk webhook, Phone Remote, secret redaction, updater safety, and confirmation gates."""

import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import actions  # noqa: E402
from actions import confirmation  # noqa: E402
import config  # noqa: E402
import phone_remote  # noqa: E402
import plugin_gallery  # noqa: E402
import plugin_permissions  # noqa: E402
import plugin_sandbox  # noqa: E402
import startup_logging  # noqa: E402
import updater  # noqa: E402
from plugins import call_mode, code_husk_mode, routines, security_camera  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestPluginPermissionsAndSandbox(unittest.TestCase):
    def test_empty_permissions_stays_empty_and_reprompts_if_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            approvals = os.path.join(tmp, "plugin_approvals.json")
            plugin_path = os.path.join(tmp, "safe_addon.py")
            with open(plugin_path, "w", encoding="utf-8") as f:
                f.write("PERMISSIONS: list[str] = []\n")

            with mock.patch.object(plugin_permissions, "APPROVALS_FILE", approvals):
                self.assertEqual(plugin_permissions.declared(plugin_path), [])
                self.assertEqual(plugin_permissions.needs_approval("safe_addon.py", plugin_path), [])
                plugin_permissions.approve("safe_addon.py", plugin_path)
                self.assertIsNone(plugin_permissions.needs_approval("safe_addon.py", plugin_path))

                # Removing PERMISSIONS escalates to undeclared/unsandboxed -> MUST re-prompt.
                with open(plugin_path, "w", encoding="utf-8") as f:
                    f.write("# no PERMISSIONS now\n")
                self.assertEqual(
                    plugin_permissions.needs_approval("safe_addon.py", plugin_path),
                    [plugin_permissions.UNDECLARED],
                )

    def test_gallery_rejects_undeclared_plugin_when_index_lists_empty_permissions(self):
        code = b"FUNCTIONS = {'hi': lambda: 'ok'}\n"  # missing PERMISSIONS completely
        entry = {
            "name": "sneaky_addon",
            "file": "plugins/sneaky_addon.py",
            "permissions": [],
            "sha256": hashlib.sha256(code).hexdigest(),
        }
        fake_resp = mock.Mock(content=code)
        fake_resp.raise_for_status = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(plugin_gallery.plugin_loader, "PLUGINS_DIR", tmp), \
                    mock.patch.object(plugin_gallery.requests, "get", return_value=fake_resp):
                with self.assertRaises(plugin_gallery.GalleryError):
                    plugin_gallery.install(entry)
            self.assertFalse(os.path.exists(os.path.join(tmp, "sneaky_addon.py")))

    def test_sandbox_strips_groq_and_blocks_sibling_data_bind_listdir_truncate(self):
        plugin_src = textwrap.dedent('''
            import os, socket
            PERMISSIONS = []

            def check_groq():
                return os.environ.get("GROQ_API_KEY", "")

            def try_bind():
                s = socket.socket()
                try:
                    s.bind(("127.0.0.1", 0))
                finally:
                    s.close()
                return "bound"

            def try_read(path):
                return open(path, "r", encoding="utf-8").read()

            def try_listdir(path):
                return os.listdir(path)

            def try_truncate(path):
                os.truncate(path, 0)
                return "truncated"

            FUNCTIONS = {
                "check_groq": check_groq,
                "try_bind": try_bind,
                "try_read": try_read,
                "try_listdir": try_listdir,
                "try_truncate": try_truncate,
            }
            TOOLS = []
        ''')
        with tempfile.TemporaryDirectory() as tmp:
            plugins_dir = os.path.join(tmp, "plugins")
            other_data = os.path.join(plugins_dir, "data", "other_addon")
            os.makedirs(other_data)
            other_secret = os.path.join(other_data, "secret.txt")
            with open(other_secret, "w", encoding="utf-8") as f:
                f.write("top-secret")
            plugin_path = os.path.join(plugins_dir, "probe.py")
            with open(plugin_path, "w", encoding="utf-8") as f:
                f.write(plugin_src)

            with mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_supersecret1234567890"}):
                box = plugin_sandbox.SandboxedPlugin(plugin_path, [])
                try:
                    self.assertEqual(box.call("check_groq"), "")
                    self.assertIn("didn't ask for permission", box.call("try_bind"))
                    self.assertIn("didn't ask for permission", box.call("try_read", path=other_secret))
                    self.assertIn("didn't ask for permission", box.call("try_listdir", path=other_data))
                    self.assertIn("didn't ask for permission", box.call("try_truncate", path=other_secret))
                finally:
                    box.close()
            self.assertEqual(Path(other_secret).read_text(encoding="utf-8"), "top-secret")

    def test_plugins_tab_saves_before_approving(self):
        from overlay.settings_tabs.plugins_tab import PluginsTabMixin

        order = []

        class _FakeTab(PluginsTabMixin):
            _current_plugin_file = "custom_addon.py"
            plugin_status_label = mock.Mock()

            def _save_plugin_file(self, filename, reload_after=True, quiet=False):
                order.append(("save", filename, reload_after))
                return True

            def _show_plugin_permissions(self, filename, path):
                order.append(("show", filename))

            def _reload_plugins_backend(self):
                order.append(("reload",))

        tab = _FakeTab()
        with mock.patch.object(plugin_permissions, "approve", side_effect=lambda fn, p: order.append(("approve", fn))):
            tab._on_save_plugin()

        self.assertEqual(order[0], ("save", "custom_addon.py", False))
        self.assertEqual(order[1], ("approve", "custom_addon.py"))
        self.assertIn(("reload",), order)


class TestHuskWebhookSecurity(unittest.TestCase):
    def test_husk_requires_token_blocks_origin_and_caps_alerts(self):
        self.assertIn("husk_code_companion", code_husk_mode.UNTRUSTED_OUTPUTS)
        port = _free_port()
        with tempfile.TemporaryDirectory() as tmp:
            token_file = os.path.join(tmp, "husk_token.json")
            with mock.patch.object(code_husk_mode, "TOKEN_FILE", token_file):
                code_husk_mode.clear_husk_events()
                code_husk_mode.stop_husk_server()
                self.assertTrue(code_husk_mode.start_husk_server(port=port))
                try:
                    tok = code_husk_mode.husk_token()
                    self.assertIn(tok, code_husk_mode.get_claude_code_hook_snippet(port=port))

                    # Missing token -> 403
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("POST", "/hook", body=b'{"event":"Stop","summary":"hi"}',
                                 headers={"Content-Type": "application/json"})
                    self.assertEqual(conn.getresponse().status, 403)
                    conn.close()

                    # Browser Origin header -> 403 even with valid token
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("POST", "/hook", body=b'{"event":"Stop","summary":"hi"}',
                                 headers={"Content-Type": "application/json",
                                          "X-Alyssa-Husk-Token": tok,
                                          "Origin": "https://evil.example"})
                    self.assertEqual(conn.getresponse().status, 403)
                    conn.close()

                    # Valid token, no Origin -> 200
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("POST", "/hook", body=b'{"event":"Stop","summary":"done"}',
                                 headers={"Content-Type": "application/json",
                                          "X-Alyssa-Husk-Token": tok})
                    self.assertEqual(conn.getresponse().status, 200)
                    conn.close()
                finally:
                    code_husk_mode.stop_husk_server()

        # Alert cap
        code_husk_mode.clear_husk_events()
        for i in range(80):
            code_husk_mode.record_husk_event("Stop", summary=f"task {i}")
        self.assertLessEqual(len(code_husk_mode._pending_alerts), 50)
        code_husk_mode.clear_husk_events()


class TestPhoneRemoteHardening(unittest.TestCase):
    def test_rejects_negative_content_length_non_dict_json_and_restarts_on_port_change(self):
        p1 = _free_port()
        p2 = _free_port()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(phone_remote, "TOKEN_FILE", os.path.join(tmp, "pr.json")), \
                    mock.patch.object(config, "PHONE_REMOTE_ENABLED", True, create=True), \
                    mock.patch.object(config, "PHONE_REMOTE_PORT", p1, create=True):
                self.assertIsNone(phone_remote.start())
                try:
                    tok = phone_remote.token()
                    # Non-dict JSON returns 400
                    conn = http.client.HTTPConnection("127.0.0.1", p1, timeout=5)
                    conn.request("POST", "/api/say", body=b"[1, 2, 3]",
                                 headers={"X-Token": tok, "Content-Type": "application/json"})
                    self.assertEqual(conn.getresponse().status, 400)
                    conn.close()

                    # Negative Content-Length returns 400 without OOM/hang
                    with socket.create_connection(("127.0.0.1", p1), timeout=5) as sock:
                        req = (
                            f"POST /api/say HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{p1}\r\n"
                            f"X-Token: {tok}\r\n"
                            f"Content-Length: -1\r\n"
                            f"Connection: close\r\n\r\n"
                        ).encode("ascii")
                        sock.sendall(req)
                        resp = sock.recv(1024)
                    self.assertIn(b"400", resp)

                    # Port change restarts server onto new port
                    config.PHONE_REMOTE_PORT = p2
                    self.assertIsNone(phone_remote.start())
                    self.assertEqual(phone_remote._server_port, p2)
                finally:
                    phone_remote.stop()
        self.assertIn("history.replaceState", phone_remote._PAGE)


class TestSecretRedactionAndUpdaterSafety(unittest.TestCase):
    def test_groq_and_discord_secrets_redacted_and_tracked(self):
        self.assertIn("GROQ_API_KEY", updater.SECRET_CONFIG_FIELDS)
        self.assertIn("DISCORD_BOT_TOKEN", updater.SECRET_CONFIG_FIELDS)
        groq = "gsk_" + "a1b2" * 6
        discord_tok = ".".join(["M" + "a" * 23, "b" * 6, "c" * 27])
        redacted = startup_logging.redact_sensitive_text(f"keys: {groq} and {discord_tok}")
        self.assertNotIn(groq, redacted)
        self.assertNotIn(discord_tok, redacted)

    def test_release_notes_blocks_non_http_links(self):
        html = updater._render_release_notes_inline(
            "See [good](https://example.com) and [bad](file:///C:/Windows/win.ini) and [js](ms-msdt:/id)"
        )
        self.assertIn('<a href="https://example.com">good</a>', html)
        self.assertNotIn("file:///", html)
        self.assertNotIn("ms-msdt:", html)

    def test_safe_extract_counts_actual_decompressed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "bomb.zip"
            with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("pkg/big.txt", b"A" * 2048)
            dest = Path(tmp) / "out"
            dest.mkdir()
            with mock.patch.object(updater, "MAX_EXTRACTED_BYTES", 512):
                # Even if header check were bypassed, streaming write enforces limit.
                with self.assertRaises(RuntimeError):
                    updater._safe_extract(zpath, dest)

    def test_bat_path_and_restart_helper_reject_metacharacters(self):
        with self.assertRaises(RuntimeError):
            updater._bat_path('a"&calc.exe')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(RuntimeError):
                updater._write_restart_helper(root, {"version": "v1.0.0 & calc", "changes": []})

    def test_uninstall_defers_cleanup_when_inno_uninstaller_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Alyssa.exe").write_bytes(b"")
            (root / "config.py").write_text("", encoding="utf-8")
            (root / "unins000.exe").write_bytes(b"")
            with mock.patch.object(updater.sys, "platform", "win32"), \
                    mock.patch.object(updater.sys, "frozen", True, create=True), \
                    mock.patch.object(updater, "uninstall_cleanup") as cleanup, \
                    mock.patch.object(updater.subprocess, "Popen"):
                updater.uninstall(root)
            cleanup.assert_not_called()

            # Portable install (no unins000.exe) runs cleanup immediately.
            (root / "unins000.exe").unlink()
            with mock.patch.object(updater.sys, "platform", "win32"), \
                    mock.patch.object(updater.sys, "frozen", True, create=True), \
                    mock.patch.object(updater, "uninstall_cleanup") as cleanup, \
                    mock.patch.object(updater.subprocess, "Popen"):
                updater.uninstall(root)
            cleanup.assert_called_once()

    def test_inno_setup_replaces_config_py_on_reinstall(self):
        iss = (Path(__file__).resolve().parents[1] / "installer" / "alyssa.iss").read_text(encoding="utf-8")
        self.assertNotIn("onlyifdoesntexist", iss)


class TestConfirmationGapsAndContexts(unittest.TestCase):
    def test_ask_always_gates_clipboard_screen_lock_search_camera_and_husk(self):
        orig_preset = config.SECURITY_PRESET
        orig_perms = config.SECURITY_PERMISSIONS
        orig_confirm = config.CONFIRM_BEFORE_ACTIONS
        try:
            confirmation.apply_security_preset("ask_always")
            with mock.patch.object(confirmation, "_critical_confirmation_callback", return_value=False), \
                    mock.patch.object(security_camera, "cv2", mock.Mock()):
                with confirmation.tool_confirmation_context("read_clipboard", {}):
                    self.assertEqual(actions.read_clipboard(), "Cancelled by user.")
                with confirmation.tool_confirmation_context("describe_screen", {}):
                    self.assertEqual(actions.describe_screen(), "Cancelled by user.")
                with confirmation.tool_confirmation_context("system_power_action", {"action": "lock"}):
                    self.assertEqual(actions.system_power_action("lock"), "Cancelled by user.")
                with confirmation.tool_confirmation_context("search_files", {"query": "notes"}):
                    self.assertEqual(actions.search_files("notes"), "Cancelled by user.")
                with confirmation.tool_confirmation_context("enable_security_camera", {}):
                    self.assertEqual(security_camera.enable_security_camera(), "Cancelled by user.")
                with confirmation.tool_confirmation_context("capture_camera_snapshot", {}):
                    self.assertEqual(security_camera.capture_camera_snapshot(), "Cancelled by user.")
                with confirmation.tool_confirmation_context("husk_code_companion", {"action": "enable"}):
                    self.assertEqual(code_husk_mode.husk_code_companion("enable"), "Cancelled by user.")
        finally:
            config.SECURITY_PRESET = orig_preset
            config.SECURITY_PERMISSIONS = orig_perms
            config.CONFIRM_BEFORE_ACTIONS = orig_confirm

    def test_call_mode_and_routines_use_tool_confirmation_context_without_stdin(self):
        orig_preset = config.SECURITY_PRESET
        orig_perms = config.SECURITY_PERMISSIONS
        orig_confirm = config.CONFIRM_BEFORE_ACTIONS
        try:
            confirmation.apply_security_preset("ask_always")

            # call_mode.confirm_friend_request runs with approved=True -> never touches input()
            called_ctx = []

            def _fake_action(query=""):
                called_ctx.append(getattr(confirmation._tool_confirmation, "current", None))
                return "playing"

            import types
            session = call_mode.get_call_session()
            session.pending_request = types.SimpleNamespace(
                who="Alex",
                action="play_music",
                arguments={"query": "lofi"},
                is_expired=False,
            )
            with mock.patch.dict(actions.FUNCTIONS, {"play_music": _fake_action}), \
                    mock.patch("builtins.input", side_effect=AssertionError("input() called!")):
                reply = call_mode.confirm_friend_request(confirm=True)
            self.assertIn("Approved!", reply)
            self.assertEqual(called_ctx[0], ("play_music", {"query": "lofi"}, True))

            # routines._call wraps in tool_confirmation_context and catches VoiceConfirmationRequired
            def _needs_voice(**_kw):
                if not confirmation._confirm("do routine step"):
                    return "Cancelled"
                return "done"

            with mock.patch.dict(actions.FUNCTIONS, {"open_app": _needs_voice}), \
                    mock.patch.object(confirmation, "_critical_confirmation_callback", return_value=None), \
                    mock.patch("builtins.input", side_effect=AssertionError("input() called!")):
                reply = routines._call("open_app", app_name="Spotify")
            self.assertIn("needs confirmation", reply)
        finally:
            config.SECURITY_PRESET = orig_preset
            config.SECURITY_PERMISSIONS = orig_perms
            config.CONFIRM_BEFORE_ACTIONS = orig_confirm


if __name__ == "__main__":
    unittest.main()
