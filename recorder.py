import collections
import contextlib
import os
import queue
import sys
import threading
import time
from typing import Optional

import numpy as np
import sounddevice as sd
import webrtcvad

from config import AUDIO_SETTINGS as config
import nameutil
import transcribe
import startup_logging
import wake_word

if getattr(sys, "frozen", False):
    _BASE_DIR = os.path.dirname(sys.executable)
else:
    _BASE_DIR = os.path.dirname(__file__)


class VoiceActivityDetector:
    """Hybrid Voice Activity Detector using Silero VAD v5 with graceful WebRTC fallback."""

    def __init__(
        self,
        sample_rate: int = 16000,
        aggressiveness: int = 2,
        threshold: float = 0.50,
    ):
        self.sample_rate = sample_rate
        self.threshold = threshold
        self.engine = "webrtc"
        self._session = None
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._sr_tensor = np.array([sample_rate], dtype=np.int64)
        self._context = np.zeros(self._context_size, dtype=np.float32)
        self._webrtc_vad = webrtcvad.Vad(aggressiveness)

        configured_engine = str(getattr(config, "VAD_ENGINE", "auto") or "auto").strip().lower()
        if configured_engine != "webrtc":
            self._try_init_silero()

    def _try_init_silero(self):
        try:
            candidates = [
                os.path.join(_BASE_DIR, "assets", "silero_vad.onnx"),
                os.path.join(os.path.dirname(__file__), "assets", "silero_vad.onnx"),
            ]
            model_path = next((p for p in candidates if os.path.exists(p)), None)
            if model_path is not None:
                self._session = _get_cached_silero_session(model_path)
                self.engine = "silero"
        except Exception:
            self.engine = "webrtc"

    @property
    def _window(self) -> int:
        return 512 if self.sample_rate == 16000 else 256

    @property
    def _context_size(self) -> int:
        # Silero v5 expects the tail of the previous window prepended to each
        # window (64 samples @16kHz, 32 @8kHz). Without it, the model scores
        # real speech near 0.0 and nothing ever triggers.
        return 64 if self.sample_rate == 16000 else 32

    def reset(self):
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(self._context_size, dtype=np.float32)

    def _silero_prob(self, window: np.ndarray) -> float:
        if getattr(self, "_context", None) is None or self._context.size != self._context_size:
            self._context = np.zeros(self._context_size, dtype=np.float32)
        input_tensor = np.concatenate([self._context, window])[np.newaxis, :]
        out, self._state = self._session.run(
            None,
            {"input": input_tensor, "state": self._state, "sr": self._sr_tensor},
        )
        self._context = window[-self._context_size:].copy()
        return float(out[0][0])

    def is_speech(self, chunk_pcm: np.ndarray | bytes) -> bool:
        if self.engine == "silero" and self._session is not None:
            try:
                if isinstance(chunk_pcm, bytes):
                    samples = np.frombuffer(chunk_pcm, dtype=np.int16).astype(np.float32) / 32768.0
                else:
                    samples = (
                        chunk_pcm.astype(np.float32) / 32768.0
                        if chunk_pcm.dtype == np.int16
                        else chunk_pcm.astype(np.float32)
                    )
                samples = samples.reshape(-1)

                window = self._window
                if samples.size < window:
                    padded = np.zeros(window, dtype=np.float32)
                    padded[: samples.size] = samples
                    samples = padded
                # Run every full window so the recurrent state/context stay continuous.
                usable = samples.size - (samples.size % window)
                prob = 0.0
                for start in range(0, usable, window):
                    prob = max(prob, self._silero_prob(samples[start:start + window]))
                thresh = float(getattr(config, "SILERO_VAD_THRESHOLD", self.threshold))
                return prob >= thresh
            except Exception as e:
                startup_logging.warn_once("silero VAD", e)

        # WebRTC VAD fallback (requires 10/20/30ms frames of int16 PCM)
        if isinstance(chunk_pcm, np.ndarray):
            pcm_bytes = chunk_pcm.astype(np.int16).tobytes()
        else:
            pcm_bytes = chunk_pcm
        usable_bytes = min(len(pcm_bytes), 960)
        usable_bytes = usable_bytes - (usable_bytes % 320)
        if usable_bytes < 320:
            return False
        return self._webrtc_vad.is_speech(pcm_bytes[:usable_bytes], self.sample_rate)


_silero_session_lock = threading.Lock()
_silero_session_cache = None
_silero_session_path = None


def _get_cached_silero_session(model_path: str):
    global _silero_session_cache, _silero_session_path
    with _silero_session_lock:
        if _silero_session_cache is not None and _silero_session_path == model_path:
            return _silero_session_cache
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(
            model_path,
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        _silero_session_cache = session
        _silero_session_path = model_path
        return session


class _SileroSessionMixin:
    pass


# Extra wait past MAX_RECORD_SECONDS before treating a mic read as hung.
_WATCHDOG_GRACE_SECONDS = 5.0

# Serializes PortAudio re-init across reaper threads (see _reap_and_recover).
_recovery_lock = threading.Lock()

# Open PortAudio stream count (input + output) across all threads. A stalled worker's
# stream stays counted until closed. _reap_and_recover / _rescan_portaudio_if_idle
# wait for zero before calling sd._terminate().
_active_streams = 0
_active_streams_lock = threading.Lock()


@contextlib.contextmanager
def track_portaudio_stream():
    """Increment _active_streams before creating a PortAudio stream and decrement after close."""
    global _active_streams
    with _active_streams_lock:
        _active_streams += 1
    try:
        yield
    finally:
        with _active_streams_lock:
            _active_streams = max(0, _active_streams - 1)


# First lookup only: retry the configured mic for this long (USB/BT may
# not have re-paired yet at logon). Later disappearances fail immediately.
_STARTUP_DEVICE_WAIT_SECONDS = 20.0
_startup_device_wait_used = False


_RESCAN_MIN_INTERVAL_SECONDS = 30.0
_last_rescan = 0.0


def _rescan_portaudio_if_idle(force: bool = False) -> bool:
    """Reset PortAudio so it sees devices plugged in since startup. Only while no
    input or output stream is open: resetting under a live stream gave 'Invalid stream pointer'
    errors and could hang the mic for good. At most once per 30s unless forced."""
    global _last_rescan
    now = time.monotonic()
    if not force and now - _last_rescan < _RESCAN_MIN_INTERVAL_SECONDS:
        return False
    with _recovery_lock:
        with _active_streams_lock:
            if _active_streams:
                return False
            _last_rescan = now
            try:
                sd._terminate()
                sd._initialize()
                return True
            except Exception as e:
                print(f"(device re-scan failed: {e})")
                return False


def _find_configured_device(needle):
    """First input index whose name matches *needle*. Prefers
    check_input_settings() success (1-channel or stereo fallback); falls back to the first name match if
    every variant fails (Windows lists the same device per host API)."""
    fallback = None
    try:
        devices = sd.query_devices()
    except Exception:
        devices = []
    for index, device in enumerate(devices):
        dev_name = device.get("name", "")
        max_ch = int(device.get("max_input_channels", 0))
        if max_ch <= 0 or (needle not in dev_name.lower() and dev_name.lower() not in needle):
            continue
        if fallback is None:
            fallback = index
        try:
            sd.check_input_settings(
                device=index, channels=1, dtype="int16", samplerate=config.SAMPLE_RATE
            )
            return index
        except Exception:
            pass
        # USB microphones & audio interfaces often reject 1-channel queries but support 2-channel
        try:
            test_ch = min(2, max_ch)
            sd.check_input_settings(
                device=index, channels=test_ch, dtype="int16", samplerate=config.SAMPLE_RATE
            )
            return index
        except Exception:
            pass
        # Native hardware sample rate fallback (e.g. 48000 or 44100 on WASAPI / Bluetooth)
        def_sr = int(round(float(device.get("default_samplerate", 0))))
        if def_sr and def_sr != config.SAMPLE_RATE:
            try:
                sd.check_input_settings(
                    device=index, channels=min(2, max_ch), dtype="int16", samplerate=def_sr
                )
                return index
            except Exception:
                continue
    return fallback


def _configured_input_device(allow_rescan: bool = True):
    """Return the first compatible input whose name matches the setting.
    allow_rescan=False never resets PortAudio (the barge-in listener runs next to other streams)."""
    configured = getattr(config, "MICROPHONE_DEVICE", None)
    if not configured or str(configured).lower() == "default":
        return None
    if isinstance(configured, int):
        return configured

    needle = str(configured).lower()
    index = _find_configured_device(needle)
    if index is not None:
        return index

    global _startup_device_wait_used
    if allow_rescan and not _startup_device_wait_used:
        _startup_device_wait_used = True
        deadline = time.time() + _STARTUP_DEVICE_WAIT_SECONDS
        print(
            f"(Microphone {configured!r} not found yet - retrying for up "
            f"to {_STARTUP_DEVICE_WAIT_SECONDS:.0f}s in case it's still "
            "reconnecting after startup...)"
        )
        while time.time() < deadline:
            time.sleep(1.0)
            # Re-scan PortAudio's device list — query_devices() alone only
            # reflects devices seen at init.
            _rescan_portaudio_if_idle(force=True)
            index = _find_configured_device(needle)
            if index is not None:
                print(f"(Found microphone {configured!r} after waiting.)")
                return index
        print(
            f"(Gave up waiting for microphone {configured!r} after "
            f"{_STARTUP_DEVICE_WAIT_SECONDS:.0f}s.)"
        )
    elif allow_rescan and _rescan_portaudio_if_idle():
        # The mic may have been plugged in or picked after startup.
        index = _find_configured_device(needle)
        if index is not None:
            return index

    print(f"(Microphone {configured!r} not found, falling back to default recording device)")
    return None


class _DownmixingStream:
    """Wraps an InputStream to transparently downmix multi-channel audio to mono."""

    def __init__(self, raw_stream):
        self._raw = raw_stream

    def read(self, frames):
        data, overflow = self._raw.read(frames)
        if hasattr(data, "ndim") and data.ndim > 1 and data.shape[1] > 1:
            data = data.astype(np.int32).mean(axis=1).astype(data.dtype)
        return data, overflow

    def __enter__(self):
        self._raw.__enter__()
        return self

    def __exit__(self, *args):
        return self._raw.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._raw, name)


class _ResamplingStream:
    """Wraps an InputStream running at a native sample rate (e.g. 44100 or 48000 Hz)
    and downsamples/downmixes on read to 16000 Hz mono int16 PCM."""

    def __init__(self, raw_stream, in_rate: int, out_rate: int = 16000):
        self._raw = raw_stream
        self._in_rate = int(in_rate)
        self._out_rate = int(out_rate)

    def read(self, frames):
        frames_in = max(1, int(round(frames * self._in_rate / self._out_rate)))
        data, overflow = self._raw.read(frames_in)
        if hasattr(data, "ndim") and data.ndim > 1 and data.shape[1] > 1:
            data = data.astype(np.int32).mean(axis=1).astype(data.dtype)
        data = np.asarray(data).flatten()
        if data.size == 0:
            return np.zeros(frames, dtype=np.int16), overflow
        if self._in_rate == self._out_rate:
            return data[:frames], overflow
        idx = np.linspace(0, data.size - 1, frames, dtype=np.float32)
        resampled = np.interp(
            idx, np.arange(data.size, dtype=np.float32), data.astype(np.float32)
        ).astype(np.int16)
        return resampled, overflow

    def __enter__(self):
        self._raw.__enter__()
        return self

    def __exit__(self, *args):
        return self._raw.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._raw, name)


@contextlib.contextmanager
def _open_stream(allow_rescan: bool = True, **kwargs):
    """sd.InputStream(**kwargs), tracked so _reap_and_recover knows if any stream is live.
    Automatically falls back to stereo/multichannel (downmixed to mono) and native sample rates
    (resampled to 16kHz) if requested settings are rejected by the hardware.
    """
    global _active_streams
    if "device" not in kwargs:
        kwargs["device"] = _configured_input_device(allow_rescan=allow_rescan)
    req_rate = kwargs.get("samplerate", config.SAMPLE_RATE)
    req_channels = kwargs.get("channels", 1)

    dev_info = {}
    try:
        target_dev = kwargs.get("device")
        raw_info = (
            sd.query_devices(target_dev)
            if target_dev is not None
            else sd.query_devices(kind="input")
        )
        if isinstance(raw_info, dict):
            dev_info = raw_info
        elif isinstance(raw_info, list) and isinstance(target_dev, int) and 0 <= target_dev < len(raw_info) and isinstance(raw_info[target_dev], dict):
            dev_info = raw_info[target_dev]
    except Exception:
        pass

    native_rate = (
        int(round(float(dev_info.get("default_samplerate", req_rate))))
        if dev_info
        else req_rate
    )
    native_channels = (
        int(dev_info.get("max_input_channels", req_channels))
        if dev_info
        else req_channels
    )

    with track_portaudio_stream():
        stream = None
        try:
            stream = sd.InputStream(**kwargs)
        except Exception as e_initial:
            last_exc = e_initial
            # Try stereo @ requested sample rate
            if req_channels == 1:
                try:
                    stereo_kwargs = dict(kwargs)
                    stereo_kwargs["channels"] = 2
                    raw = sd.InputStream(**stereo_kwargs)
                    stream = _DownmixingStream(raw)
                except Exception as e:
                    last_exc = e

            # Try multi-channel @ requested sample rate
            if stream is None and native_channels > 2:
                try:
                    multi_kwargs = dict(kwargs)
                    multi_kwargs["channels"] = native_channels
                    raw = sd.InputStream(**multi_kwargs)
                    stream = _DownmixingStream(raw)
                except Exception as e:
                    last_exc = e

            # Try native hardware sample rate (e.g. 48000 or 44100 Hz on WASAPI / Bluetooth)
            if stream is None and native_rate != req_rate:
                for ch in [req_channels, min(2, max(1, native_channels)), native_channels]:
                    try:
                        resamp_kwargs = dict(kwargs)
                        resamp_kwargs["samplerate"] = native_rate
                        resamp_kwargs["channels"] = ch
                        raw = sd.InputStream(**resamp_kwargs)
                        stream = _ResamplingStream(raw, in_rate=native_rate, out_rate=req_rate)
                        break
                    except Exception as e:
                        last_exc = e

            if stream is None:
                raise last_exc

        with stream as s:
            yield s


_last_wake_word_triggered = False

# Push-to-talk: the talk hotkey sets this; record_command consumes it.
_talk_request = threading.Event()
_PUSH_TO_TALK_POLL_SECONDS = 0.25
_MIC_ERROR_BACKOFF_SECONDS = 1.0
_MIC_ERRORS_BEFORE_RESET = 2
_consecutive_mic_errors = 0


def request_push_to_talk() -> None:
    """Arm the next listening pass (talk hotkey). Bypasses wake-word gating."""
    _talk_request.set()


def was_wake_word_triggered() -> bool:
    """True if the most recent recording was triggered via the wake word detector."""
    return bool(_last_wake_word_triggered)


# Adaptive silence (ADAPTIVE_SILENCE_* in config). Session-only WPS EMA;
# resets to the config default on restart.
_rate_lock = threading.Lock()
_words_per_second_ema = None  # None until we have at least one real sample
_FRAME_MS = 32  # 32ms matches 512 samples at 16kHz for Silero VAD v5 and WebRTC fallback
_last_speech_frames = 0  # from the most recent recording; read by update_speaking_rate()


def _current_silence_seconds() -> float:
    """Silence-before-done threshold for the next recording, from the WPS EMA.
    Falls back to config.SILENCE_SECONDS if adaptive is off or no sample yet."""
    if not getattr(config, "ADAPTIVE_SILENCE_ENABLED", True):
        return config.SILENCE_SECONDS

    with _rate_lock:
        wps = _words_per_second_ema
    if wps is None:
        return config.SILENCE_SECONDS

    slow_wps = getattr(config, "ADAPTIVE_SILENCE_SLOW_WPS", 1.3)
    fast_wps = getattr(config, "ADAPTIVE_SILENCE_FAST_WPS", 3.3)
    min_seconds = getattr(config, "ADAPTIVE_SILENCE_MIN_SECONDS", 0.45)
    max_seconds = getattr(config, "ADAPTIVE_SILENCE_MAX_SECONDS", 1.6)
    slow_value = min(config.SILENCE_SECONDS * 1.2, max_seconds)
    fast_value = min_seconds

    if wps <= slow_wps:
        return slow_value
    if wps >= fast_wps:
        return fast_value

    # Linear interpolation between the slow and fast reference points.
    t = (wps - slow_wps) / (fast_wps - slow_wps)
    return slow_value + t * (fast_value - slow_value)


def update_speaking_rate(word_count: int) -> None:
    """After transcribing, pass Whisper's word count to refine the WPS EMA.
    No-op if adaptive timing is disabled."""
    global _words_per_second_ema

    with _rate_lock:
        speech_frames = _last_speech_frames
    if word_count <= 0 or speech_frames <= 0:
        return  # nothing usable (e.g. a hallucinated/empty transcript)

    speech_seconds = speech_frames * _FRAME_MS / 1000.0
    if speech_seconds < 0.5:
        return  # too short a sample to trust (e.g. a bare "yes")

    sample_wps = word_count / speech_seconds
    # Clamp bogus samples (VAD noise / hallucination) so one shot can't swing the EMA.
    sample_wps = max(0.3, min(sample_wps, 6.0))

    alpha = getattr(config, "ADAPTIVE_SILENCE_EMA_ALPHA", 0.3)
    with _rate_lock:
        if _words_per_second_ema is None:
            _words_per_second_ema = sample_wps
        else:
            _words_per_second_ema = alpha * sample_wps + (1 - alpha) * _words_per_second_ema


def _record_command_blocking(
    result_q: "queue.Queue",
    text_queue: "Optional[queue.Queue]" = None,
    bypass_wake_word: bool = False,
) -> None:
    """Blocking record on a worker so the caller can timeout (see record_command).
    Puts (audio_or_None, error_or_None) on result_q, or never returns if stream.read() hangs.

    If text_queue is given (typed chat), abandon the pass as soon as a message arrives."""
    global _last_wake_word_triggered
    _last_wake_word_triggered = False
    try:
        vad = VoiceActivityDetector(
            sample_rate=config.SAMPLE_RATE,
            aggressiveness=getattr(config, "VAD_AGGRESSIVENESS", 2),
            threshold=float(getattr(config, "SILERO_VAD_THRESHOLD", 0.50)),
        )
        frame_ms = _FRAME_MS
        frame_size = int(config.SAMPLE_RATE * frame_ms / 1000)

        silence_seconds = _current_silence_seconds()
        silence_frames_needed = int(silence_seconds * 1000 / frame_ms)
        max_frames = int(config.MAX_RECORD_SECONDS * 1000 / frame_ms)
        # Require a short run of speech frames, not one blip (click/cough).
        min_speech_frames = max(
            1, int(getattr(config, "MIN_SPEECH_MS", 120) / frame_ms)
        )
        pre_roll_ms = int(getattr(config, "PRE_ROLL_BUFFER_MS", 400))
        pre_roll_limit = max(2, int(pre_roll_ms / frame_ms))
        pre_roll_frames = collections.deque(maxlen=pre_roll_limit)

        wake_mode = str(getattr(config, "WAKE_WORD_MODE", "always_listening") or "always_listening").lower()
        use_wake_word = (not bypass_wake_word) and (wake_mode == "wake_word")
        if (not bypass_wake_word) and (wake_mode == "push_to_talk"):
            result_q.put((None, None))
            return

        ww_detector = wake_word.get_wake_word_detector() if use_wake_word else None
        if ww_detector is not None and not ww_detector.has_model:
            # The built-in acoustic heuristic fires on almost any /s/ sound and its
            # trigger skips the name check, so random speech became commands. Without
            # a trained ONNX model, record on VAD and let main.py require the name.
            ww_detector = None
        if ww_detector is not None:
            ww_detector.reset()

        if getattr(config, "DEBUG_PRINT_TRANSCRIPTS", True):
            mode_str = f"Wake-word: {config.WAKE_WORD_NAME}" if use_wake_word else f"Listen mode: {wake_mode}"
            print(
                f"({mode_str} | VAD: {vad.engine.upper()} | Pause threshold: {silence_seconds:.2f}s | "
                f"Pre-roll: {pre_roll_ms}ms)"
            )
        if use_wake_word:
            print(f"Waiting for wake word ('{config.WAKE_WORD_NAME}')...")
        else:
            print("Listening for your command...")

        frames = []
        silent_run = 0
        speech_run = 0
        heard_speech = False
        total_speech_frames = 0
        streaming_stt = transcribe.start_streaming()
        stt_frames = []
        # Start transcribing halfway through the end-of-speech pause, so the text
        # is usually ready the moment recording stops instead of starting then.
        early_at = max(1, silence_frames_needed // 2)
        early_job = None

        with _open_stream(
            samplerate=config.SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=frame_size,
        ) as stream:
            for _ in range(max_frames):
                if text_queue is not None and not text_queue.empty():
                    # Typed message — stop now (heard_speech stays False); drop partial audio.
                    print("Typed message arrived - pausing mic listen.")
                    break

                chunk, _ = stream.read(frame_size)
                chunk = chunk.flatten()
                is_speech = vad.is_speech(chunk)

                if not heard_speech:
                    pre_roll_frames.append(chunk)
                    if use_wake_word and ww_detector is not None:
                        triggered, score = ww_detector.process_frame(chunk)
                        if triggered:
                            _last_wake_word_triggered = True
                            heard_speech = True
                            frames = list(pre_roll_frames)
                            total_speech_frames = len(frames)
                            ww_detector.play_chime()
                            if getattr(config, "DEBUG_PRINT_TRANSCRIPTS", True):
                                print(f"(Wake word detected, confidence: {score:.2f} - recording command...)")
                            if streaming_stt is not None:
                                try:
                                    streaming_stt.send(np.concatenate(frames).tobytes())
                                except Exception as e:
                                    streaming_stt.disconnect()
                                    streaming_stt = None
                    if not heard_speech:
                        # VAD start in every mode; in wake-word mode main.py then only
                        # acts if the transcript contains her name.
                        if is_speech:
                            speech_run += 1
                            if speech_run >= min_speech_frames:
                                heard_speech = True
                                frames = list(pre_roll_frames)
                                total_speech_frames = speech_run
                                if streaming_stt is not None:
                                    try:
                                        streaming_stt.send(np.concatenate(frames).tobytes())
                                    except Exception as e:
                                        print(f"(realtime STT stream failed, using local Whisper: {e})")
                                        streaming_stt.disconnect()
                                        streaming_stt = None
                        else:
                            speech_run = 0
                else:
                    frames.append(chunk)
                    if streaming_stt is not None:
                        stt_frames.append(chunk)
                        if len(stt_frames) >= 4:  # ~128 ms
                            try:
                                streaming_stt.send(np.concatenate(stt_frames).tobytes())
                                stt_frames.clear()
                            except Exception as e:
                                print(f"(realtime STT stream failed, using local Whisper: {e})")
                                streaming_stt.disconnect()
                                streaming_stt = None

                    if is_speech:
                        speech_run += 1
                        silent_run = 0
                        total_speech_frames += 1
                        early_job = None  # you kept talking; that guess is stale
                    else:
                        silent_run += 1
                        speech_run = 0
                        if silent_run == early_at and streaming_stt is None:
                            early_job = _start_early_transcription(frames)

                    if silent_run >= silence_frames_needed:
                        break

        print("Done listening.")

        if streaming_stt is not None:
            try:
                if stt_frames:
                    streaming_stt.send(np.concatenate(stt_frames).tobytes())
                streamed_text = streaming_stt.finish()
                if heard_speech and streamed_text:
                    transcribe.cache_streaming_transcript(streamed_text)
            except Exception as e:
                print(f"(realtime STT finalization failed, using local Whisper: {e})")
                streaming_stt.disconnect()

        if not heard_speech or not frames:
            result_q.put((None, None))
            return

        global _last_speech_frames
        with _rate_lock:
            _last_speech_frames = total_speech_frames

        if early_job is not None:
            transcribe.set_early_transcript(*early_job)

        audio = np.concatenate(frames).astype(np.float32) / 32768.0
        result_q.put((audio, None))
    except Exception as e:
        result_q.put((None, e))


def _start_early_transcription(frames):
    """Transcribe `frames` on a worker. Returns (thread, result list) where the
    list gets the text once done; an empty list means it failed or timed out."""
    audio = np.concatenate(frames).astype(np.float32) / 32768.0
    result = []

    def run():
        try:
            text = transcribe._transcribe_impl(audio)
            if text:
                result.append(text)
        except Exception as e:
            print(f"(early transcription failed, transcribing normally: {e})")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def last_speech_seconds() -> float:
    """How much speech (by VAD) the most recent recording held."""
    with _rate_lock:
        return _last_speech_frames * _FRAME_MS / 1000.0


def listen_for_barge_in(
    stop_speaking_event: threading.Event,
    playback_done_event: threading.Event,
    text_queue: "Optional[queue.Queue]" = None,
) -> Optional[np.ndarray]:
    """Listens for speech interruptions while assistant TTS is playing."""
    if not getattr(config, "ALLOW_INTERRUPTIONS", True):
        return None

    require_name = getattr(config, "BARGE_IN_REQUIRE_NAME", True)
    global _last_speech_frames

    try:
        vad = VoiceActivityDetector(
            sample_rate=config.SAMPLE_RATE,
            aggressiveness=getattr(config, "BARGE_IN_VAD_AGGRESSIVENESS", 3),
            threshold=float(getattr(config, "SILERO_VAD_THRESHOLD", 0.55)),
        )
        frame_ms = _FRAME_MS
        frame_size = int(config.SAMPLE_RATE * frame_ms / 1000)
        min_speech_frames = max(
            1, int(getattr(config, "BARGE_IN_MIN_SPEECH_MS", 150) / frame_ms)
        )
        silence_seconds = _current_silence_seconds()
        silence_frames_needed = int(silence_seconds * 1000 / frame_ms)
        max_frames = int(config.MAX_RECORD_SECONDS * 1000 / frame_ms)
        pre_roll_ms = int(getattr(config, "PRE_ROLL_BUFFER_MS", 400))
        pre_roll_limit = max(2, int(pre_roll_ms / frame_ms))

        with _open_stream(
            allow_rescan=False,
            samplerate=config.SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=frame_size,
        ) as stream:
            # With BARGE_IN_REQUIRE_NAME, speech without her name doesn't
            # stop her — retry while she's still talking.
            while not playback_done_event.is_set():
                # Phase 1: wait for enough sustained speech with circular pre-roll buffer.
                frames = []
                pre_roll_frames = collections.deque(maxlen=pre_roll_limit)
                speech_run = 0
                triggered = False
                vad.reset()

                while not playback_done_event.is_set():
                    if text_queue is not None and not text_queue.empty():
                        stop_speaking_event.set()
                        return None
                    chunk, _ = stream.read(frame_size)
                    chunk = chunk.flatten()
                    pre_roll_frames.append(chunk)
                    is_speech = vad.is_speech(chunk)
                    if is_speech:
                        speech_run += 1
                        if speech_run >= min_speech_frames:
                            triggered = True
                            frames = list(pre_roll_frames)
                            if not require_name:
                                # Any sustained speech stops her immediately.
                                stop_speaking_event.set()
                                print("(Interrupted - listening...)")
                            break
                    else:
                        speech_run = 0

                if not triggered:
                    return None  # she finished speaking (or a typed msg arrived) before you cut in

                # Phase 2: keep recording until pause, preserving pre-roll frames.
                streaming_stt = transcribe.start_streaming()
                if streaming_stt is not None and frames:
                    try:
                        streaming_stt.send(np.concatenate(frames).tobytes())
                    except Exception:
                        streaming_stt.disconnect()
                        streaming_stt = None
                silent_run = 0
                total_speech_frames = speech_run
                for _ in range(max_frames):
                    if require_name and playback_done_event.is_set():
                        # She stopped on her own, so there's nothing left to interrupt. Recording
                        # on held a second mic stream (and Whisper) next to the next listen.
                        break
                    chunk, _ = stream.read(frame_size)
                    chunk = chunk.flatten()
                    frames.append(chunk)
                    if streaming_stt is not None:
                        try:
                            streaming_stt.send(chunk.tobytes())
                        except Exception:
                            streaming_stt.disconnect()
                            streaming_stt = None
                    if vad.is_speech(chunk):
                        silent_run = 0
                        total_speech_frames += 1
                    else:
                        silent_run += 1
                    if silent_run >= silence_frames_needed:
                        break

                if require_name and playback_done_event.is_set():
                    if streaming_stt is not None:
                        streaming_stt.disconnect()
                    return None
                if not frames:
                    continue

                audio = np.concatenate(frames).astype(np.float32) / 32768.0
                if streaming_stt is not None:
                    try:
                        streamed_text = streaming_stt.finish()
                        if streamed_text:
                            transcribe.cache_streaming_transcript(streamed_text)
                    except Exception:
                        streaming_stt.disconnect()

                if not require_name:
                    with _rate_lock:
                        _last_speech_frames = total_speech_frames
                    return audio

                # Phrase-gated: only interrupt if name + "stop" were said.
                heard = transcribe.transcribe(audio)
                if nameutil.is_stop_request(heard):
                    stop_speaking_event.set()
                    print(f"(Interrupted - heard stop request for {config.ASSISTANT_NAME!r})")
                    with _rate_lock:
                        _last_speech_frames = total_speech_frames
                    return audio

                print(f"(Heard {heard!r} while talking - not a stop request, continuing)")
                # Loop back and keep watching, as long as she's still talking.

            return None  # she finished talking without a stop request
    except Exception as e:
        print(f"(barge-in listener failed, continuing without it: {e})")
        return None


def _reap_and_recover(worker: threading.Thread) -> None:
    """After a stalled mic read is abandoned. Daemon thread.

    Must NOT call sd._terminate()/_initialize() while ANY stream is open —
    the outer loop opens fresh streams immediately. Racing PortAudio teardown
    against a live stream corrupts the heap. Wait for the worker to finish,
    then _active_streams == 0, before touching global state. If the device is
    gone forever this waits forever, harmlessly, in the background."""
    worker.join()
    while not _rescan_portaudio_if_idle(force=True):
        time.sleep(0.2)


def record_command(
    text_queue: "Optional[queue.Queue]" = None,
    bypass_wake_word: bool = False,
) -> Optional[np.ndarray]:
    """Record audio as float32 for Whisper, or None if no speech / mic hung /
    a typed message arrived on text_queue.

    Worker-thread timeout: sd.InputStream.read() can block forever. If it
    doesn't return within MAX_RECORD_SECONDS + grace, give up; a reaper
    thread waits for the stalled read before PortAudio re-scan
    (see _reap_and_recover — must not happen while any stream is open).

    text_queue: typed-chat queue; a message interrupts an in-progress listen."""
    wake_mode = str(getattr(config, "WAKE_WORD_MODE", "always_listening") or "always_listening").lower()
    if wake_mode == "push_to_talk" and not bypass_wake_word:
        # Wait briefly for the talk hotkey instead of returning instantly
        # (which spun the main loop and never opened the mic).
        if not _talk_request.wait(_PUSH_TO_TALK_POLL_SECONDS):
            return None
        _talk_request.clear()
        bypass_wake_word = True
        print("(Push-to-talk: listening...)")
    elif _talk_request.is_set():
        # Talk hotkey in wake-word mode: skip the wake word for this pass.
        _talk_request.clear()
        bypass_wake_word = True

    timeout = config.MAX_RECORD_SECONDS + _WATCHDOG_GRACE_SECONDS

    result_q: "queue.Queue" = queue.Queue(maxsize=1)
    worker = threading.Thread(
        target=_record_command_blocking,
        args=(result_q, text_queue, bypass_wake_word),
        daemon=True,
    )
    worker.start()
    worker.join(timeout)

    if worker.is_alive():
        print(
            f"WARNING: Mic read didn't return within {timeout:.0f}s - the "
            "audio device may have stalled (disconnected, reclaimed by "
            "another app, driver hiccup). Giving up on this listening pass; "
            "the stuck thread will be abandoned in the background since "
            "PortAudio gives no safe way to force it to stop mid-read. "
            "Device recovery will happen once that thread actually finishes."
        )
        # Do NOT touch PortAudio here — worker may still be in stream.read();
        # hand recovery to a reaper that waits first (see _reap_and_recover).
        threading.Thread(
            target=_reap_and_recover, args=(worker,), daemon=True
        ).start()
        return None

    global _consecutive_mic_errors
    audio, error = result_q.get()
    if error is not None:
        _consecutive_mic_errors += 1
        print(f"(Microphone recording encountered error: {error}, retrying...)")
        # Back off: an instant None spun the main loop at full speed (and flooded
        # the log) whenever the mic failed to open.
        time.sleep(_MIC_ERROR_BACKOFF_SECONDS)
        if _consecutive_mic_errors >= _MIC_ERRORS_BEFORE_RESET:
            # A broken PortAudio state ("Invalid stream pointer") never heals by
            # itself; she stayed deaf until restarted. Reset it once nothing is open.
            if _rescan_portaudio_if_idle(force=True):
                print("(Reset the audio system after repeated microphone errors.)")
                _consecutive_mic_errors = 0
        return None
    _consecutive_mic_errors = 0
    return audio
