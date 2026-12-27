"""
Webcam/IP-camera motion detection. Off by default.

Arm/disarm via enable/disable; capture_camera_snapshot saves one local
image to Pictures. Never records or uploads footage.

Motion polling runs on a dedicated thread (faster than the shared watcher).
check_watch() turns the motion flag into a spoken alert with cooldown.
Requires opencv-python.
"""
import os
import sys
import threading
import time

try:
    import cv2
except ImportError:
    cv2 = None

# 0 = default webcam, or an RTSP/HTTP URL string.
CAMERA_SOURCE = 0

MOTION_THRESHOLD = 25          # per-pixel frame-diff sensitivity (lower = more sensitive)
MOTION_MIN_AREA_FRACTION = 0.02  # fraction of frame that must change to count as "motion"
ALERT_COOLDOWN_SECONDS = 120    # don't re-alert more often than this

WATCH_INTERVAL_SECONDS = 15  # check_watch() only reads the flag

_CV2_MISSING_MSG = "I can't use the camera - opencv-python isn't installed. Run: pip install opencv-python"

if getattr(sys, "frozen", False):
    _BASE_DIR = os.path.dirname(sys.executable)
else:
    _BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_lock = threading.RLock()
_armed = False
_thread = None
_stop_event = None
_motion_detected_at = None   # last motion time; cleared after alert
_last_alert_at = 0
_camera_error = None
_latest_frame = None


def _capture_loop(stop_event: threading.Event):
    global _motion_detected_at, _camera_error, _latest_frame
    cap = cv2.VideoCapture(CAMERA_SOURCE)
    if not cap.isOpened():
        with _lock:
            _camera_error = f"Couldn't open camera source {CAMERA_SOURCE!r}."
        cap.release()
        return
    try:
        prev_gray = None
        while not stop_event.is_set():
            ok, frame = cap.read()
            if not ok:
                stop_event.wait(0.5)
                continue
            with _lock:
                _latest_frame = frame.copy() if hasattr(frame, "copy") else frame
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (21, 21), 0)

            if prev_gray is not None:
                diff = cv2.absdiff(prev_gray, gray)
                _, thresh = cv2.threshold(diff, MOTION_THRESHOLD, 255, cv2.THRESH_BINARY)
                changed_fraction = cv2.countNonZero(thresh) / thresh.size
                if changed_fraction >= MOTION_MIN_AREA_FRACTION:
                    with _lock:
                        _motion_detected_at = time.time()

            prev_gray = gray
            stop_event.wait(0.3)  # ~3fps is plenty for motion detection, keeps CPU low
    finally:
        cap.release()
        with _lock:
            _latest_frame = None


def enable_security_camera() -> str:
    global _armed, _thread, _stop_event, _camera_error, _motion_detected_at, _latest_frame
    if cv2 is None:
        return _CV2_MISSING_MSG
    from actions.confirmation import _confirm
    if not _confirm("turn on the security camera for motion detection"):
        return "Cancelled by user."
    with _lock:
        if _armed:
            return "The security camera is already on."
        _camera_error = None
        _motion_detected_at = None
        _latest_frame = None
        _stop_event = threading.Event()
        _thread = threading.Thread(target=_capture_loop, args=(_stop_event,), daemon=True)
        _thread.start()
        _armed = True
    time.sleep(1.0)  # give it a moment to report an open failure
    with _lock:
        err = _camera_error
        if err:
            _armed = False
            return err
    return "Security camera is on - I'll let you know if I see motion."


def disable_security_camera() -> str:
    global _armed, _thread, _stop_event, _latest_frame
    with _lock:
        if not _armed:
            return "The security camera is already off."
        stop_event = _stop_event
        thread = _thread
        _stop_event = None
        _thread = None
        _armed = False
        _latest_frame = None
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    return "Security camera is off."


def on_unload() -> None:
    """Release the webcam and capture thread before plugin reload/shutdown."""
    disable_security_camera()


def camera_status() -> str:
    with _lock:
        return "Security camera is armed." if _armed else "Security camera is off."


def capture_camera_snapshot() -> str:
    """Save one still to Pictures (same as take_screenshot). Works armed or not."""
    if cv2 is None:
        return _CV2_MISSING_MSG
    from actions.confirmation import _confirm
    if not _confirm("take a snapshot with the webcam"):
        return "Cancelled by user."
    frame = None
    with _lock:
        if _armed and _latest_frame is not None:
            frame = _latest_frame.copy() if hasattr(_latest_frame, "copy") else _latest_frame
    if frame is None:
        cap = cv2.VideoCapture(CAMERA_SOURCE)
        try:
            if not cap.isOpened():
                return f"Couldn't open camera source {CAMERA_SOURCE!r}."
            ok, frame = cap.read()
            if not ok:
                return "Couldn't capture a frame from the camera."
        finally:
            cap.release()
    pictures_dir = os.path.join(os.path.expanduser("~"), "Pictures")
    os.makedirs(pictures_dir, exist_ok=True)
    filename = f"alyssa_camera_{time.strftime('%Y%m%d_%H%M%S')}.png"
    path = os.path.join(pictures_dir, filename)
    cv2.imwrite(path, frame)
    return f"Saved a snapshot to your Pictures folder as {filename}."


def check_watch():
    """Watcher: motion flag → spoken alert, cooldown-limited."""
    global _last_alert_at, _motion_detected_at
    with _lock:
        if not _armed or _motion_detected_at is None:
            return None
        if time.time() - _last_alert_at < ALERT_COOLDOWN_SECONDS:
            return None
        _last_alert_at = time.time()
        _motion_detected_at = None
    return "Motion detected on the security camera."


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "enable_security_camera",
            "description": "Arms motion detection on the webcam/security camera - e.g. 'turn on the security camera', 'watch the room'.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "disable_security_camera",
            "description": "Disarms motion detection on the webcam/security camera - e.g. 'turn off the security camera'.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "camera_status",
            "description": "Reports whether the security camera is currently armed - e.g. 'is the camera on?'.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "capture_camera_snapshot",
            "description": "Saves a single still photo from the webcam to the Pictures folder - e.g. 'take a picture', 'snap a photo of the room'.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

FUNCTIONS = {
    "enable_security_camera": enable_security_camera,
    "disable_security_camera": disable_security_camera,
    "camera_status": camera_status,
    "capture_camera_snapshot": capture_camera_snapshot,
}
