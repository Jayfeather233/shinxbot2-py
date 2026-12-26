"""CQ-code and OneBot message-segment helpers.

The behaviour mirrors the C++ helpers in ``src/utils/converter.cpp`` and
``src/utils/json_utils.cpp`` closely enough that ported plugins can keep using
CQ strings.  A few malformed-input crashes of the original are handled
gracefully instead of reproducing undefined behaviour.
"""

from __future__ import annotations

import json
from typing import Any


def cq_encode(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
        .replace(",", "&#44;")
    )


def cq_decode(value: str) -> str:
    return (
        value.replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def _json_fast(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def message_to_string(value: Any, need_encode: bool = False) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return str(value)
    seg_type = str(value.get("type", ""))
    data = value.get("data") or {}
    if seg_type == "text":
        text = str(data.get("text", ""))
        return cq_encode(text) if need_encode else text
    result = "[CQ:" + seg_type
    for key in sorted(data):
        item = data[key]
        if isinstance(item, str):
            encoded = cq_encode(item)
        else:
            encoded = cq_encode(_json_fast(item))
        result += f",{key}={encoded}"
    return result + "]"


def message_array_to_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(message_to_string(item, False) for item in value)
    return message_to_string(value, False)


def _parse_cq_code(code: str) -> dict[str, Any]:
    comma = code.find(",")
    if comma < 0:
        return {"type": code, "data": {}}
    seg_type = code[:comma]
    data: dict[str, Any] = {}
    position = comma
    while position < len(code):
        next_comma = code.find(",", position + 1)
        if next_comma < 0:
            next_comma = len(code)
        item = code[position + 1 : next_comma]
        eq = item.find("=")
        if eq >= 0:
            data[item[:eq]] = cq_decode(item[eq + 1 :])
        else:
            data["0"] = cq_decode(item)
        position = next_comma
    return {"type": seg_type, "data": data}


def expand_string_to_message_array(message: str) -> list[dict[str, Any]]:
    """Expand a CQ string to OneBot segments, like ``expand_string_to_messageArr``."""

    result: list[dict[str, Any]] = []
    if "[CQ:" not in message:
        return [{"type": "text", "data": {"text": cq_decode(message)}}]
    last_pos = 0
    pos = message.find("[CQ:")
    while pos != -1:
        end = message.find("]", pos)
        if end == -1:
            # Differs from the C++ helper, which duplicates the prefix and tail
            # on a malformed segment. Keep the remainder as plain text instead.
            result.append({"type": "text", "data": {"text": cq_decode(message[last_pos:])}})
            return result
        if pos > last_pos:
            result.append({"type": "text", "data": {"text": cq_decode(message[last_pos:pos])}})
        result.append(_parse_cq_code(message[pos + 4 : end]))
        last_pos = end + 1
        pos = message.find("[CQ:", last_pos)
    if last_pos < len(message):
        result.append({"type": "text", "data": {"text": cq_decode(message[last_pos:])}})
    return result


def string_to_message(value: str) -> dict[str, Any]:
    if value.startswith("["):
        comma = value.find(",")
        if comma < 0:
            return {"type": value[4 : len(value) - 1], "data": {}}
        seg_type = value[4:comma]
        data: dict[str, Any] = {}
        pos = comma
        while pos < len(value) - 1:
            next_pos = value.find(",", pos + 1)
            if next_pos < 0:
                next_pos = len(value) - 1
            eq = value.find("=", pos + 1)
            if eq < 0:
                raise ValueError("CQ code syntax error.")
            data[value[pos + 1 : eq]] = cq_decode(value[eq + 1 : next_pos])
            pos = next_pos
        return {"type": seg_type, "data": data}
    return {"type": "text", "data": {"text": cq_decode(value)}}


def string_to_message_array(value: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    last_pos = 0
    pos = 0
    while True:
        pos = value.find("[", pos)
        if pos < 0:
            break
        if last_pos != pos:
            result.append(string_to_message(value[last_pos:pos]))
        end = value.find("]", pos)
        if end < 0:
            raise ValueError("missing match for '[' in message: " + value)
        end += 1
        result.append(string_to_message(value[last_pos:end]))
        last_pos = end
        pos = end
    result.append(string_to_message(value[last_pos:]))
    return result


def trim(value: str) -> str:
    """Trim exactly the ASCII whitespace the C++ ``trim`` removes."""

    return value.strip("\t\r\n ")


def my_string_to_int64(value: str) -> int:
    ans = 0
    factor = 1
    seen = False
    for char in value:
        if char == "-":
            factor = -1
            seen = True
        elif "0" <= char <= "9":
            ans = ans * 10 + (ord(char) - 48)
            seen = True
        elif seen:
            break
    return ans * factor


def my_string_to_uint64(value: str) -> int:
    ans = 0
    seen = False
    for char in value:
        if char == "-":
            seen = True
        elif "0" <= char <= "9":
            ans = ans * 10 + (ord(char) - 48)
            seen = True
        elif seen:
            break
    return ans


def extract_qq_from_at_segment(segment: str) -> int:
    pos = segment.find("qq=")
    if pos < 0:
        return 0
    pos += 3
    end = pos
    while end < len(segment) and segment[end] not in ",]":
        end += 1
    if end <= pos:
        return 0
    return my_string_to_uint64(segment[pos:end])


def similarity(left: str, right: str) -> float:
    """LCS length divided by the pattern length, as in the C++ helper."""

    if not right:
        return 0.0
    m, n = len(left), len(right)
    previous = [0] * (n + 1)
    for i in range(1, m + 1):
        current = [0] * (n + 1)
        li = left[i - 1]
        for j in range(1, n + 1):
            if li == right[j - 1]:
                current[j] = previous[j - 1] + 1
            else:
                current[j] = max(previous[j], current[j - 1])
        previous = current
    return previous[n] / n


def to_human_string(number: int) -> str:
    if number > 1_000_000_000:
        return f"{number / 1_000_000_000:.2f}B"
    if number > 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if number > 1000:
        return f"{number / 1000:.2f}k"
    return str(number)


__all__ = [
    "cq_decode",
    "cq_encode",
    "expand_string_to_message_array",
    "extract_qq_from_at_segment",
    "message_array_to_string",
    "message_to_string",
    "my_string_to_int64",
    "my_string_to_uint64",
    "similarity",
    "string_to_message",
    "string_to_message_array",
    "to_human_string",
    "trim",
]
