"""Regression tests for Phase 9 (H26): settings persistence, Setup Wizard, and Qt lifecycle."""

from __future__ import annotations

import builtins
import json
import os
import pathlib
import subprocess
import sys
import threading
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

import call_ears
import config
import credential_store
import overlay
import plugin_permissions
import user_settings
from overlay import app_shell, call_panel, settings_dialog, setup_wizard, theming, widgets

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _flush_qt_deletes(app: QApplication) -> None:
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_user_settings_save_does_not_wipe_on_read_error_or_corrupt_json(tmp_path):
    assert isinstance(user_settings._lock, type(threading.RLock()))

    path = tmp_path / "settings.json"
    original = {"LLM_PROVIDER": "ollama", "QUIET_MODE": True}
    path.write_text(json.dumps(original), encoding="utf-8")

    real_open = builtins.open

    def flaky_open(file, mode="r", *args, **kwargs):
        if os.fspath(file) == str(path) and "r" in mode:
            raise PermissionError("temporarily locked by antivirus")
        return real_open(file, mode, *args, **kwargs)

    with patch("builtins.open", side_effect=flaky_open):
        with pytest.raises(PermissionError):
            user_settings.save({"QUIET_MODE": False}, str(path))

    assert json.loads(path.read_text(encoding="utf-8")) == original

    # Corrupt JSON must not be silently overwritten with a single-key delta either.
    path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(OSError):
        user_settings.save({"QUIET_MODE": False}, str(path))
    assert path.read_text(encoding="utf-8") == "{corrupt"


def test_user_settings_save_rejects_secret_keys(tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        user_settings.save({"GEMINI_API_KEY": "should-never-be-saved"}, str(path))
    assert not path.exists()

    with pytest.raises(ValueError, match="DISCORD_BOT_TOKEN"):
        user_settings.save({"LLM_PROVIDER": "gemini", "DISCORD_BOT_TOKEN": "tok"}, str(path))
    assert not path.exists()


def test_setup_wizard_mic_meter_restarts_on_switch_and_stops_on_next(app):
    created_streams = []

    class _FakeStream:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started = False
            self.closed = False
            created_streams.append(self)

        def start(self):
            self.started = True

        def close(self):
            self.closed = True

    fake_sd = MagicMock()
    fake_sd.query_devices.return_value = [
        {"name": "Mic A", "max_input_channels": 1},
        {"name": "Mic B", "max_input_channels": 2},
    ]
    fake_sd.InputStream.side_effect = lambda **kw: _FakeStream(**kw)

    with patch.object(setup_wizard, "sd", fake_sd):
        wizard = setup_wizard.SetupWizard(None, {})
        try:
            wizard.mic.initializePage()
            assert len(created_streams) == 1
            assert created_streams[0].started is True
            assert wizard.mic._timer.isActive() is True

            # Switching microphones must close the old stream AND restart the meter timer.
            idx_b = wizard.mic.combo.findData("Mic B")
            assert idx_b >= 0
            wizard.mic.combo.setCurrentIndex(idx_b)
            assert len(created_streams) == 2
            assert created_streams[0].closed is True
            assert created_streams[1].started is True
            assert created_streams[1].kwargs["device"] == "Mic B"
            assert wizard.mic._timer.isActive() is True

            # Advancing past the mic page (Next -> validatePage) must stop stream and timer.
            assert wizard.mic.validatePage() is True
            assert created_streams[1].closed is True
            assert wizard.mic._stream is None
            assert wizard.mic._timer.isActive() is False
        finally:
            wizard.mic.stop_meter()
            wizard.deleteLater()
            _flush_qt_deletes(app)


def test_setup_wizard_key_check_callback_safe_after_delete(app):
    captured = []

    def fake_run_on_gui(fn):
        captured.append(fn)
        return True

    wizard = setup_wizard.SetupWizard(None, {})
    wizard.brain.key.setText("test-key-123")

    with (
        patch.object(setup_wizard, "_verify_gemini_key", return_value=(True, "ok", [])),
        patch.object(widgets, "run_on_gui_thread", side_effect=fake_run_on_gui),
        patch.object(setup_wizard.threading, "Thread") as thread_cls,
    ):
        def run_sync(target, daemon=True):
            t = MagicMock()
            t.start.side_effect = target
            return t

        thread_cls.side_effect = run_sync
        wizard.brain._check_key()

    assert len(captured) == 1
    wizard.mic.stop_meter()
    wizard.deleteLater()
    _flush_qt_deletes(app)
    assert widgets.is_qt_object_valid(wizard.brain) is False

    # Invoking the queued GUI callback after wizard deletion must not raise RuntimeError.
    captured[0]()


def test_failed_keyring_session_secret_survives_unrelated_settings_edit(app):
    orig_key = config.GEMINI_API_KEY
    orig_units = config.WEATHER_UNITS
    try:
        config.GEMINI_API_KEY = ""
        with (
            patch.object(widgets, "save_overlay_settings"),
            patch.object(overlay.ConfigDialog, "_queue_assistant_apply"),
            patch.object(overlay.ConfigDialog, "_trigger_quiet_model_fetches"),
        ):
            companion = overlay.CompanionWindow(dict(overlay.DEFAULT_OVERLAY_SETTINGS), overlay.Bridge())
            dialog = overlay.ConfigDialog(companion)

        dialog.gemini_key_edit.setText("session-secret-xyz")
        with (
            patch.object(user_settings, "save"),
            patch.object(credential_store, "set_secret", return_value=False) as set_secret,
            patch.object(settings_dialog.QMessageBox, "warning") as warn_box,
            patch("overlay.settings_tabs.assistant_tab.QMessageBox.warning") as tab_warn,
        ):
            saved = dialog._commit_credential_names({"GEMINI_API_KEY"})
            assert "GEMINI_API_KEY" not in saved
            assert config.GEMINI_API_KEY == "session-secret-xyz"
            assert dialog._original_gemini_key == ""
            assert set_secret.call_count == 1
            assert warn_box.call_count + tab_warn.call_count == 1

            # Now make an unrelated edit; the active session secret must NOT be wiped or re-warned.
            other_units = "metric" if orig_units != "metric" else "imperial"
            dialog.weather_units_combo.setCurrentIndex(dialog.weather_units_combo.findData(other_units))
            dialog._apply_assistant_live()

            assert config.GEMINI_API_KEY == "session-secret-xyz"
            assert set_secret.call_count == 1
            assert warn_box.call_count + tab_warn.call_count == 1
    finally:
        config.GEMINI_API_KEY = orig_key
        config.WEATHER_UNITS = orig_units
        dialog.close()
        companion.close()
        _flush_qt_deletes(app)


def test_call_mode_enabled_is_transient_and_syncs_call_session(app, tmp_path):
    session = call_ears.get_call_session()
    orig_call = config.CALL_MODE_ENABLED
    session.end_call()
    try:
        with (
            patch.object(widgets, "save_overlay_settings"),
            patch.object(overlay.ConfigDialog, "_queue_assistant_apply"),
            patch.object(overlay.ConfigDialog, "_trigger_quiet_model_fetches"),
        ):
            companion = overlay.CompanionWindow(dict(overlay.DEFAULT_OVERLAY_SETTINGS), overlay.Bridge())
            dialog = overlay.ConfigDialog(companion)

        with patch.object(user_settings, "save") as mock_save:
            dialog.call_mode_enabled_check.setChecked(True)
            dialog._apply_assistant_live()
            assert session.enabled is True
            assert config.CALL_MODE_ENABLED is True
            for call in mock_save.call_args_list:
                assert "CALL_MODE_ENABLED" not in call.args[0]

            dialog.call_mode_enabled_check.setChecked(False)
            dialog._apply_assistant_live()
            assert session.enabled is False
            assert config.CALL_MODE_ENABLED is False
            for call in mock_save.call_args_list:
                assert "CALL_MODE_ENABLED" not in call.args[0]

        # Even if an old settings.json contains CALL_MODE_ENABLED: true, startup must ignore it.
        legacy = tmp_path / "settings.json"
        legacy.write_text(json.dumps({"CALL_MODE_ENABLED": True}), encoding="utf-8")
        code = (
            "import user_settings;"
            f"user_settings.SETTINGS_FILE = {str(legacy)!r};"
            "import config; print(repr(config.CALL_MODE_ENABLED))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip().splitlines()[-1] == "False"
    finally:
        session.end_call()
        config.CALL_MODE_ENABLED = orig_call
        dialog.close()
        companion.close()
        _flush_qt_deletes(app)


def test_tray_menu_is_parented_to_companion_window(app):
    with patch.object(widgets, "save_overlay_settings"):
        companion = overlay.CompanionWindow(dict(overlay.DEFAULT_OVERLAY_SETTINGS), overlay.Bridge())
    try:
        with patch.object(app_shell.QSystemTrayIcon, "show"):
            tray = app_shell._build_tray_icon(companion, app)
        assert tray.parent() is companion
        assert tray.contextMenu() is not None
        assert tray.contextMenu().parent() is companion
    finally:
        companion.close()
        _flush_qt_deletes(app)


def test_theming_uses_frozen_exe_dir_and_falls_back_when_light_missing(tmp_path):
    custom_file = tmp_path / "color_themes.json"
    custom_file.write_text(
        json.dumps({
            "cyber": {
                "name": "Cyber",
                "bg": "#101010",
                "bubble_top": [10, 20, 30, 255],
            }
        }),
        encoding="utf-8",
    )
    fake_exe = str(tmp_path / "Alyssa.exe")
    with (
        patch.object(sys, "frozen", True, create=True),
        patch.object(sys, "executable", fake_exe),
    ):
        themes = theming._load_color_themes()

    assert "cyber" in themes
    assert themes["cyber"]["bubble_top"] == (10, 20, 30, 255)
    assert "light" in themes
    assert "dark" in themes


def test_settings_dialog_resize_after_plugin_tab_rebuild_does_not_crash(app, tmp_path):
    with (
        patch.object(widgets, "save_overlay_settings"),
        patch.object(overlay.ConfigDialog, "_queue_assistant_apply"),
        patch.object(overlay.ConfigDialog, "_trigger_quiet_model_fetches"),
    ):
        companion = overlay.CompanionWindow(dict(overlay.DEFAULT_OVERLAY_SETTINGS), overlay.Bridge())
        dialog = overlay.ConfigDialog(companion)

    try:
        with patch.object(settings_dialog.plugin_loader, "PLUGINS_DIR", str(tmp_path)):
            plugin_path = tmp_path / "card_panel.py"
            plugin_path.write_text(
                "from PySide6.QtWidgets import QWidget, QVBoxLayout, QLabel\n"
                "GUI_PANEL_TITLE = 'Card Panel'\n"
                "def build_gui_panel(parent):\n"
                "    w = QWidget()\n"
                "    lay = QVBoxLayout(w)\n"
                "    card, form = parent._create_card('Temp Card', 'sub')\n"
                "    form.addRow('Item:', QLabel('val'))\n"
                "    lay.addWidget(card)\n"
                "    return w\n",
                encoding="utf-8",
            )
            plugin_permissions.approve("card_panel.py", str(plugin_path))
            settings_dialog.actions.reload_plugins()
            dialog._rebuild_plugin_gui_tabs()

            # Remove the plugin, rebuild tabs, and flush DeferredDelete so C++ QFormLayout is gone.
            plugin_path.unlink()
            settings_dialog.actions.reload_plugins()
            dialog._rebuild_plugin_gui_tabs()
            _flush_qt_deletes(app)

            # Resizing across compact/wide breakpoints must not touch deleted QFormLayouts.
            dialog.resize(520, 480)
            app.processEvents()
            dialog.resize(920, 700)
            app.processEvents()
    finally:
        settings_dialog.actions.reload_plugins()
        dialog.close()
        companion.close()
        _flush_qt_deletes(app)


def test_qt_lifecycle_guards_for_deleted_dialog_call_panel_and_companion(app):
    # 1. Closed/deleted ConfigDialog: safe_emit and _refresh_discord_status must not crash.
    with (
        patch.object(widgets, "save_overlay_settings"),
        patch.object(overlay.ConfigDialog, "_queue_assistant_apply"),
        patch.object(overlay.ConfigDialog, "_trigger_quiet_model_fetches"),
    ):
        companion = overlay.CompanionWindow(dict(overlay.DEFAULT_OVERLAY_SETTINGS), overlay.Bridge())
        dialog = overlay.ConfigDialog(companion)

    dialog.show()
    dialog.close()
    _flush_qt_deletes(app)
    assert widgets.is_qt_object_valid(dialog) is False
    assert widgets.safe_emit(dialog, dialog._update_checked_signal, True, {}) is False
    dialog._refresh_discord_status()  # must return cleanly without RuntimeError

    # Verify assistant_tab binds receiver on QTimer.singleShot for Discord status refresh.
    assistant_src = (ROOT / "overlay" / "settings_tabs" / "assistant_tab.py").read_text(encoding="utf-8")
    assert "QTimer.singleShot(4000, self, self._refresh_discord_status)" in assistant_src

    # 2. Closed/deleted CallPanelWidget: listeners must detach and never raise on session updates.
    session = call_ears.get_call_session()
    session.end_call()
    panel = call_panel.CallPanelWidget(None, {"color_theme": "light"})
    assert panel._emit_caption in session._on_caption_callbacks
    panel.close()
    panel.deleteLater()
    _flush_qt_deletes(app)
    assert widgets.is_qt_object_valid(panel) is False
    assert panel._emit_caption not in session._on_caption_callbacks
    assert panel._emit_levels not in session._on_levels_callbacks
    assert panel._emit_state_changed not in session._on_state_change
    # Even calling the emitter directly after deletion must not crash.
    panel._emit_caption("Friend", "direct call after delete")
    session.post_caption("Friend", "hello after close")
    session.update_levels(0.4, 0.2, 0.8)

    # 3. CompanionWindow close/delete clears _ACTIVE_COMPANION_WINDOW.
    assert widgets.get_active_companion() is companion
    companion.close()
    assert widgets.get_active_companion() is None
    widgets._ACTIVE_COMPANION_WINDOW = companion
    companion.deleteLater()
    _flush_qt_deletes(app)
    assert widgets.is_qt_object_valid(companion) is False
    assert widgets.get_active_companion() is None
