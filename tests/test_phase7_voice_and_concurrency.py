"""Regression tests for Phase 7: main loop concurrency, single-instance lock, audio/PortAudio/Silero caching, and STT auto mode."""

import json
import os
import sys
import threading
import unittest
from unittest import mock
import uuid

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config  # noqa: E402
import main  # noqa: E402
import recorder  # noqa: E402
import transcribe  # noqa: E402
import voice_dsp  # noqa: E402
import voice_playback  # noqa: E402
import voice_synthesis  # noqa: E402
import wake_word  # noqa: E402


class TestMainConcurrencyAndSingleInstance(unittest.TestCase):
    def test_stream_command_reply_does_not_hold_speak_lock_during_llm_thinking(self):
        lock_free_during_llm = []

        def _fake_handle_command(cmd, **kwargs):
            # Another thread must be able to acquire _speak_lock while LLM/tools are thinking.
            result = []

            def _probe():
                acquired = main._speak_lock.acquire(blocking=False)
                result.append(acquired)
                if acquired:
                    main._speak_lock.release()

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=2)
            lock_free_during_llm.append(result[0])
            return "All done."

        fake_speaker = mock.Mock()
        with mock.patch.object(main.brain, "handle_command", side_effect=_fake_handle_command), \
                mock.patch.object(main.voice, "StreamingSpeaker", return_value=fake_speaker), \
                mock.patch.object(main.recorder, "listen_for_barge_in", return_value=None):
            reply, audio = main._stream_command_reply("check status")

        self.assertEqual(reply, "All done.")
        self.assertIsNone(audio)
        self.assertEqual(lock_free_during_llm, [True])

    def test_watcher_announcements_queue_while_assistant_loop_active(self):
        while not main._watcher_queue.empty():
            main._watcher_queue.get_nowait()
        spoken = []
        with mock.patch.object(main, "_assistant_loop_active", True), \
                mock.patch.object(main, "speak", side_effect=lambda text, bridge=None: spoken.append(text)):
            main._enqueue_watcher_announcement("Meeting in 5 minutes.")
            self.assertEqual(spoken, [])  # did NOT speak concurrently off watcher thread
            main._drain_watcher_announcements(None)
            self.assertEqual(spoken, ["Meeting in 5 minutes."])

    def test_single_instance_lock_blocks_second_instance_and_releases(self):
        lock_name = f"AlyssaTestLock_{uuid.uuid4().hex}"
        first = main.acquire_single_instance_lock(lock_name)
        self.assertIsNotNone(first)
        try:
            second = main.acquire_single_instance_lock(lock_name)
            self.assertIsNone(second)
        finally:
            main.release_single_instance_lock(first)

        third = main.acquire_single_instance_lock(lock_name)
        self.assertIsNotNone(third)
        main.release_single_instance_lock(third)


class TestAudioConcurrencyAndResampling(unittest.TestCase):
    def test_reinit_mixer_invalidates_cached_sounds(self):
        voice_dsp._typing_blip_sound = object()
        det = wake_word.get_wake_word_detector()
        det._chime_sound = object()
        with mock.patch.object(voice_playback, "_init_mixer_locked"), \
                mock.patch.object(voice_playback.pygame.mixer, "quit"):
            voice_playback.reinit_mixer()
        self.assertIsNone(voice_dsp._typing_blip_sound)
        self.assertIsNone(det._chime_sound)

    def test_portaudio_rescan_blocked_while_stream_tracked_and_open_stream_tracks_before_init(self):
        observed_count_at_init = []

        class _FakeStream:
            def __init__(self, **_kw):
                observed_count_at_init.append(recorder._active_streams)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with mock.patch.object(recorder.sd, "InputStream", side_effect=_FakeStream), \
                mock.patch.object(recorder.sd, "query_devices", return_value={}), \
                mock.patch.object(recorder, "_configured_input_device", return_value=None):
            with recorder._open_stream(allow_rescan=False, samplerate=16000, channels=1, dtype="int16"):
                self.assertGreaterEqual(recorder._active_streams, 1)
                with mock.patch.object(recorder.sd, "_terminate") as term:
                    self.assertFalse(recorder._rescan_portaudio_if_idle(force=True))
                    term.assert_not_called()
        self.assertEqual(observed_count_at_init, [1])

    def test_silero_vad_caches_onnx_session_across_instances(self):
        fake_session = object()
        fake_ort = mock.Mock()
        fake_ort.InferenceSession.return_value = fake_session
        with mock.patch.object(recorder, "_silero_session_cache", None), \
                mock.patch.object(recorder, "_silero_session_path", None), \
                mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}), \
                mock.patch.object(recorder.os.path, "exists", return_value=True):
            v1 = recorder.VoiceActivityDetector()
            v2 = recorder.VoiceActivityDetector()
        self.assertIs(v1._session, fake_session)
        self.assertIs(v2._session, fake_session)
        fake_ort.InferenceSession.assert_called_once()

    def test_stereo_resample_preserves_channel_separation(self):
        # Left channel = +10000, Right channel = -10000 across 240 frames @ 24kHz
        frames = np.column_stack([
            np.full(240, 10000, dtype=np.int16),
            np.full(240, -10000, dtype=np.int16),
        ])
        resampled = voice_playback._resample_pcm16(frames.tobytes(), 24000, 48000, channels=2)
        out = np.frombuffer(resampled, dtype=np.int16).reshape(-1, 2)
        self.assertEqual(len(out), 480)
        self.assertTrue(np.all(out[:, 0] > 9500))
        self.assertTrue(np.all(out[:, 1] < -9500))

    def test_eleven_realtime_tts_reconnects_when_voice_id_changes(self):
        tts = voice_synthesis._ElevenRealtimeTTS()
        conns = []

        class _FakeConn:
            def __init__(self, url):
                self.url = url
                self._closed = threading.Event()
                self.close = mock.Mock(side_effect=self._closed.set)
                self.send = mock.Mock()

            def __iter__(self):
                self._closed.wait(timeout=5)
                return iter(())

        def _fake_connect(url, **_kw):
            c = _FakeConn(url)
            conns.append(c)
            return c

        with mock.patch.object(voice_synthesis, "websocket_connect", side_effect=_fake_connect), \
                mock.patch.object(config, "ELEVENLABS_API_KEY", "key-1", create=True), \
                mock.patch.object(config, "ELEVENLABS_VOICE_ID", "voice-A", create=True), \
                mock.patch.object(config, "ELEVENLABS_MODEL", "eleven_flash_v2_5", create=True):
            try:
                tts._ensure_connected()
                self.assertEqual(len(conns), 1)
                self.assertIn("voice-A", conns[0].url)

                config.ELEVENLABS_VOICE_ID = "voice-B"
                tts._ensure_connected()
                self.assertEqual(len(conns), 2)
                self.assertIn("voice-B", conns[1].url)
                conns[0].close.assert_called_once()
            finally:
                for c in conns:
                    c._closed.set()


class TestSTTAutoAndRealtimeIsolation(unittest.TestCase):
    def test_stt_auto_never_activates_paid_elevenlabs_realtime(self):
        with mock.patch.object(config, "STT_PROVIDER", "auto", create=True), \
                mock.patch.object(config, "ELEVENLABS_API_KEY", "el-key-for-tts", create=True), \
                mock.patch.object(transcribe, "websocket_connect", mock.Mock()) as ws_connect:
            self.assertIsNone(transcribe.start_streaming())
            ws_connect.assert_not_called()

    def test_realtime_stt_isolates_concurrent_turn_and_preload_releases_lock(self):
        stt = transcribe._RealtimeSTT()
        conns = []

        class _FakeConn:
            def __init__(self, url):
                self.url = url
                self._closed = threading.Event()
                self.close = mock.Mock(side_effect=self._closed.set)
                self.send = mock.Mock()

            def __iter__(self):
                self._closed.wait(timeout=5)
                return iter(())

        def _fake_connect(url, **_kw):
            c = _FakeConn(url)
            conns.append(c)
            return c

        with mock.patch.object(transcribe, "_realtime_stt", stt), \
                mock.patch.object(transcribe, "websocket_connect", side_effect=_fake_connect), \
                mock.patch.object(config, "STT_PROVIDER", "elevenlabs_realtime", create=True), \
                mock.patch.object(config, "ELEVENLABS_API_KEY", "el-key-1", create=True), \
                mock.patch.object(config, "STT_LANGUAGE", "en", create=True):
            try:
                # preload() must not leave _turn_lock held
                self.assertIsNone(transcribe.preload())
                # First turn succeeds (reusing the open prewarmed socket)
                s1 = transcribe.start_streaming()
                self.assertIs(s1, stt)
                self.assertEqual(len(conns), 1)
                # Second concurrent caller returns None without disconnecting s1!
                self.assertIsNone(transcribe.start_streaming())
                conns[0].close.assert_not_called()
                # Finish/release allows next turn, and config change reconnects
                stt._results.put("hello")
                self.assertEqual(s1.finish(), "hello")
                config.ELEVENLABS_API_KEY = "el-key-2"
                s2 = transcribe.start_streaming()
                self.assertIs(s2, stt)
                self.assertEqual(len(conns), 2)
                conns[0].close.assert_called_once()
                stt.disconnect()
            finally:
                for c in conns:
                    c._closed.set()


if __name__ == "__main__":
    unittest.main()
