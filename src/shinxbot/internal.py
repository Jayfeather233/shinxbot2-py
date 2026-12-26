"""Synthetic internal messages used for plugin-to-plugin collaboration.

They enter the same message pipeline as ordinary messages but have
``message_type == "internal"`` and a small numeric ``message_id``.
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class InternalType(IntEnum):
    UNKNOWN = 0
    MEMBER_CHANGE_WELCOME = 1000
    APPROVE_FRIEND_REQUEST = 1001
    APPROVE_GROUP_INVITE = 1002


def make_internal_message(
    internal_type: InternalType | int, payload: str, group_id: int, user_id: int
) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "internal",
        "message": payload,
        "message_id": int(internal_type),
        "group_id": int(group_id),
        "user_id": int(user_id),
    }


__all__ = ["InternalType", "make_internal_message"]
