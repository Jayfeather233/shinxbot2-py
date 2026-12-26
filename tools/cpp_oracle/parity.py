"""Shared, dependency-free helpers for C++ oracle parity tests.

The same module is imported by the remote scenario runner (Python 3.11 on
the build host), the local golden capture script and the local pytest replay.
It contains only pure functions and the standard library.

Two kinds of normalisation are applied before comparing oracle and Python
API traces:

* transport noise is always dropped: HTTP method, Authorization header,
  arrival timestamp, sequence number;
* *documented, narrow* scenario-specific rules listed under the golden's
  ``normalize`` key.  Those cover genuinely random output (e.g. dice rolls)
  and wall-clock dependent values (the current-day jrrp value).

The intentional C++ display bug where ``\\n`` was written as two literal
characters is normalised to a real newline in message-like text fields for
both sides.  Nothing else about API payloads is changed.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

# Payload keys that carry human-readable chat text.  The legacy ``\n`` bug is
# only repaired for these fields; flags, endpoint names and JSON payloads are
# left byte-for-byte as sent.
TEXT_KEYS = frozenset({"message", "content", "text"})


def canonical_json(value: Any) -> str:
    """Stable JSON text used for readable diffs and equality assertions."""

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_text(value: str) -> str:
    """Repair the legacy literal two-character ``\\n`` to a real newline."""

    return value.replace("\\n", "\n")


def _normalize_text_fields(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, str) and key in TEXT_KEYS:
                result[key] = normalize_text(item)
            else:
                result[key] = _normalize_text_fields(item)
        return result
    if isinstance(value, list):
        return [_normalize_text_fields(item) for item in value]
    return value


def _apply_message_rule(payload: Any, pattern: str, replacement: str) -> None:
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str):
            payload["message"] = re.sub(pattern, replacement, message)


def normalize_calls(
    raw_calls: list[dict[str, Any]], rules: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Return the comparable form of an API call trace.

    Raw golden calls keep method/auth/timing for auditability; the comparable
    trace keeps only ``action`` and ``payload``.  JSON object key order is
    irrelevant because Python dict equality is used on the parsed objects.
    """

    calls: list[dict[str, Any]] = []
    for raw in raw_calls:
        payload = _normalize_text_fields(copy.deepcopy(raw.get("payload")))
        # Protocol-shape equivalence: the C++ reference always includes
        # group_id=0 on private send_msg calls, while NapCat rejects that
        # field and the Python port therefore omits it for private messages.
        if (
            raw.get("action") == "send_msg"
            and isinstance(payload, dict)
            and payload.get("group_id") == 0
        ):
            payload.pop("group_id")
        # NapCat requires a target id for mark_msg_as_read; the Python runtime
        # enriches it from the just-received event. The C++ reference sends
        # only message_id, so compare that semantic core only.
        if raw.get("action") == "mark_msg_as_read" and isinstance(payload, dict):
            payload = {"message_id": payload.get("message_id")}
        calls.append({"action": raw.get("action"), "payload": payload})
    for rule in rules or []:
        op = rule.get("op")
        if op == "message_regex":
            pattern = str(rule["pattern"])
            replacement = str(rule["replacement"])
            for call in calls:
                _apply_message_rule(call.get("payload"), pattern, replacement)
        elif op == "drop_actions":
            actions = set(rule.get("actions", []))
            calls = [call for call in calls if call.get("action") not in actions]
        elif op == "set_payload_field":
            # Narrow helper for documented protocol differences, e.g. an id
            # that the reference cannot know.  Path syntax: "user_id".
            action = rule.get("action")
            field = str(rule["field"])
            value = rule.get("value")
            for call in calls:
                if call.get("action") == action and isinstance(call.get("payload"), dict):
                    call["payload"][field] = value
        else:
            raise ValueError(f"unsupported normalize rule: {rule!r}")
    return calls


# ---------------------------------------------------------------------------
# Deterministic fake OneBot responses shared by the remote oracle and the
# local runtime replay.  The spec lives in the golden's ``fake`` mapping.
# ---------------------------------------------------------------------------


def _ok(data: Any) -> dict[str, Any]:
    return {"status": "ok", "retcode": 0, "data": data}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _find_member(spec: dict[str, Any], group_id: int, user_id: int) -> dict[str, Any] | None:
    for entry in spec.get("members", []):
        if _as_int(entry.get("group_id")) == group_id and _as_int(entry.get("user_id")) == user_id:
            return entry
    return None


def _member_object(group_id: int, user_id: int) -> dict[str, Any]:
    return {
        "group_id": group_id,
        "user_id": user_id,
        "nickname": f"nick{user_id}",
        "card": "",
        "role": "member",
    }


def fake_response(action: str, payload: Any, spec: dict[str, Any]) -> Any:
    """Return the JSON body for one fake OneBot API call.

    ``spec`` is the golden's synthetic ``fake`` mapping:

    ``responses``      exact full response bodies keyed by action
    ``members``        explicit group member profiles (role/nickname/card)
    ``users``          explicit stranger profiles
    ``group_members``  mapping group id (string or int) -> user ids / members
    ``group_infos``    mapping group id -> group_name override
    ``friends``        list of user ids returned by get_friend_list

    Anything not listed falls back to a stable generic success response so
    that scenarios only spell out data that affects the observed behaviour.
    """

    responses = spec.get("responses") or {}
    if action in responses:
        return copy.deepcopy(responses[action])

    if action == "get_login_info":
        return _ok({"user_id": 10000, "nickname": "OracleBot"})
    if action in {"send_msg", "send_private_msg", "send_group_msg"}:
        return _ok({"message_id": 7001})
    if action == "get_group_member_info":
        group_id = _as_int(payload.get("group_id") if isinstance(payload, dict) else 0)
        user_id = _as_int(payload.get("user_id") if isinstance(payload, dict) else 0)
        member = _find_member(spec, group_id, user_id)
        if member is None:
            return _ok(_member_object(group_id, user_id))
        data = _member_object(group_id, user_id)
        data.update(copy.deepcopy(member))
        return _ok(data)
    if action == "get_stranger_info":
        user_id = _as_int(payload.get("user_id") if isinstance(payload, dict) else 0)
        for entry in spec.get("users", []):
            if _as_int(entry.get("user_id")) == user_id:
                data = {"user_id": user_id, "nickname": entry.get("nickname", f"nick{user_id}")}
                data.update(copy.deepcopy(entry))
                return _ok(data)
        return _ok({"user_id": user_id, "nickname": f"nick{user_id}"})
    if action == "get_group_member_list":
        group_id = _as_int(payload.get("group_id") if isinstance(payload, dict) else 0)
        raw_members = (spec.get("group_members") or {}).get(str(group_id), [])
        result: list[dict[str, Any]] = []
        for item in raw_members:
            if isinstance(item, dict):
                data = _member_object(group_id, _as_int(item.get("user_id")))
                data.update(copy.deepcopy(item))
                result.append(data)
                continue
            user_id = _as_int(item)
            member = _find_member(spec, group_id, user_id)
            data = _member_object(group_id, user_id)
            if member is not None:
                data.update(copy.deepcopy(member))
            result.append(data)
        return _ok(result)
    if action == "get_friend_list":
        result = []
        for user_id in spec.get("friends", []):
            result.append({"user_id": _as_int(user_id), "nickname": f"nick{_as_int(user_id)}"})
        return _ok(result)
    if action == "get_group_info":
        group_id = _as_int(payload.get("group_id") if isinstance(payload, dict) else 0)
        name = (spec.get("group_infos") or {}).get(str(group_id), f"group{group_id}")
        return _ok(
            {
                "group_id": group_id,
                "group_name": name,
                "member_count": len((spec.get("group_members") or {}).get(str(group_id), [])),
                "max_member_count": 200,
            }
        )
    if action == "get_group_root_files":
        return _ok({"folders": [], "files": []})
    return _ok({"message_id": 7001})


__all__ = [
    "TEXT_KEYS",
    "canonical_json",
    "fake_response",
    "normalize_calls",
    "normalize_text",
]
