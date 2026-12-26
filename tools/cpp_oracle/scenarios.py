"""Declarative deterministic scenarios for the C++ oracle parity suite.

Each scenario enables exactly one default function plugin in a fresh, isolated
oracle working directory and posts a short sequence of synthetic OneBot
events.  All ids, tokens and chat contents here are fabricated; nothing is
copied from production.  Commands are limited to deterministic behaviour
(no external network, no wall-clock output unless explicitly normalised, no
random values unless covered by a documented ``normalize`` rule).

Config mapping:
* ``plugin_config`` entries ``"<name>/<file>"`` become
  ``config/features/<name>/<file>`` in the C++ oracle and
  ``config/plugins/<name>/<file>`` in the Python runtime.
* ``state`` entries are mutable plugin state.  The C++ oracle keeps them in
  ``config/features``; the Python runtime stores them in ``data/plugins``.
* ``fake`` describes the deterministic answers of the fake OneBot server
  (see ``parity.fake_response``).
"""

from __future__ import annotations

from typing import Any

OP = 10001
GID = 30001
BOT = 10000


def private(text: str, *, uid: int = 20001, mid: int | None = None) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def group(text: str, *, uid: int = 20001, gid: int = GID, mid: int | None = None) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": gid,
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def internal(kind: int, payload: str, *, gid: int = 0, uid: int = 20001) -> dict[str, Any]:
    """One of the core internal approval messages (1001 friend, 1002 invite)."""

    return {
        "post_type": "message",
        "message_type": "internal",
        "message": payload,
        "message_id": kind,
        "group_id": gid,
        "user_id": uid,
    }


def ev(
    name: str,
    payload: dict[str, Any],
    *,
    min_calls: int = 0,
    quiet_ms: int | None = None,
    timeout_ms: int | None = None,
) -> dict[str, Any]:
    expect: dict[str, Any] = {"min_calls": min_calls}
    if quiet_ms is not None:
        expect["quiet_ms"] = quiet_ms
    if timeout_ms is not None:
        expect["timeout_ms"] = timeout_ms
    return {"name": name, "payload": payload, "expect": expect}


def scenario(
    name: str,
    plugin: str,
    description: str,
    events: list[dict[str, Any]],
    *,
    plugin_config: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    fake: dict[str, Any] | None = None,
    normalize: list[dict[str, Any]] | None = None,
    excluded: str = "",
) -> dict[str, Any]:
    # Fill message ids that no scenario cares about at definition time from
    # the per-scenario event index.  This keeps capture output independent of
    # how many scenarios/events were added before this one (a global counter
    # would rewrite unrelated goldens whenever a new scenario is inserted).
    for index, item in enumerate(events):
        payload = item["payload"]
        if (
            payload.get("post_type") == "message"
            and payload.get("message_type") in {"group", "private"}
            and payload.get("message_id") is None
        ):
            payload["message_id"] = 2000 + index
    return {
        "name": name,
        "plugin": plugin,
        "description": description,
        "events": events,
        "plugin_config": plugin_config or {},
        "state": state or {},
        "fake": fake or {},
        "normalize": normalize or [],
        "excluded": excluded,
    }


SCENARIOS: list[dict[str, Any]] = []


# ------------------------------------------------------------------ auto114
SCENARIOS.append(
    scenario(
        "auto114_homo_group",
        "auto114",
        "*homo number argument enters the C++ getans algorithm; read receipt and reply are observed.",
        [
            ev("homo_114514", group("*homo 114514", uid=20001), min_calls=2),
            ev("homo_123", group("*homo 123", uid=20002), min_calls=2),
            ev("homo_negative", group("*homo -1", uid=20003), min_calls=2),
            ev("homo_without_star", group("homo 42", uid=20004), min_calls=2),
        ],
    )
)


# --------------------------------------------------------------------- fudu
SCENARIOS.append(
    scenario(
        "fudu_repeat_group",
        "fudu",
        "The fifth consecutive identical group message is read and echoed; the sixth is not.",
        [
            ev("repeat_1_noop", group("复读测试", uid=20001), min_calls=0),
            ev("repeat_2_noop", group("复读测试", uid=20002), min_calls=0),
            ev("repeat_3_noop", group("复读测试", uid=20003), min_calls=0),
            ev("repeat_4_noop", group("复读测试", uid=20004), min_calls=0),
            ev("repeat_5_echo", group("复读测试", uid=20005), min_calls=2),
            ev("repeat_6_noop", group("复读测试", uid=20006), min_calls=0),
            ev("different_resets", group("换一句", uid=20007), min_calls=0),
            ev(
                "repeat_after_reset_1",
                group("再复读", uid=20008),
                min_calls=0,
            ),
            ev("repeat_after_reset_2", group("再复读", uid=20009), min_calls=0),
            ev("repeat_after_reset_3", group("再复读", uid=20010), min_calls=0),
            ev("repeat_after_reset_4", group("再复读", uid=20011), min_calls=0),
            ev("repeat_after_reset_5", group("再复读", uid=20012), min_calls=2),
            ev("private_never_triggers", private("再复读", uid=20001), min_calls=0),
        ],
    )
)


# ----------------------------------------------------------------- original
SCENARIOS.append(
    scenario(
        "original_two_step",
        "original",
        "Two-step raw-message inspection, CQ encoding of the echoed second message and help text.",
        [
            ev("arm_pending", group(".original", uid=20001), min_calls=2),
            ev(
                "echo_encoded",
                group("[CQ:at,qq=10000] a &lt; b [CQ:image,file=x.jpg]", uid=20001),
                min_calls=2,
            ),
            ev("after_echo_no_pending", group("plain follow-up", uid=20001), min_calls=0),
            ev("help_exact", group(".original.help", uid=20002), min_calls=1),
            ev(
                "reply_style_arm_and_echo",
                group(".original", uid=20003),
                min_calls=2,
            ),
            ev("reply_style_echo", group("raw & <tag>", uid=20003), min_calls=2),
        ],
    )
)


# --------------------------------------------------------------------- luck
LUCK_RULES = [
    {
        "op": "message_regex",
        "pattern": "(你今天的人品值是)\\d+",
        "replacement": "\\1<luck>",
    }
]
SCENARIOS.append(
    scenario(
        "luck_jrrp_aliases",
        "luck",
        "jrrp aliases produce a CQ-reply with today's mt19937-derived value; the value "
        "depends on the capture date so only the stable text/shape is normalised. "
        "Existing unit tests pin the seed/algorithm itself.",
        [
            ev("jrrp_private", private("jrrp", uid=20001), min_calls=1),
            ev("dot_jrrp_group", group(".jrrp", uid=20002), min_calls=1),
            ev("chinese_group", group("今日人品", uid=20003), min_calls=1),
            ev("dot_chinese_private", private(".今日人品", uid=OP), min_calls=1),
            ev("trimmed_alias", group("  jrrp  ", uid=20004), min_calls=1),
            ev("not_an_alias", group("jrpp", uid=20005), min_calls=0),
        ],
        normalize=LUCK_RULES,
    )
)


# ----------------------------------------------------------------- httpcats
SCENARIOS.append(
    scenario(
        "httpcats_codes",
        "httpcats",
        "httpcats status-code replies (valid and out-of-range values mapped to 404).",
        [
            ev("code_404", group("httpcats 404", uid=20001), min_calls=2),
            ev("code_200_with_space", group("httpcat 200", uid=20002), min_calls=2),
            ev("code_99_defaults_404", group("httpcats 99", uid=20003), min_calls=2),
            ev("code_600_defaults_404", group("httpcats 600", uid=20004), min_calls=2),
            ev("prefix_with_suffix", group("httpcats 418 extra", uid=20005), min_calls=2),
        ],
        excluded="getJapaneseImage triggers a real request to dmoe.cc and is not captured.",
    )
)


# ---------------------------------------------------------------------- ocr
OCR_IMAGE_URL = "https://example.invalid/synthetic-ocr.png"
SCENARIOS.append(
    scenario(
        "ocr_pending_and_fake_api",
        "ocr",
        "No-image prompt, pending swallow, and OCR formatting from a fake ocr_image response.",
        [
            ev("ask_for_image", private(".ocr", uid=20001), min_calls=1),
            ev("pending_message_swallowed", private("普通消息", uid=20001), min_calls=0),
            ev(
                "ocr_with_cq_image",
                private(f".ocr [CQ:image,file=synthetic.png,url={OCR_IMAGE_URL}]", uid=20001),
                min_calls=2,
            ),
            ev("after_ocr_no_pending", private("后面的消息", uid=20001), min_calls=0),
            ev("uppercase_prefix", group(".OCR", uid=20002), min_calls=1),
            ev("other_user_not_swallowed", group("hello", uid=20003), min_calls=0),
        ],
        fake={
            "responses": {
                "ocr_image": {
                    "status": "ok",
                    "retcode": 0,
                    "data": [
                        {"text": "hello", "pt1": {"y": 10}, "pt3": {"y": 20}},
                        {"text": "world", "pt1": {"y": 12}, "pt3": {"y": 22}},
                        {"text": "next line", "pt1": {"y": 100}, "pt3": {"y": 110}},
                    ],
                }
            }
        },
    )
)


# --------------------------------------------------------------- nativeQuery
SCENARIOS.append(
    scenario(
        "nativequery_styled_response",
        "nativeQuery",
        "Operator-only .nq forwards a parsed JSON body and renders the fake API response "
        "in JsonCpp StyledWriter format. The fake endpoint never touches the network.",
        [
            ev("op_styled_object", private('.nq get_status {"a": 1}', uid=OP), min_calls=2),
            ev(
                "op_styled_nested_array",
                private('.nq synthetic_echo {"items": [1, 2, 3], "ok": true}', uid=OP),
                min_calls=2,
            ),
            ev(
                "non_op_ignored",
                private('.nq get_status {"a": 2}', uid=20002),
                min_calls=0,
            ),
            ev(
                "op_empty_json_object",
                private(".nq get_status {}", uid=OP),
                min_calls=2,
            ),
        ],
        fake={
            "responses": {
                "get_status": {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"b": [1, 2], "a": "text", "nested": {"flag": True}},
                },
                "synthetic_echo": {
                    "ok": True,
                    "items": [1, 2, 3],
                    "label": "synthetic",
                    "empty": {},
                },
            }
        },
    )
)


# ------------------------------------------------------------- auto_approve
SCENARIOS.append(
    scenario(
        "auto_approve_controls_and_internal_requests",
        "auto_approve",
        "OP controls, invalid values, permission gating, persisted switches and the "
        "internal friend/invite approval API calls.",
        [
            ev("help_op", private("approve.help", uid=OP), min_calls=1),
            ev("usage_op", private("approve", uid=OP), min_calls=1),
            ev("status_initial", private("approve.status", uid=OP), min_calls=1),
            ev("non_op_status_ignored", private("approve.status", uid=20002), min_calls=0),
            ev("non_op_group_ignored", group("approve.friend on", uid=20002), min_calls=0),
            ev("friend_off", private("approve.friend off", uid=OP), min_calls=1),
            ev("status_friend_off", private("approve.status", uid=OP), min_calls=1),
            ev("invalid_value", private("approve.friend maybe", uid=OP), min_calls=1),
            ev("status_unchanged", private("approve.status", uid=OP), min_calls=1),
            ev(
                "internal_friend_disabled",
                internal(1001, "friend-flag-disabled", uid=20001),
                min_calls=0,
            ),
            ev(
                "internal_invite_enabled",
                internal(1002, "invite-flag-one", gid=GID, uid=20001),
                min_calls=1,
            ),
            ev("invite_off_numeric", private("approve.invite 0", uid=OP), min_calls=1),
            ev(
                "internal_invite_disabled",
                internal(1002, "invite-flag-disabled", gid=GID, uid=20001),
                min_calls=0,
            ),
            ev("friend_true", private("approve.friend true", uid=OP), min_calls=1),
            ev("invite_on", private("approve.invite on", uid=OP), min_calls=1),
            ev("status_final", private("approve.status", uid=OP), min_calls=1),
            ev(
                "internal_friend_enabled",
                internal(1001, " friend-flag final ", uid=20001),
                min_calls=1,
            ),
            ev(
                "internal_invite_enabled_final",
                internal(1002, "invite flag final", gid=GID, uid=20001),
                min_calls=1,
            ),
            ev("group_op_status", group("approve.status", uid=OP), min_calls=1),
        ],
        plugin_config={
            "auto_approve/auto_approve.json": {
                "auto_friend": True,
                "auto_group_invite": True,
            }
        },
    )
)


# ----------------------------------------------------------------- birthday
BIRTHDAY_FAKE = {
    "members": [
        {"group_id": GID, "user_id": 20002, "role": "admin", "nickname": "Mod"},
        {"group_id": GID, "user_id": 20001, "role": "member", "nickname": "Member"},
    ],
    "group_members": {str(GID): [OP, 20001, 20002]},
}
SCENARIOS.append(
    scenario(
        "birthday_help_list_errors_and_management",
        "birthday",
        "Group-only date commands: public/admin help, empty list, add validation, "
        "date.list, admin-only delete and reminder-interval management.",
        [
            ev("help_member", group("date.help", uid=20001), min_calls=2),
            ev("help_op", group("date.help", uid=OP), min_calls=1),
            ev("list_empty", group("date.list", uid=20001), min_calls=1),
            ev("add_valid", group("date.add 0101 New Year", uid=20001), min_calls=1),
            ev("add_second_valid", group("date.add 1225 Christmas Party", uid=20001), min_calls=1),
            ev("add_invalid_date", group("date.add 1301 BadMonth", uid=20001), min_calls=1),
            ev("add_bad_format", group("date.add 123 Ally", uid=20001), min_calls=1),
            ev("list_sorted", group("date.list", uid=20001), min_calls=1),
            ev("del_by_member_denied", group("date.del New Year", uid=20001), min_calls=2),
            ev("del_by_group_admin", group("date.del New Year", uid=20002), min_calls=2),
            ev("del_missing_admin", group("date.del Missing", uid=20002), min_calls=2),
            ev("list_after_delete", group("date.list", uid=20001), min_calls=1),
            ev("inf_add_3", group("date.inf.add 3", uid=OP), min_calls=1),
            ev("inf_add_7", group("date.inf.add 7", uid=OP), min_calls=1),
            ev("inf_list_sorted", group("date.inf.list", uid=20001), min_calls=1),
            ev("inf_del_3", group("date.inf.del 3", uid=OP), min_calls=1),
            ev("inf_list_after_del", group("date.inf.list", uid=20001), min_calls=1),
            ev("inf_add_member_denied", group("date.inf.add 5", uid=20001), min_calls=2),
            ev("private_ignored", private("date.help", uid=20001), min_calls=0),
            ev("unknown_command", group("date.nope", uid=20001), min_calls=1),
        ],
        plugin_config={"birthday/birthday.json": {}},
        fake=BIRTHDAY_FAKE,
    )
)


# ---------------------------------------------------------------------- cat
SCENARIOS.append(
    scenario(
        "cat_help_and_no_cat_errors",
        "cat",
        "Cat help and messages for users without a cat; adopt without a name does not create one.",
        [
            ev("help", group("*cat.help", uid=20001), min_calls=1),
            ev("play_without_cat", group("*cat.play", uid=20001), min_calls=1),
            ev("info_without_cat", group("*cat.info", uid=20001), min_calls=1),
            ev("rename_without_cat", group("*cat.rename kitten", uid=20001), min_calls=1),
            ev("adopt_without_name", group("*cat.adopt", uid=20002), min_calls=1),
            ev("private_without_cat", private("*cat.feed", uid=20003), min_calls=1),
        ],
        plugin_config={"cat/user_list.json": []},
    )
)


# ----------------------------------------------------------------- informer
SCENARIOS.append(
    scenario(
        "informer_help_add_list_del",
        "informer",
        "Reminder help, add/list/del flow, validation messages and empty-list silence.",
        [
            ev("help", group("inform.help", uid=20001), min_calls=1),
            ev("list_empty_sends_nothing", group("inform.list", uid=20001), min_calls=0),
            ev("add_fixed_time", group("inform.add 12:30 hello group", uid=20001), min_calls=1),
            ev("list_after_add", group("inform.list", uid=20001), min_calls=1),
            ev("add_invalid_hour", group("inform.add 25:00 bad", uid=20001), min_calls=1),
            ev("add_missing_message", group("inform.add", uid=20001), min_calls=1),
            ev("add_wildcard_hour", group("inform.add *:00 top of hour", uid=20001), min_calls=1),
            ev("list_with_wildcard", group("inform.list", uid=20001), min_calls=1),
            ev("del_first", group("inform.del 0", uid=20001), min_calls=1),
            ev("list_after_del", group("inform.list", uid=20001), min_calls=1),
            ev("private_scope_add", private("inform.add 7-09:05 weekend", uid=20002), min_calls=1),
            ev("private_scope_list", private("inform.list", uid=20002), min_calls=1),
            ev("group_scope_unaffected", group("inform.list", uid=20001), min_calls=1),
        ],
        state={"informer/informer.json": []},
    )
)


# --------------------------------------------------------------- randomReply
SCENARIOS.append(
    scenario(
        "randomreply_permissions_and_management",
        "randomReply",
        "rp.list permission variants, group member filtering, rp.add/del permission paths and "
        "validation. Configured senders here have possibility 0 so no random auto-reply fires. "
        "The reference eagerly probes get_group_member_info before every rp.* command and the "
        "Python port mirrors that probe, so the full call sequence is compared exactly.",
        [
            ev("list_private_non_op", private("rp.list", uid=20003), min_calls=1),
            ev("list_private_op", private("rp.list", uid=OP), min_calls=1),
            ev("list_group_member", group("rp.list", uid=20003), min_calls=2),
            ev("add_group_member_denied", group("rp.add 6001 50 hello", uid=20003), min_calls=1),
            ev("add_group_admin_ok", group("rp.add 6001 50 hello", uid=20002), min_calls=2),
            ev(
                "add_possibility_too_high", private("rp.add 6001 150 too high", uid=OP), min_calls=1
            ),
            ev("add_missing_message", private("rp.add 6001 50", uid=OP), min_calls=1),
            ev("del_group_admin_ok", group("rp.del 6001", uid=20002), min_calls=2),
            ev("del_private_op_nonexistent", private("rp.del 9999", uid=OP), min_calls=1),
            ev("list_group_after_changes", group("rp.list", uid=20003), min_calls=2),
            ev("configured_user_poss_zero_private", private("anything", uid=5001), min_calls=0),
            ev("group_op_without_rp_command_no_reply", group("普通聊天", uid=20001), min_calls=0),
        ],
        plugin_config={
            "randomReply/randomReply.json": [
                {"userid": 5001, "poss": 0, "msg": "never sent due to zero probability"},
                {"userid": 5002, "poss": 100, "msg": "not triggered by this scenario"},
            ]
        },
        fake={
            "members": [
                {"group_id": GID, "user_id": 20002, "role": "admin", "nickname": "Mod"},
                {"group_id": GID, "user_id": 5001, "role": "member", "nickname": "ZeroProb"},
            ],
            "group_members": {str(GID): [OP, 20001, 20002, 20003, 5001]},
        },
    )
)


# --------------------------------------------------------------- warn_recorder
SCENARIOS.append(
    scenario(
        "warn_recorder_permissions_and_errors",
        "warn_recorder",
        "Group-admin gating, warning accumulation, clear/del and malformed-argument replies.",
        [
            ev("member_warn_denied", group("/warn 500 spam", uid=20001), min_calls=1),
            ev("admin_warn_first", group("/warn 500 spam", uid=20002), min_calls=3),
            ev(
                "admin_warn_second",
                group("/warn 500 second offense", uid=20002),
                min_calls=3,
            ),
            ev("admin_clear_ok", group("/warn.clear 500", uid=20002), min_calls=2),
            ev("admin_warn_again", group("/warn 500 again", uid=20002), min_calls=3),
            ev("clear_invalid_user", group("/warn.clear abc", uid=20002), min_calls=2),
            ev("del_index_out_of_range", group("/warn.del 500 9", uid=20002), min_calls=2),
            ev("del_ok", group("/warn.del 500 1", uid=20002), min_calls=2),
            ev("warn_missing_reason", group("/warn 500", uid=20002), min_calls=2),
            ev("warn_unknown_subcommand_silent", group("/warn.nope 500", uid=20002), min_calls=1),
            ev("private_message_ignored", private("/warn 500 x", uid=20002), min_calls=0),
        ],
        state={"warn_recorder/warns.json": {}},
        fake={
            "members": [
                {"group_id": GID, "user_id": 20002, "role": "admin", "nickname": "Mod"},
                {
                    "group_id": GID,
                    "user_id": 500,
                    "role": "member",
                    "nickname": "Offender",
                    "card": "",
                },
            ],
            "group_members": {str(GID): [OP, 20001, 20002, 500]},
        },
    )
)


# ----------------------------------------------------------------- responder
SCENARIOS.append(
    scenario(
        "responder_help_preset_triggers_and_management",
        "responder",
        "reply.help, preset trigger replies (including {{username}}), permission gating for "
        "add/list/del/trigger, admin add/del/list flow, and trigger_by restriction.",
        [
            ev("reply_help", group("reply.help", uid=20001), min_calls=1),
            ev("preset_ping", group("ping", uid=20002), min_calls=1),
            ev("preset_greet_with_username", group("greet", uid=20001), min_calls=2),
            ev("preset_gone", group("gone", uid=20002), min_calls=1),
            ev("private_op_list", private("reply.list 30001", uid=OP), min_calls=1),
            ev("member_add_denied", group("reply.add bad hi", uid=20003), min_calls=1),
            ev("admin_add_temp", group("reply.add temp hello", uid=20004), min_calls=2),
            ev("admin_list_after_add", group("reply.list", uid=20004), min_calls=2),
            ev("admin_del_temp", group("reply.del temp", uid=20004), min_calls=2),
            ev("deleted_trigger_silent", group("temp", uid=20001), min_calls=0),
            ev("admin_trigger_by_one", group("reply.trigger 1", uid=20004), min_calls=2),
            ev("restricted_member_silent", group("ping", uid=20002), min_calls=1),
            ev("restricted_op_replies", group("ping", uid=OP), min_calls=1),
            ev("private_trigger_lookup", private("ping 30001", uid=20002), min_calls=1),
        ],
        plugin_config={
            "responder/responder.json": {
                str(GID): {
                    "ping": "pong",
                    "greet": "Hello {{username}}!",
                    "gone": "removed response",
                },
                "trigger_by": {str(GID): 0},
            }
        },
        fake={
            "members": [
                {"group_id": GID, "user_id": 20002, "role": "member", "nickname": "Nick"},
                {"group_id": GID, "user_id": 20004, "role": "admin", "nickname": "Moderator"},
                {
                    "group_id": GID,
                    "user_id": 20001,
                    "role": "member",
                    "nickname": "Nick",
                    "card": "CardName",
                },
            ],
            "group_members": {str(GID): [OP, 20001, 20002, 20003, 20004]},
        },
    )
)


# -------------------------------------------------------------------- gemini
SCENARIOS.append(
    scenario(
        "gemini_help_reset_and_picture_prompt",
        "gemini",
        "Offline Gemini commands: .gem.help, .gem.reset, .gemvi.reset, .gemvi.help and "
        ".gemvi without an image. No model API is contacted.",
        [
            ev("gem_help", private(".gem.help", uid=20001), min_calls=1),
            ev("gem_reset", private(".gem.reset", uid=20001), min_calls=1),
            ev("gemvi_help", private(".gemvi.help", uid=20001), min_calls=1),
            ev("gemvi_reset", private(".gemvi.reset", uid=20001), min_calls=1),
            ev("gemvi_picture_please", private(".gemvi", uid=20001), min_calls=1),
            ev("gemvi_with_text_no_image", private(".gemvi describe this", uid=20002), min_calls=1),
            ev("non_gem_ignored", private("hello .gem ignored", uid=20001), min_calls=0),
        ],
        plugin_config={
            "gemini/gemini.json": {
                "keys": ["synthetic-gemini-key-not-real"],
                "mode": ["default"],
                "modes": {"default": []},
                "black_list": [],
            }
        },
        excluded=".gem <text> and .gemvi with an image would contact Google; not captured.",
    )
)


# -------------------------------------------------------------------- openai
OPENAI_PRESET = {
    "base_url": "https://api.openai.com",
    "model": "gpt-4o-mini",
    "keys": [""],
    "mode": ["default"],
    "default": [{"role": "system", "content": "You are a helpful assistant."}],
    "black_list": ["股票"],
    "compress_summary_prompt": "",
    "compress_recent_rounds": 10,
    "MAX_TOKEN": 4000,
    "MAX_REPLY": 700,
    "RED_LINE": 1000,
    "timeout": 120.0,
}
SCENARIOS.append(
    scenario(
        "openai_status_controls_and_reset",
        "openai",
        "Offline .ai control commands: status, reset, sw/debug toggles, set thresholds, "
        "mode change and permission errors. No chat-completion endpoint is contacted.",
        [
            ev("status_initial", private(".ai.status", uid=20001), min_calls=1),
            ev("sw_non_op", private(".ai.sw", uid=20001), min_calls=1),
            ev("sw_op_off", private(".ai.sw maintenance", uid=OP), min_calls=1),
            ev("status_while_sw_off", private(".ai.status", uid=20001), min_calls=1),
            ev("sw_op_on", private(".ai.sw", uid=OP), min_calls=1),
            ev("debug_op_on", private(".ai.debug", uid=OP), min_calls=1),
            ev("debug_op_off", private(".ai.debug", uid=OP), min_calls=1),
            ev("set_non_op", private(".ai.set reply 800", uid=20001), min_calls=1),
            ev("set_reply", private(".ai.set reply 800", uid=OP), min_calls=1),
            ev("set_token", private(".ai.set token 5000", uid=OP), min_calls=1),
            ev("set_red", private(".ai.set red 1200", uid=OP), min_calls=1),
            ev("set_compress", private(".ai.set compress 3", uid=OP), min_calls=1),
            ev("set_compress_zero", private(".ai.set compress 0", uid=OP), min_calls=1),
            ev("set_unknown_type", private(".ai.set bogus 1", uid=OP), min_calls=1),
            ev("set_missing_value", private(".ai.set reply", uid=OP), min_calls=1),
            ev("status_after_settings", private(".ai.status", uid=20001), min_calls=1),
            ev("change_non_op_private", private(".ai.change default", uid=20001), min_calls=1),
            ev("change_unknown_mode", private(".ai.change nonexistent", uid=20001), min_calls=1),
            ev("reset", private(".ai.reset", uid=20001), min_calls=1),
            ev("status_after_reset", private(".ai.status", uid=20001), min_calls=1),
        ],
        plugin_config={"openai/openai.json": OPENAI_PRESET},
        excluded=".ai <message> would contact the OpenAI-compatible endpoint; not captured.",
    )
)


# -------------------------------------------------------------------- NGgame
SCENARIOS.append(
    scenario(
        "nggame_help_state_and_join_flow",
        "NGgame",
        "NG help, state/join/create errors, creating a room, joining (including duplicate), "
        "one-player start refusal, state and abort. Target assignment (random) is not started.",
        [
            ev("help", group("*ng.help", uid=20001), min_calls=1),
            ev("state_no_game", group("*ng.state", uid=20001), min_calls=1),
            ev("join_no_game", group("*ng.join", uid=20001), min_calls=1),
            ev("go_no_game", group("*ng.go", uid=20001), min_calls=1),
            ev("create_room", group("*ng create", uid=20001), min_calls=1),
            ev("create_again", group("*ng create", uid=20002), min_calls=1),
            ev("join_first", group("*ng join", uid=20001), min_calls=2),
            ev("join_duplicate", group("*ng join", uid=20001), min_calls=1),
            ev("start_needs_two_players", group("*ng start", uid=20001), min_calls=1),
            ev("join_second", group("*ng join", uid=20002), min_calls=2),
            ev("state_join", group("*ng state", uid=20001), min_calls=1),
            ev("go_not_in_init", group("*ng.go", uid=20001), min_calls=1),
            ev("unknown_command", group("*ng frobnicate", uid=20001), min_calls=1),
            ev("abort_game", group("*ng.abort", uid=20002), min_calls=1),
            ev("state_after_abort", group("*ng state", uid=20001), min_calls=1),
            ev("private_not_a_player", private("*ng.help", uid=20001), min_calls=0),
        ],
        fake={
            "members": [
                {"group_id": GID, "user_id": 20001, "role": "member", "nickname": "Alice"},
                {"group_id": GID, "user_id": 20002, "role": "member", "nickname": "Bob"},
            ],
            "group_members": {str(GID): [OP, 20001, 20002]},
        },
    )
)


# ---------------------------------------------------------------- guessletter
SCENARIOS.append(
    scenario(
        "guessletter_help_settings_empty_bank",
        "guessletter",
        "Guess-letter help, status on an empty session/bank, count/range/scope setting replies, "
        "empty-bank start refusals, and private-chat silence.",
        [
            ev("help", group("*kai.help", uid=20001), min_calls=1),
            ev("alias_help", group("*ba.help", uid=20002), min_calls=1),
            ev("status_not_started", group("*kai status", uid=20001), min_calls=1),
            ev("count_5", group("*kai count 5", uid=20001), min_calls=1),
            ev("count_clamped_high", group("*kai count 99", uid=20001), min_calls=1),
            ev("count_clamped_low", group("*kai count 0", uid=20001), min_calls=1),
            ev("range_pinyin", group("*kai range pinyin", uid=20001), min_calls=1),
            ev("range_invalid", group("*kai range klingon", uid=20001), min_calls=1),
            ev("scope_all", group("*kai scope all", uid=20001), min_calls=1),
            ev("scope_named", group("*kai scope StrawberryJam", uid=20001), min_calls=1),
            ev("scopes_empty", group("*kai scopes", uid=20001), min_calls=1),
            ev("go_empty_bank", group("*kai go", uid=20001), min_calls=1),
            ev("start_empty_bank", group("*kai start", uid=20001), min_calls=1),
            ev("private_ignored", private("*kai.help", uid=20001), min_calls=0),
            ev("unknown_command_silent", group("*kai frobnicate", uid=20001), min_calls=0),
        ],
        plugin_config={"guessletter/letterbank.json": {}},
    )
)


# ------------------------------------------------------------------- guessmap
SCENARIOS.append(
    scenario(
        "guessmap_help_cooldown_and_empty_maps",
        "guessmap",
        "Static guessmap help, cooldown get/set permission paths, empty-map status, no-session "
        "silence and the empty-library start error.",
        [
            ev("help", group("*guess.help", uid=20001), min_calls=1),
            ev("cooldown_default", group("*guess_cd", uid=20001), min_calls=1),
            ev("cooldown_set_member_denied", group("*guess_cd 3", uid=20001), min_calls=2),
            ev("cooldown_set_op", group("*guess_cd 3", uid=OP), min_calls=1),
            ev("cooldown_after_set", group("*guess_cd", uid=20001), min_calls=1),
            ev("cooldown_negative", group("*guess_cd -1", uid=OP), min_calls=1),
            ev("check_empty_library", group("*guess_check", uid=20001), min_calls=1),
            ev("giveup_no_session", group("*guess_giveup", uid=20001), min_calls=0),
            ev("roll_no_session", group("*guess_roll", uid=20001), min_calls=0),
            ev("hint_no_session", group("*guess_hint", uid=20001), min_calls=0),
            ev("answer_no_session", group("*guess anything", uid=20001), min_calls=0),
            ev("unknown_subcommand_no_session", group("*guess_frobnicate", uid=20001), min_calls=0),
        ],
        plugin_config={"guessmap/maps.json": [], "guessmap/cooldown.json": {}},
    )
)

SCENARIOS.append(
    scenario(
        "guessmap_empty_library_start_error",
        "guessmap",
        "Starting a guessmap round with no maps must produce the reference error text. "
        "This scenario isolates the user-visible library-path wording from the other "
        "guessmap help/cooldown checks. The reference points at its legacy config layout "
        "(config/features/...); the Python rewrite intentionally uses config/plugins/... "
        "for every plugin, so only that path segment is normalised to the new layout "
        "before comparison. The relative ./resource/guessmap/images part is still compared.",
        [
            ev("start_easy_empty_library", group("*guess_start_easy", uid=20001), min_calls=1),
            ev("start_hard_empty_library", group("*guess_start_hard", uid=20002), min_calls=1),
        ],
        plugin_config={"guessmap/maps.json": [], "guessmap/cooldown.json": {}},
        normalize=[
            {
                "op": "message_regex",
                "pattern": "\\./config/features/guessmap/maps\\.json",
                "replacement": "./config/plugins/guessmap/maps.json",
            }
        ],
        excluded="Intentional deviation: config/features -> config/plugins rename in the "
        "empty-library hint only; corrected path is otherwise compared verbatim.",
    )
)


# ------------------------------------------------------------------ nonogram
SCENARIOS.append(
    scenario(
        "nonogram_help_quit_and_index_errors",
        "nonogram",
        "Nonogram help, quit reply, invalid level indices with an empty level bank, and the "
        "operator-only reload path.",
        [
            ev("help_private", private("*nonogram.help", uid=20001), min_calls=1),
            ev("help_group", group("*nonogram.help", uid=20001), min_calls=1),
            ev("quit_private", private("*nonogram.quit", uid=20001), min_calls=1),
            ev("quit_group", group("*nonogram.quit", uid=20001), min_calls=1),
            ev("level_one_empty_bank", private("*nonogram 1", uid=20001), min_calls=1),
            ev("level_zero_invalid", private("*nonogram 0", uid=20001), min_calls=1),
            ev("level_non_numeric_invalid", group("*nonogram abc", uid=20001), min_calls=1),
            ev("reload_non_op_silent", group("*nonogram.reload", uid=20001), min_calls=0),
            ev("reload_op", group("*nonogram.reload", uid=OP), min_calls=1),
        ],
        plugin_config={"nonogram/nonogram.json": []},
    )
)


# -------------------------------------------------------------- msg_forwarder
SCENARIOS.append(
    scenario(
        "msg_forwarder_help_permissions_and_forwarding",
        "msg_forwarder",
        "forward.help, malformed/permission-denied forward.set, an OP-configured forwarding "
        "rule, forwarding to private chat with group/member names, then rule deletion.",
        [
            ev("help", group("forward.help", uid=20001), min_calls=1),
            ev("malformed_set", group("forward.bad", uid=20001), min_calls=1),
            ev(
                "set_by_member_denied",
                group(f"forward.set {GID} 0 0 {OP}", uid=20001),
                min_calls=2,
            ),
            ev(
                "set_by_op",
                group(f"forward.set {GID} 0 0 {OP}", uid=OP),
                min_calls=1,
            ),
            ev("forwarded_message_to_op", group("hello forward", uid=5001), min_calls=3),
            ev(
                "del_by_op",
                group(f"forward.del {GID} 0 0 {OP}", uid=OP),
                min_calls=1,
            ),
            ev("message_after_deletion", group("after removal", uid=5001), min_calls=0),
        ],
        plugin_config={"forwarder/forwarder.json": []},
        fake={
            "members": [
                {"group_id": GID, "user_id": 5001, "role": "member", "nickname": "Alice"},
                {"group_id": GID, "user_id": 20001, "role": "member", "nickname": "Member"},
            ],
            "group_members": {str(GID): [OP, 20001, 5001]},
            "group_infos": {str(GID): "Test Group"},
        },
    )
)


# ------------------------------------------------------------------- img_fun
SCENARIOS.append(
    scenario(
        "img_fun_help",
        "img_fun",
        "Static image-processing help reply in group and private chat.",
        [
            ev("help_group", group("img_fun.help", uid=20001), min_calls=1),
            ev("help_private", private("img_fun.help", uid=20002), min_calls=1),
            ev("unrelated_message", group("hello", uid=20001), min_calls=0),
        ],
    )
)


# ----------------------------------------------------------------------- img
# An empty object selects the empty-library defaults on both implementations.
IMG_PRESET: dict[str, Any] = {}
SCENARIOS.append(
    scenario(
        "img_help_and_empty_library",
        "img",
        "美图 help and no-image list/search replies with an empty synthetic library.",
        [
            ev("help", group("美图 帮助", uid=20001), min_calls=1),
            ev("list_group_empty", group("美图 列表", uid=20001), min_calls=1),
            ev("search_group_no_match", group("美图 搜索 cat", uid=20001), min_calls=1),
            ev("private_help", private("美图 帮助", uid=20002), min_calls=1),
        ],
        plugin_config={"img/img.json": IMG_PRESET},
    )
)


# ---------------------------------------------------------------------- dice
DICE_EXPRESSIONS = [
    ".1+2*3",
    ".(1+2)*3",
    ".1/3",
    ".-2*3",
    ".2^3^2",
    ".min(1,2,3)",
    ".max(2,5)",
    ".1/0",
    ".2+2*2",
]
SCENARIOS.append(
    scenario(
        "dice_deterministic_expressions",
        "dice",
        "Dice parser/arithmetic/reply format for deterministic expressions.  Each "
        "expression starts with '.' because the reference plugin only accepts messages "
        "containing 'd'/'D' or a leading dot.",
        [
            ev(f"expr_{index}", group(expr, uid=20001 + index, mid=1200 + index), min_calls=1)
            for index, expr in enumerate(DICE_EXPRESSIONS)
        ],
    )
)

DICE_RANDOM_RULES = [
    {
        "op": "message_regex",
        "pattern": "(?m)^=\\(d20=\\d+\\)$",
        "replacement": "=(d20=<roll>)",
    },
    {
        "op": "message_regex",
        "pattern": "(?m)^=\\d+$",
        "replacement": "=<total>",
    },
    {
        "op": "message_regex",
        "pattern": "(?m)^=\\(2d6=\\d+=\\(\\d+\\+\\d+\\)\\)\\+1$",
        "replacement": "=(2d6=<sum>=(<a>+<b>))+1",
    },
]
SCENARIOS.append(
    scenario(
        "dice_random_shape",
        "dice",
        "One d20 and one 2d6+1 roll: random numbers are replaced by placeholders so the "
        "reply structure (CQ reply, expression echo, trace lines) is still compared.",
        [
            ev("d20_shape", group("d20", uid=20001, mid=1301), min_calls=1),
            ev("2d6_plus_1_shape", group("2d6+1", uid=20002, mid=1302), min_calls=1),
        ],
        normalize=DICE_RANDOM_RULES,
    )
)
