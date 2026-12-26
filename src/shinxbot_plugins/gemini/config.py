"""Configuration for the Gemini plugin (``config/plugins/gemini/gemini.json``).

The legacy keys from ``config/features/gemini/gemini_example.json`` (``keys``,
``mode``, ``modes``, ``black_list``) are accepted unchanged.  Optional modern
fields select the endpoint and model, so the retired ``gemini-pro`` /
``gemini-pro-vision`` names are not hard-coded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CONFIG_FILENAME = "gemini.json"

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_API_VERSION = "v1beta"
# gemini-1.5-flash / gemini-pro-vision used by the C++ plugin are retired.
DEFAULT_MODEL = "gemini-2.5-flash"
DEFAULT_VISION_MODEL = "gemini-2.5-flash"
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_PRO_LENGTH = 30720
DEFAULT_MAX_PRO_REPLY = 2048
DEFAULT_MAX_PRO_VISION_LENGTH = 12288
DEFAULT_MAX_PRO_VISION_REPLY = 4096
MAX_KEYS = 255


@dataclass
class GeminiSettings:
    base_url: str = DEFAULT_BASE_URL
    api_version: str = DEFAULT_API_VERSION
    model: str = DEFAULT_MODEL
    vision_model: str = DEFAULT_VISION_MODEL
    keys: list[str] = field(default_factory=list)
    usable_keys: list[str] = field(default_factory=list)
    modes: list[str] = field(default_factory=lambda: ["default"])
    default_mode: str = "default"
    system_instruction: str = ""
    black_list: list[str] = field(default_factory=list)
    max_prompt_tokens: int = DEFAULT_MAX_PRO_LENGTH
    max_reply_tokens: int = DEFAULT_MAX_PRO_REPLY
    max_vision_prompt_tokens: int = DEFAULT_MAX_PRO_VISION_LENGTH
    max_vision_reply_tokens: int = DEFAULT_MAX_PRO_VISION_REPLY
    timeout: float = DEFAULT_TIMEOUT


def default_config() -> dict[str, Any]:
    """Config written on first start (legacy fields plus modern endpoint)."""

    return {
        "base_url": DEFAULT_BASE_URL,
        "api_version": DEFAULT_API_VERSION,
        "model": DEFAULT_MODEL,
        "vision_model": DEFAULT_VISION_MODEL,
        "keys": [""],
        "mode": ["default"],
        "modes": {"default": []},
        "black_list": ["这是要屏蔽的词"],
        "max_prompt_tokens": DEFAULT_MAX_PRO_LENGTH,
        "max_reply_tokens": DEFAULT_MAX_PRO_REPLY,
        "max_vision_prompt_tokens": DEFAULT_MAX_PRO_VISION_LENGTH,
        "max_vision_reply_tokens": DEFAULT_MAX_PRO_VISION_REPLY,
        "timeout": DEFAULT_TIMEOUT,
    }


def _as_positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = int(value) if not isinstance(value, float) else int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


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


def _normalize_base_url(value: Any) -> str:
    if not isinstance(value, str):
        return DEFAULT_BASE_URL
    text = value.strip().rstrip("/")
    if not text:
        return DEFAULT_BASE_URL
    if "://" not in text:
        text = "https://" + text
    return text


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
    if modes:
        return modes
    modes_map = raw.get("modes")
    if isinstance(modes_map, dict) and modes_map:
        return [str(item) for item in modes_map if str(item)]
    return ["default"]


def prompt_text(value: Any) -> str:
    """Extract a system instruction from the flexible legacy ``modes`` shape.

    Accepts Gemini ``parts`` objects/arrays, plain strings, or OpenAI-style
    ``{"role": ..., "content": ...}`` messages; returns "" when empty.
    """

    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        parts = value.get("parts")
        if isinstance(parts, list):
            return prompt_text(parts)
        text = value.get("text")
        if isinstance(text, str):
            return text.strip()
        content = value.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            return prompt_text(content)
        return ""
    if isinstance(value, list):
        pieces = []
        for item in value:
            text = prompt_text(item)
            if text:
                pieces.append(text)
        return "\n".join(pieces)
    return ""


def _mode_value(raw: dict[str, Any], name: str) -> Any:
    modes_map = raw.get("modes")
    if isinstance(modes_map, dict) and name in modes_map:
        return modes_map[name]
    if name not in {"keys", "mode", "modes", "black_list", "base_url", "model"}:
        return raw.get(name)
    return None


def parse_settings(raw: Any) -> GeminiSettings:
    if not isinstance(raw, dict):
        raw = default_config()
    keys = _coerce_keys(_first_present(raw, "keys", "key"))
    usable_keys = [item.strip() for item in keys if item.strip()]
    modes = _coerce_modes(raw)
    black_list = (
        [item for item in raw.get("black_list", []) if isinstance(item, str) and item]
        if isinstance(raw.get("black_list"), list)
        else []
    )

    model_value = raw.get("model")
    model = (
        model_value.strip()
        if isinstance(model_value, str) and model_value.strip()
        else DEFAULT_MODEL
    )
    vision_value = raw.get("vision_model")
    if isinstance(vision_value, str) and vision_value.strip():
        vision_model = vision_value.strip()
    else:
        vision_model = model

    api_version_value = raw.get("api_version")
    api_version = (
        api_version_value.strip().strip("/")
        if isinstance(api_version_value, str) and api_version_value.strip().strip("/")
        else DEFAULT_API_VERSION
    )

    return GeminiSettings(
        base_url=_normalize_base_url(raw.get("base_url")),
        api_version=api_version,
        model=model,
        vision_model=vision_model,
        keys=keys,
        usable_keys=usable_keys,
        modes=modes,
        default_mode=modes[0],
        system_instruction=prompt_text(_mode_value(raw, modes[0])),
        black_list=black_list,
        max_prompt_tokens=_as_positive_int(
            _first_present(raw, "max_prompt_tokens", "MAX_PRO_LENGTH"),
            DEFAULT_MAX_PRO_LENGTH,
        ),
        max_reply_tokens=_as_positive_int(
            _first_present(raw, "max_reply_tokens", "MAX_PRO_REPLY"),
            DEFAULT_MAX_PRO_REPLY,
        ),
        max_vision_prompt_tokens=_as_positive_int(
            _first_present(raw, "max_vision_prompt_tokens", "MAX_PRO_VISION_LENGTH"),
            DEFAULT_MAX_PRO_VISION_LENGTH,
        ),
        max_vision_reply_tokens=_as_positive_int(
            _first_present(raw, "max_vision_reply_tokens", "MAX_PRO_VISION_REPLY"),
            DEFAULT_MAX_PRO_VISION_REPLY,
        ),
        timeout=_as_float(_first_present(raw, "timeout", "request_timeout"), DEFAULT_TIMEOUT),
    )


__all__ = [
    "CONFIG_FILENAME",
    "DEFAULT_API_VERSION",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "GeminiSettings",
    "default_config",
    "parse_settings",
    "prompt_text",
]
