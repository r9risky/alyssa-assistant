import codecs
import ctypes
import datetime
import os
import subprocess
import requests

import config
import memory
import plugin_loader

from . import bridges, confirmation

if not hasattr(ctypes, "windll"):
    ctypes.windll = None  # type: ignore[attr-defined]

def get_datetime() -> str:
    """Returns the current local date and time."""
    now = datetime.datetime.now()
    return now.strftime("It's %I:%M %p on %A, %B %d, %Y.")


def system_power_action(action: str, confirmed: bool = False) -> str:
    """Locks, sleeps, signs out, restarts, or shuts down the PC."""
    action = action.strip().lower()
    if action not in ("lock", "sleep", "signout", "restart", "shutdown"):
        return f"'{action}' isn't a power action I recognize - use lock, sleep, signout, restart, or shutdown."

    # Non-lock actions: voice confirm, never input() in the launch terminal.
    if action != "lock" and not confirmed:
        if confirmation._power_confirmation_callback is None:
            return "Confirmation required: please ask the user to confirm this power action."
        decision = confirmation._power_confirmation_callback(
            "system_power_action", f"{action} the computer", {"action": action}
        )
        if decision is None:
            return "VOICE_CONFIRMATION_REQUIRED"
        if not decision:
            return "Cancelled by user."
    elif action == "lock" and not confirmed:
        if (
            getattr(config, "CONFIRM_BEFORE_ACTIONS", False)
            or confirmation.normalize_preset(getattr(config, "SECURITY_PRESET", None)) == "ask_always"
        ):
            if not confirmation._confirm("lock the computer"):
                return "Cancelled by user."

    try:
        if action == "lock":
            import ctypes
            if not ctypes.windll.user32.LockWorkStation():
                return "Couldn't lock the PC."
            return "Locked the PC."
        if action == "sleep":
            subprocess.run(
                ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                timeout=5,
                check=True,
            )
            return "Putting the PC to sleep."
        if action == "signout":
            subprocess.run(["shutdown", "/l"], timeout=5, check=True)
            return "Signing out."
        if action == "restart":
            subprocess.run(["shutdown", "/r", "/t", "0"], timeout=5, check=True)
            return "Restarting the PC."
        if action == "shutdown":
            subprocess.run(["shutdown", "/s", "/t", "0"], timeout=5, check=True)
            return "Shutting down the PC."
    except Exception as e:
        return f"Couldn't {action} the PC: {e}"


def reset_conversation() -> str:
    """Clear short-term session memory. Does not touch remember_fact persistence."""
    if not bridges.clear_conversation():
        return "I couldn't clear the conversation because the brain service is not initialized."
    return "Starting fresh - I've cleared what we were just discussing."


def remember_fact(fact: str) -> str:
    """Saves a fact to persistent memory so Alyssa remembers it across restarts."""
    return memory.remember(fact)


def forget_fact(fact_snippet: str) -> str:
    """Removes a previously remembered fact that matches the given snippet."""
    return memory.forget(fact_snippet)


_MAX_CONTENT_FILE_BYTES = 2_000_000


_MAX_CONTENT_SEARCH_BYTES = 25_000_000


def _file_contains_text(path: str, query: str, max_bytes: int) -> tuple[bool, int]:
    """Search UTF-8 text without ever reading beyond max_bytes."""
    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    overlap = ""
    bytes_read = 0
    with open(path, "rb") as f:
        while bytes_read < max_bytes:
            chunk = f.read(min(64 * 1024, max_bytes - bytes_read))
            if not chunk:
                break
            bytes_read += len(chunk)
            text = (overlap + decoder.decode(chunk)).casefold()
            if query in text:
                return True, bytes_read
            overlap_length = max(0, len(query) - 1)
            overlap = text[-overlap_length:] if overlap_length else ""
        if query in (overlap + decoder.decode(b"", final=True)).casefold():
            return True, bytes_read
    return False, bytes_read


def search_files(query: str, location: str = "", search_contents: bool = False) -> str:
    """Substring filename search under `location` (default: home).

    Skips noisy dirs. Caps: 25 results, 5000 files. search_contents=True:
    also scan text files ≤2MB (25MB total); slower."""
    query = (query or "").strip()
    if not query:
        return "Tell me part of the file name or text to search for."

    root = os.path.expanduser(location) if location else os.path.expanduser("~")
    if not os.path.isdir(root):
        return f"'{root}' isn't a folder I can search."

    if not confirmation._confirm(f"search files for '{query}' in {root}"):
        return "Cancelled by user."

    query_lower = query.lower()
    skip_dirs = {
        ".git", "node_modules", "__pycache__", "$recycle.bin",
        "appdata", ".cache", "venv", ".venv", "site-packages",
    }
    text_extensions = {
        ".txt", ".md", ".csv", ".log", ".json", ".py", ".js", ".ts",
        ".html", ".css", ".yml", ".yaml", ".ini", ".cfg",
    }

    matches = []
    scanned = 0
    content_bytes_scanned = 0
    content_limit_reached = False
    max_scanned = 5000
    max_results = 25

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs]

        for filename in filenames:
            scanned += 1
            if scanned > max_scanned or len(matches) >= max_results:
                break

            full_path = os.path.join(dirpath, filename)

            if query_lower in filename.lower():
                matches.append(full_path)
                continue

            if search_contents and os.path.splitext(filename)[1].lower() in text_extensions:
                try:
                    size = os.path.getsize(full_path)
                    if size <= _MAX_CONTENT_FILE_BYTES:
                        remaining = _MAX_CONTENT_SEARCH_BYTES - content_bytes_scanned
                        if remaining <= 0:
                            content_limit_reached = True
                            search_contents = False
                            continue
                        found, bytes_read = _file_contains_text(
                            full_path,
                            query.casefold(),
                            min(_MAX_CONTENT_FILE_BYTES, remaining),
                        )
                        content_bytes_scanned += bytes_read
                        if found:
                            matches.append(full_path)
                        if content_bytes_scanned >= _MAX_CONTENT_SEARCH_BYTES:
                            content_limit_reached = True
                            search_contents = False
                except OSError:
                    pass

        if scanned > max_scanned or len(matches) >= max_results:
            break

    if not matches:
        result = f"No files matching '{query}' found under {root}."
        if content_limit_reached:
            result += " Content search stopped after 25 MB; narrow the folder to search more."
        return result

    result = f"Found {len(matches)} match(es) for '{query}' under {root}:\n"
    # Paths relative to search root (disambiguates same names, shorter to speak).
    result += "\n".join(os.path.relpath(m, root) for m in matches)
    if len(matches) >= max_results:
        result += "\n(stopped at 25 results - narrow your search for more precise results.)"
    elif content_limit_reached:
        result += "\n(content search stopped after 25 MB - narrow the folder to search more.)"
    return result


def run_diagnostics() -> str:
    """Self-check LLM, Whisper, mic, TTS, memory, plugins, and background
    watcher; report healthy vs problems."""
    # Late import: avoid circular import with brain.py.
    import transcribe
    import voice

    checks = []  # (label, ok, detail)

    def _append_check(label: str, ok: bool, detail: str):
        checks.append((label, ok, str(detail).strip() or "no details"))

    # --- LLM connection ---
    provider = getattr(config, "LLM_PROVIDER", "ollama")
    if provider == "ollama":
        try:
            requests.get("http://localhost:11434", timeout=3)
        except requests.exceptions.RequestException as e:
            _append_check(
                "LLM connection (Ollama)", False,
                f"can't reach Ollama at localhost:11434 ({e.__class__.__name__}) - is it running?",
            )
        else:
            wanted = config.OLLAMA_MODEL
            try:
                response = requests.get("http://localhost:11434/api/tags", timeout=5)
                response.raise_for_status()
                tags = response.json()
                pulled = {m.get("name") for m in tags.get("models", []) if isinstance(m, dict) and m.get("name")}
                have_it = wanted in pulled or any(
                    p.split(":")[0] == wanted.split(":")[0] for p in pulled
                )
            except requests.exceptions.RequestException as e:
                have_it = None
                _append_check(
                    "LLM connection (Ollama)", True,
                    f"running, but the model list could not be verified ({e.__class__.__name__})",
                )
            except (ValueError, TypeError):
                have_it = None
                _append_check(
                    "LLM connection (Ollama)", True,
                    "running, but the model list response was not readable",
                )
            else:
                if have_it:
                    _append_check("LLM connection (Ollama)", True, f"running, model '{wanted}' is pulled and ready")
                else:
                    _append_check("LLM connection (Ollama)", False, f"running, but model '{wanted}' isn't pulled yet")
    else:
        key_attr, label = {
            "gemini": ("GEMINI_API_KEY", "Gemini"),
            "openai": ("OPENAI_API_KEY", "OpenAI"),
            "anthropic": ("ANTHROPIC_API_KEY", "Claude"),
            "custom_openai": ("CUSTOM_API_KEY", "the custom provider"),
        }.get(provider, (None, provider))
        if provider == "custom_openai":
            base_url = getattr(config, "CUSTOM_BASE_URL", "")
            if base_url:
                _append_check(f"LLM connection ({label})", True, f"configured to use {base_url}")
            else:
                _append_check(f"LLM connection ({label})", False, "CUSTOM_BASE_URL isn't set in config.py")
        elif key_attr and getattr(config, key_attr, ""):
            _append_check(f"LLM connection ({label})", True, "API key is configured")
        else:
            _append_check(f"LLM connection ({label})", False, f"{key_attr} isn't set in config.py")

    # --- Speech recognition (Whisper) ---
    # Actual engine (GPU/CPU/precision), not just config; "auto" can fall back to CPU.
    try:
        _append_check("Speech recognition", True, transcribe.get_engine_status())
    except Exception as e:
        _append_check("Speech recognition", False, f"couldn't determine the Whisper engine state ({e})")

    # --- Microphone ---
    try:
        import sounddevice as sd
        devices = sd.query_devices(kind="input")
        if isinstance(devices, list):
            device_info = next((d for d in devices if d.get("default") or d.get("name") == sd.default.device[0]), None)
            if isinstance(device_info, dict):
                name = device_info.get("name") or "unknown"
                _append_check("Microphone", True, f"default input device detected ({name})")
            else:
                _append_check("Microphone", True, "input devices detected, but no default device summary was available")
        else:
            _append_check("Microphone", True, "input devices detected")
    except Exception as e:
        _append_check("Microphone", False, f"no working input device found ({e})")

    # --- Text-to-speech ---
    if not getattr(config, "SPEAK_RESPONSES", True):
        _append_check("Text-to-speech", True, "turned off in settings - replies are text-only right now")
    else:
        provider = getattr(config, "TTS_PROVIDER", "edge")
        provider_label = {"elevenlabs": "ElevenLabs", "kokoro": "Kokoro (local)"}.get(provider, "Edge TTS")
        try:
            test_path = voice._synthesize_to_temp_file("Diagnostics test.")
            ok = os.path.exists(test_path) and os.path.getsize(test_path) > 0
            try:
                os.remove(test_path)
            except OSError:
                pass
            if ok:
                voice_label = getattr(config, "ELEVENLABS_VOICE_ID", "") if provider == "elevenlabs" else config.EDGE_TTS_VOICE
                _append_check("Text-to-speech", True, f"{provider_label} is reachable, voice '{voice_label}' works")
            else:
                _append_check("Text-to-speech", False, f"{provider_label} returned an empty audio file")
        except Exception as e:
            _append_check("Text-to-speech", False, f"couldn't reach {provider_label} ({e})")

    # --- Persistent memory ---
    try:
        current = memory.load_memories()
        memory.save_memories(current)  # round-trip write to confirm writable
        _append_check("Memory", True, f"local memory database is readable and writable ({len(current)} fact(s) saved)")
    except Exception as e:
        _append_check("Memory", False, f"couldn't read/write the memory database ({e})")

    # --- Plugins ---
    if not getattr(config, "PLUGINS_ENABLED", True):
        _append_check("Plugins", True, "disabled in config.py")
    else:
        from . import PLUGIN_FUNCTIONS, _PLUGIN_LOAD_PROBLEMS
        errors = plugin_loader.get_load_errors() + _PLUGIN_LOAD_PROBLEMS
        count = len(PLUGIN_FUNCTIONS)
        if errors:
            _append_check("Plugins", False, f"{count} loaded, but ran into: {'; '.join(errors)}")
        else:
            _append_check("Plugins", True, f"{count} loaded, no errors")

    # --- Background watcher (proactive alerts) ---
    if not getattr(config, "ENABLE_BACKGROUND_WATCHER", True):
        _append_check("Background watcher", True, "disabled in config.py")
    else:
        watchers = plugin_loader.get_watchers()
        if watchers:
            names = ", ".join(w["name"] for w in watchers)
            _append_check("Background watcher", True, f"monitoring: {names}")
        else:
            _append_check("Background watcher", True, "enabled, but no plugin currently registers a proactive check")

    problems = [c for c in checks if not c[1]]

    def _health_hint(label: str, detail: str) -> str:
        lowered = (detail or "").lower()
        if "ollama" in lowered and "running" in lowered:
            return "If this is unexpected, check that Ollama is installed and the model has been pulled."
        if "microphone" in lowered or "input device" in lowered:
            return "If this is unexpected, verify the microphone is connected and selected as the default input device."
        if "speech recognition" in lowered or "whisper" in lowered:
            return "If this is unexpected, check your Whisper installation and GPU/CUDA availability."
        if "text-to-speech" in lowered or "edge tts" in lowered:
            return "If this is unexpected, verify your TTS provider settings and network access."
        if "memory" in lowered:
            return "If this is unexpected, check that the memory.json file is writable and the folder permissions are correct."
        if "plugin" in lowered:
            return "If this is unexpected, review the plugin file for import errors or conflicting tool names."
        return ""

    if not problems:
        summary = (
            "All systems normal - everything Alyssa depends on is working fine. "
            "The assistant should be ready to listen, think, and act."
        )
    else:
        summary = (
            f"Found {len(problems)} issue(s) that may affect Alyssa's behavior. "
            f"The most relevant ones are: "
            + "; ".join(f"{label} - {detail}" for label, _, detail in problems)
        )

    detailed_lines = []
    detailed_lines.append(summary)
    detailed_lines.append("")
    detailed_lines.append("Detailed status:")
    for label, ok, detail in checks:
        prefix = "OK" if ok else "PROBLEM"
        detailed_lines.append(f"- [{prefix}] {label}: {detail}")
        hint = _health_hint(label, detail)
        if hint:
            detailed_lines.append(f"  Hint: {hint}")

    return "\n".join(detailed_lines)


def recall_past_chats(query: str = "", date_hint: str = "") -> str:
    """Search daily chat transcripts (transcripts/YYYY-MM-DD.md) by keyword or date ('today', 'yesterday', or YYYY-MM-DD)."""
    matches = memory.search_transcripts(query=query, date_hint=date_hint, limit=8)
    if not matches:
        target = f" matching '{query}'" if query else ""
        when = f" from {date_hint}" if date_hint else ""
        return f"No saved chat transcript entries found{target}{when}."
    return "Past chat transcript matches:\n" + "\n".join(f"- {m}" for m in matches)


def update_user_profile(note: str, section: str = "Interests & Projects") -> str:
    """Save or update a structured note about the user in me.md."""
    return memory.update_user_profile_note(note, section=section)


def set_quiet_mode(enabled: bool = True) -> str:
    """Toggle Quiet Mode (suppresses proactive commentary, pop-in check-ins, and background alerts while still answering direct commands)."""
    config.QUIET_MODE = bool(enabled)
    if config.QUIET_MODE:
        return "Quiet mode is on. I'll stay quiet until you talk to me or turn it off."
    return "Quiet mode is off. I'm back to normal."

