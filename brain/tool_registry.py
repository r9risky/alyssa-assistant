"""Runtime tool registry shared by orchestration and LLM providers."""

import re

import actions

from .tool_catalog import BASE_TOOLS


TOOLS = BASE_TOOLS + actions.PLUGIN_TOOLS

_CORE_TOOL_NAMES = {
    "open_app", "type_text", "press_keys", "open_url", "get_datetime", "reset_conversation",
}
_IGNORED_WORDS = {
    "about", "and", "are", "can", "check", "could", "find", "for", "from", "get",
    "give", "have", "how", "into", "look", "make", "next", "open", "please", "run", "search",
    "set", "show", "something", "start", "stop", "tell", "that", "the", "this", "turn",
    "use", "want", "what", "when", "where", "which", "with", "would", "your",
    # Small talk and filler: these match many descriptions and pull in unrelated tools.
    # "time" is safe because get_datetime is always sent.
    "you", "yours", "me", "my", "mine", "our", "him", "her", "his", "them", "they", "their",
    "its", "was", "were", "been", "being", "did", "does", "doing", "done", "will",
    "just", "really", "very", "much", "too", "also", "like", "some", "any", "all", "one", "out",
    "now", "then", "than", "there", "here", "not", "don", "yes", "yeah", "okay", "hey",
    "hello", "thank", "thanks", "good", "morning", "afternoon", "evening", "night",
    "why", "know", "think", "need", "let", "again", "user",
    "alyssa", "time",
}


# Natural command phrases whose key words are short or in _IGNORED_WORDS
# (e.g. "search for ...", "turn it up", "next one", "are you okay?", "run ...", "turn off the PC").
_TOOL_TRIGGER_PATTERNS: dict[str, re.Pattern] = {
    "search_web": re.compile(r"\b(?:search(?:\s+for)?|look\s+up|google|find\s+out)\b", re.IGNORECASE),
    "volume_up": re.compile(r"\b(?:turn\s+(?:it|the\s+volume|sound)\s+up|volume\s+up|louder)\b", re.IGNORECASE),
    "volume_down": re.compile(r"\b(?:turn\s+(?:it|the\s+volume|sound)\s+down|volume\s+down|quieter|softer)\b", re.IGNORECASE),
    "media_next_track": re.compile(r"\b(?:next\s+(?:one|song|track)|skip(?:\s+this)?)\b", re.IGNORECASE),
    "media_previous_track": re.compile(r"\b(?:previous\s+(?:one|song|track)|last\s+(?:song|track)|go\s+back)\b", re.IGNORECASE),
    "media_play_pause": re.compile(r"\b(?:pause|resume|play\s*/\s*pause)\b", re.IGNORECASE),
    "run_diagnostics": re.compile(r"\b(?:are\s+you\s+(?:okay|ok)|self[\s-]?check|diagnos(?:tics|e)|health\s+check)\b", re.IGNORECASE),
    "run_command": re.compile(r"\b(?:run\s+(?:a\s+|the\s+)?(?:command|cmd|powershell|script|\S+)|terminal|command\s+prompt)\b", re.IGNORECASE),
    "system_power_action": re.compile(r"\b(?:turn\s+off(?:\s+the)?\s+(?:pc|computer|laptop)|shut\s*down|reboot|restart\s+(?:the\s+)?(?:pc|computer)|sign\s*out|log\s*out|put\s+(?:the\s+)?(?:pc|computer)\s+to\s+sleep|done\s+for\s+now)\b", re.IGNORECASE),
    "describe_screen": re.compile(r"\b(?:what(?:'s|\s+is)\s+on\s+(?:my|the)\s+screen|look\s+at\s+(?:my|the)\s+screen|what\s+am\s+i\s+looking\s+at)\b", re.IGNORECASE),
}


def _keywords(text: str):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {
        word[:-1] if len(word) > 4 and word.endswith("s") else word
        for word in words
        if len(word) > 2 and word not in _IGNORED_WORDS
    }


def select_tools(user_text: str, conversation=()):
    """Returns a per-request schema subset without mutating the registry."""
    recent_users = " ".join(
        str(message.get("content", ""))
        for message in conversation[-4:]
        if message.get("role") == "user"
    )
    combined = f"{recent_users} {user_text}"
    request_words = _keywords(combined)
    selected = []
    for tool in list(TOOLS):
        function = tool.get("function", {})
        name = function.get("name", "")
        searchable = _keywords(f"{name.replace('_', ' ')} {function.get('description', '')}")
        trigger = _TOOL_TRIGGER_PATTERNS.get(name)
        if name in _CORE_TOOL_NAMES or (request_words & searchable) or (trigger is not None and trigger.search(combined)):
            selected.append(tool)
    return selected


def refresh_tools() -> None:
    """Refresh plugin schemas in place so provider references stay valid."""
    TOOLS[:] = BASE_TOOLS + actions.PLUGIN_TOOLS
