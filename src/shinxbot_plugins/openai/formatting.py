"""Pure text helpers ported from the C++ openai plugin (gpt3_5.cpp)."""

from __future__ import annotations

import re
from typing import Any

_CQ_RE = re.compile(r"\[CQ:([^,\]]+)[^\]]*\]")
_ASCII_WHITESPACE_RE = re.compile(r"[ \t\r\n\f\v]+")
_INT_PREFIX_RE = re.compile(r"[+-]?\d+")

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1

#: C++: ``message += "\n(QAQ 响应被过滤了)"`` when any black-list word matched.
BLACKLIST_SUFFIX = "\n(QAQ 响应被过滤了)"


def is_ascii(value: str) -> bool:
    return value.isascii()


def apply_black_list(message: str, black_list: list[str] | tuple[str, ...]) -> str:
    """Replace black-listed words with ``__`` and append the C++ notice.

    ASCII words are matched on word boundaries (C++ uses ECMAScript ``\\b``
    with ASCII word characters, mirrored here with ``re.ASCII``); other words
    are replaced literally.  ``filtered`` is set whenever a word was found,
    even if the regex substitution itself did not change the text.
    """

    filtered = False
    for word in black_list:
        if not word:
            continue
        if word not in message:
            continue
        filtered = True
        try:
            if is_ascii(word):
                pattern = r"\b" + re.escape(word) + r"\b"
                message = re.sub(pattern, "__", message, flags=re.ASCII)
            else:
                message = re.sub(re.escape(word), "__", message)
        except re.error:
            message = message.replace(word, "__")
    if filtered:
        message += BLACKLIST_SUFFIX
    return message


def get_history_length(history: list[dict[str, Any]]) -> int:
    """C++ ``getlength``: sum of UTF-8 content bytes / 0.75, truncated per item."""

    total = 0
    for item in history:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        total += int(len(content.encode("utf-8")) / 0.75)
    return total


def normalize_message_content(content: Any) -> str:
    """Coerce an OpenAI ``message.content`` value into plain text."""

    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        pieces: list[str] = []
        for item in content:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                pieces.append(item["text"])
        return "".join(pieces)
    if isinstance(content, (int, float)) and not isinstance(content, bool):
        return str(content)
    return ""


def simplify_cq(text: str) -> str:
    """Simplify CQ codes for raw (inline) forward content (C++ mapping)."""

    return _simplify_cq(text, extended=False)


def simplify_cq_extended(text: str) -> str:
    """Simplify CQ codes for fetched forward messages (adds video/reply)."""

    return _simplify_cq(text, extended=True)


def _simplify_cq(text: str, *, extended: bool) -> str:
    def replace(match: re.Match[str]) -> str:
        seg_type = match.group(1)
        mapping = {
            "image": "[图片]",
            "record": "[语音]",
            "face": "[表情]",
            "at": "[@某人]",
        }
        if extended:
            mapping["video"] = "[视频]"
            mapping["reply"] = "[回复]"
        return mapping.get(seg_type, "[" + seg_type + "]")

    return _CQ_RE.sub(replace, text)


def split_command(message: str) -> tuple[str, str]:
    """Split the first C++ stream token (command) from the remaining args."""

    stripped = message.strip("\t\r\n ")
    if not stripped:
        return "", ""
    parts = _ASCII_WHITESPACE_RE.split(stripped, maxsplit=1)
    command = parts[0]
    args = parts[1].strip("\t\r\n ") if len(parts) > 1 else ""
    return command, args


def parse_stream_int(token: str, default: int | None = None) -> int | None:
    """Emulate ``std::istream >> int64_t``: leading integer prefix or failure."""

    if not token:
        return default
    match = _INT_PREFIX_RE.match(token)
    if not match:
        return default
    value = int(match.group(0))
    if value < INT64_MIN or value > INT64_MAX:
        return default
    return value


def parse_leading_reply(message: str) -> tuple[int, str]:
    """Extract a leading ``[CQ:reply,id=...]`` code like the C++ plugin.

    Returns ``(reply_id, remaining_message)``.  ``reply_id`` is ``-1`` when no
    valid numeric id is present; the remainder is trimmed after the first ``]``.
    """

    if not message.startswith("[CQ:reply,id="):
        return -1, message
    reply_id = -1
    id_start = 13  # len("[CQ:reply,id=")
    ends = [pos for pos in (message.find(",", id_start), message.find("]", id_start)) if pos != -1]
    if ends:
        id_end = min(ends)
        parsed = parse_stream_int(message[id_start:id_end])
        if parsed is not None:
            reply_id = parsed
    closing = message.find("]")
    if closing != -1:
        message = message[closing + 1 :].strip("\t\r\n ")
    return reply_id, message


def is_context_length_error(message: str) -> bool:
    """Detect the C++ special-cased "history too long" API error."""

    if message.startswith("This model's maximum context length is"):
        return True
    lowered = message.lower()
    return "maximum context length" in lowered or "context_length_exceeded" in lowered


__all__ = [
    "BLACKLIST_SUFFIX",
    "apply_black_list",
    "get_history_length",
    "is_ascii",
    "is_context_length_error",
    "normalize_message_content",
    "parse_leading_reply",
    "parse_stream_int",
    "simplify_cq",
    "simplify_cq_extended",
    "split_command",
]
