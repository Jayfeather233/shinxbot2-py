"""Configuration loading/normalisation for the OpenAI plugin.

The on-disk layout is ``config/plugins/openai/openai.json`` and keeps the
legacy field names from the C++ ``gpt3_5`` plugin (``keys``, ``mode``,
``MAX_TOKEN`` ...).  Newer optional fields (``base_url``, ``model``,
``timeout``) make the endpoint configurable while legacy files without them
keep working with sensible modern defaults.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

CONFIG_FILENAME = "openai.json"

DEFAULT_BASE_URL = "https://api.openai.com"
# gpt-3.5-turbo / gpt-3.5-turbo-1106 from the legacy example are retired.
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_MAX_TOKEN = 4000
DEFAULT_MAX_REPLY = 700
DEFAULT_RED_LINE = 1000
DEFAULT_COMPRESS_ROUNDS = 10
DEFAULT_TIMEOUT = 120.0
MAX_KEYS = 255

# Same summary prompt as config/features/openai/openai_example.json.  Used as
# the default for new installations and as a fallback when an existing config
# still has the legacy empty string (the C++ auto-compression failed with it).
DEFAULT_SUMMARY_PROMPT = (
    "Provide a detailed summary of the previous conversation for continuing in a new session.\n"
    "\n"
    "The new session will not have access to the original conversation history, so preserve all "
    "context needed to continue seamlessly.\n"
    "\n"
    "Focus on:\n"
    "- Key topics discussed and why they matter\n"
    "- Important decisions made and their reasoning\n"
    "- Current work in progress and its state\n"
    "- Next steps or open questions to address\n"
    "- The participants in the conversation, especially recurring group members, and their "
    "speaking style, personality, preferences, habits, and relationship dynamics\n"
    "- Stable details that help imitate the established tone when continuing to talk with those "
    "same people later\n"
    "- Any relevant technical details, code snippets, or configurations mentioned\n"
    "\n"
    "Requirements:\n"
    "1. Write in the original conversation language\n"
    "2. Be concise but complete \u2014 do not omit important context\n"
    "3. Output the summary directly without prefaces or meta-commentary\n"
    '4. Start with a clear indicator (e.g., "[Summary of previous conversation]" or equivalent)\n'
    "5. Preserve user-by-user memory when possible: if different people have distinct tones or "
    "repeated viewpoints, describe them separately so the assistant can continue interacting "
    "naturally after compression\n"
    "\n"
    "Summarize the conversation above directly."
)

DEFAULT_SYSTEM_MESSAGE = {"role": "system", "content": "You are a helpful assistant."}

# Field names the plugin owns; a mode with one of these names would collide.
_MANAGED_FIELDS = frozenset(
    {
        "base_url",
        "model",
        "keys",
        "mode",
        "modes",
        "black_list",
        "compress_summary_prompt",
        "compress_recent_rounds",
        "MAX_TOKEN",
        "MAX_REPLY",
        "RED_LINE",
        "max_token",
        "max_reply",
        "red_line",
        "timeout",
        "request_timeout",
    }
)


@dataclass
class OpenAISettings:
    """Immutable-ish snapshot of the effective configuration."""

    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    keys: list[str] = field(default_factory=list)
    usable_keys: list[str] = field(default_factory=list)
    modes: list[str] = field(default_factory=lambda: ["default"])
    mode_prompts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    default_prompt: str = "default"
    black_list: list[str] = field(default_factory=list)
    compress_summary_prompt: str = ""
    compress_recent_rounds: int = DEFAULT_COMPRESS_ROUNDS
    max_token: int = DEFAULT_MAX_TOKEN
    max_reply: int = DEFAULT_MAX_REPLY
    red_line: int = DEFAULT_RED_LINE
    timeout: float = DEFAULT_TIMEOUT


def default_config() -> dict[str, Any]:
    """Configuration written on first start (legacy field names retained)."""

    return {
        "base_url": DEFAULT_BASE_URL,
        "model": DEFAULT_MODEL,
        "keys": [""],
        "mode": ["default"],
        "default": [copy.deepcopy(DEFAULT_SYSTEM_MESSAGE)],
        "black_list": ["股票"],
        "compress_summary_prompt": DEFAULT_SUMMARY_PROMPT,
        "compress_recent_rounds": DEFAULT_COMPRESS_ROUNDS,
        "MAX_TOKEN": DEFAULT_MAX_TOKEN,
        "MAX_REPLY": DEFAULT_MAX_REPLY,
        "RED_LINE": DEFAULT_RED_LINE,
        "timeout": DEFAULT_TIMEOUT,
    }


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == value and abs(value) != float("inf") else default
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text, 10)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                return default
            return int(number) if number == number and abs(number) != float("inf") else default
    return default


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        return default
    return number


def _first_present(raw: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in raw:
            return raw[name]
    return None


def _coerce_keys(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    keys: list[str] = []
    for item in value[:MAX_KEYS]:
        if isinstance(item, str):
            keys.append(item)
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            keys.append(str(item))
        else:
            keys.append("")
    return keys


def _coerce_modes(raw: dict[str, Any]) -> list[str]:
    value = raw.get("mode")
    modes: list[str] = []
    if isinstance(value, str):
        modes = [value]
    elif isinstance(value, list):
        modes = [item for item in value if isinstance(item, str)]
    modes = [item for item in modes if item != ""]
    return modes or ["default"]


def parse_prompt(value: Any) -> list[dict[str, Any]]:
    """Return a sanitised copy of a mode's chat-completion prompt array."""

    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if not isinstance(role, str):
            continue
        if not isinstance(content, (str, list)):
            continue
        result.append(copy.deepcopy(item))
    return result


def _mode_prompt(raw: dict[str, Any], name: str) -> list[dict[str, Any]]:
    top = raw.get(name)
    if isinstance(top, list):
        return parse_prompt(top)
    modes_map = raw.get("modes")
    if isinstance(modes_map, dict) and name in modes_map:
        return parse_prompt(modes_map.get(name))
    return []


def _normalize_base_url(value: Any) -> str:
    if not isinstance(value, str):
        return DEFAULT_BASE_URL
    text = value.strip().rstrip("/")
    if not text:
        return DEFAULT_BASE_URL
    if "://" not in text:
        text = "https://" + text
    return text


def parse_settings(raw: Any) -> OpenAISettings:
    if not isinstance(raw, dict):
        raw = default_config()
    keys = _coerce_keys(raw.get("keys"))
    usable_keys = [item.strip() for item in keys if item.strip()]
    modes = _coerce_modes(raw)
    mode_prompts = {name: _mode_prompt(raw, name) for name in modes}
    black_list = (
        [item for item in raw.get("black_list", []) if isinstance(item, str) and item]
        if isinstance(raw.get("black_list"), list)
        else []
    )

    summary = raw.get("compress_summary_prompt")
    summary = summary if isinstance(summary, str) else ""
    recent_rounds = _as_int(_first_present(raw, "compress_recent_rounds"), DEFAULT_COMPRESS_ROUNDS)
    if recent_rounds < 1:
        recent_rounds = 1

    max_token = _as_int(_first_present(raw, "MAX_TOKEN", "max_token"), DEFAULT_MAX_TOKEN)
    max_reply = _as_int(_first_present(raw, "MAX_REPLY", "max_reply"), DEFAULT_MAX_REPLY)
    red_line = _as_int(_first_present(raw, "RED_LINE", "red_line"), DEFAULT_RED_LINE)
    timeout = _as_float(_first_present(raw, "timeout", "request_timeout"), DEFAULT_TIMEOUT)

    model = raw.get("model")
    if not isinstance(model, str) or not model.strip():
        model = DEFAULT_MODEL

    return OpenAISettings(
        base_url=_normalize_base_url(raw.get("base_url")),
        model=model.strip(),
        keys=keys,
        usable_keys=usable_keys,
        modes=modes,
        mode_prompts=mode_prompts,
        default_prompt=modes[0],
        black_list=black_list,
        compress_summary_prompt=summary,
        compress_recent_rounds=recent_rounds,
        max_token=max_token,
        max_reply=max_reply,
        red_line=red_line,
        timeout=timeout,
    )


def build_saved_config(raw: Any, settings: OpenAISettings) -> dict[str, Any]:
    """Merge effective settings back into the raw config, preserving extras."""

    data: dict[str, Any] = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    data["base_url"] = settings.base_url
    data["model"] = settings.model
    data["keys"] = list(settings.keys)
    data["mode"] = list(settings.modes)
    data["black_list"] = list(settings.black_list)
    data["compress_summary_prompt"] = settings.compress_summary_prompt
    data["compress_recent_rounds"] = settings.compress_recent_rounds
    data["MAX_TOKEN"] = settings.max_token
    data["MAX_REPLY"] = settings.max_reply
    data["RED_LINE"] = settings.red_line
    data["timeout"] = settings.timeout
    for lower, value in (
        ("max_token", settings.max_token),
        ("max_reply", settings.max_reply),
        ("red_line", settings.red_line),
        ("request_timeout", settings.timeout),
    ):
        if lower in data:
            data[lower] = value
    for name in settings.modes:
        if name and name not in _MANAGED_FIELDS:
            data[name] = copy.deepcopy(settings.mode_prompts.get(name, []))
    return data


__all__ = [
    "CONFIG_FILENAME",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DEFAULT_SUMMARY_PROMPT",
    "OpenAISettings",
    "build_saved_config",
    "default_config",
    "parse_prompt",
    "parse_settings",
]
