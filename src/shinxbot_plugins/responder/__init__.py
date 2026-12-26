"""Default ``responder`` function plugin: fixed trigger/reply messages.

State is stored in ``config/plugins/responder/responder.json`` as::

    {
      "<group_id>": {"<trigger>": "<response>", ...},
      ...,
      "trigger_by": {"<group_id>": 1}
    }

``trigger_by`` value ``1`` restricts arming triggers in that group to group
administrators/bot operators, ``0`` allows everyone (the default).

Supported commands (raw message prefix, exactly like the reference):

* ``reply.help``
* ``reply.add <trigger> <response>`` / ``reply.add <trigger>`` (second message)
* ``reply.add <group_id> <trigger> <response>`` in private chat
* ``reply.del [group_id] <trigger>``
* ``reply.trigger [group_id] <0|1>``
* ``reply.list [group_id]``

Private messages of the form ``<trigger> <group_id>`` look up a group trigger
and send its reply in the private chat.  ``{{username}}`` is replaced with the
sender's display name in the target group.  A stored response starting with
``[fwd]`` carries a serialized OneBot forward payload and is sent with
``send_private_forward_msg`` / ``send_group_forward_msg``.

Images in replies (CQ strings and forwarded message segments) are downloaded
into ``resource/reply/`` through ``ctx.http.download`` and rewritten to local
``file://`` CQ images.  CQ image file names are treated as untrusted input:
only a sanitized basename inside ``resource/reply/`` is ever written.  Pending
"send the response in a second message" state is scoped per chat, expires, and
is bounded in size so it cannot swallow unrelated messages forever.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import (
    cq_decode,
    expand_string_to_message_array,
    message_array_to_string,
    my_string_to_uint64,
    trim,
)

__all__ = [
    "CONFIG_FILENAME",
    "HELP_SHORT",
    "HELP_TEXT",
    "PENDING_TTL_SECONDS",
    "PLUGIN",
    "Responder",
    "jsoncpp_styled",
    "safe_reply_filename",
]

CONFIG_FILENAME = "responder.json"

HELP_TEXT = (
    "固定消息回复功能。\n"
    "格式：reply.add [trigger] [response]（仅限群聊）\n"
    "格式：reply.add [group_id] [trigger] [response]（仅限私聊）\n"
    "trigger为触发消息，response为回复消息，支持{{username}}变量。"
    "（response可以在第二条消息中发出）\n"
    "reply.del [trigger]\n"
    "reply.del [group_id] [trigger]\n"
    "若为特殊触发词 $m_welcome 设置了内容, 这个触发词将在有新人入群时自动触发\n"
    "只能由群管理员操作。"
)
HELP_SHORT = "固定消息回复功能：reply.help"

ADD_PRIVATE_ERROR = (
    "参数错误。请使用 reply.add [group_id] [trigger] [response] "
    "格式（response可以在第二条消息中发出）"
)
ADD_USAGE = "请使用 reply.add [trigger] [response] 格式（response可以在第二条消息中发出）"
SEND_MESSAGE_PROMPT = "请发送消息"
ADD_SUCCESS = "添加成功"
DEL_SUCCESS = "删除成功"
DEL_NOT_FOUND = "没有找到对应的触发消息"
TRIGGER_PRIVATE_ERROR = "参数错误。请使用 reply.trigger [group_id] [0/1] 格式"
TRIGGER_PERMISSION = "只有群管理员可以设置触发人"
TRIGGER_INVALID = "参数错误。0: 全员；1：管理"
LIST_PRIVATE_ERROR = "参数错误。请使用 reply.list [group_id] 格式"
FORWARD_FAILED = "获取转发消息失败"

PENDING_TTL_SECONDS = 600.0
MAX_PENDING = 4096
_U64_MAX = (1 << 64) - 1
_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1
_CQ_UNSAFE = set('<>:"/\\|?*,[]&')
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_HTTP_SCHEMES = {"http", "https"}

PendingKey = tuple[str, int, int]


# ---------------------------------------------------------------- parsing
def _parse_u64_prefix(text: str) -> int | None:
    """Non-negative ``std::stoull`` prefix semantics (minus is rejected)."""

    index = 0
    length = len(text)
    while index < length and text[index] in " \t\r\n\v\f":
        index += 1
    if index < length and text[index] == "+":
        index += 1
    elif index < length and text[index] == "-":
        # C++ stoull wraps negative values modulo 2**64; such ids are never
        # meaningful group ids here, so treat them as invalid input.
        return None
    start = index
    value = 0
    while index < length and "0" <= text[index] <= "9":
        value = value * 10 + (ord(text[index]) - 48)
        if value > _U64_MAX:
            return None
        index += 1
    if index == start:
        return None
    return value


def _parse_stoi_prefix(text: str) -> int | None:
    """``std::stoi`` prefix semantics; ``None`` on failure/out of range."""

    index = 0
    length = len(text)
    while index < length and text[index] in " \t\r\n\v\f":
        index += 1
    sign = 1
    if index < length and text[index] in "+-":
        if text[index] == "-":
            sign = -1
        index += 1
    start = index
    value = 0
    while index < length and "0" <= text[index] <= "9":
        value = value * 10 + (ord(text[index]) - 48)
        if value > _I32_MAX + 1:
            return None
        index += 1
    if index == start:
        return None
    result = sign * value
    if result < _I32_MIN or result > _I32_MAX:
        return None
    return result


def _split_private_group(body: str) -> tuple[int, str] | None:
    """Parse ``<group_id> <rest>`` for a private-chat management command."""

    space = body.find(" ")
    if space < 0:
        return None
    group_id = _parse_u64_prefix(body[:space])
    if group_id is None or group_id == 0:
        return None
    return group_id, trim(body[space + 1 :])


def _config_string(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return None


# --------------------------------------------------------------- filenames
def safe_reply_filename(raw_name: str) -> str:
    """Return a safe single-component file name for ``resource/reply``.

    Directory components (``/`` and ``\\``), control characters, Windows
    invalid/ADS characters and CQ delimiters are removed/replaced; reserved
    device names are prefixed and overlong names are replaced by a stable
    hash plus the original extension.  Normal QQ attachment file names such
    as ``6AA2D5B1....png`` are returned unchanged.
    """

    decoded = cq_decode(str(raw_name or ""))
    base = decoded.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned: list[str] = []
    for char in base:
        code = ord(char)
        if code < 32 or code == 127:
            continue
        cleaned.append("_" if char in _CQ_UNSAFE else char)
    name = "".join(cleaned).rstrip(". ")
    if name in {"", ".", ".."}:
        name = ""
    else:
        stem = name.split(".", 1)[0].strip().upper()
        if stem in _WINDOWS_RESERVED:
            name = "_" + name
    if not name:
        digest = hashlib.sha1(str(raw_name).encode("utf-8", "surrogatepass")).hexdigest()[:16]
        name = "image_" + digest
    if len(name) > 150:
        digest = hashlib.sha1(name.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        stem, dot, suffix = name.rpartition(".")
        if dot and 0 < len(suffix) <= 16:
            name = f"{digest}.{suffix}"
        else:
            name = digest
    return name


def _is_http_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in _HTTP_SCHEMES and bool(parts.netloc)


# ----------------------------------------------------------- JSON formatting
def _styled_json(value: Any, level: int) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        # jsoncpp's StyledWriter escapes non-ASCII as lowercase \uXXXX.
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, list):
        if not value:
            return "[]"
        # jsoncpp keeps short arrays of scalars on one line and uses
        # "[ a, b ]"; nested non-empty containers or long lines are multiline.
        multiline = len(value) * 3 >= 74 or any(
            isinstance(item, (list, dict)) and len(item) > 0 for item in value
        )
        rendered = [_styled_json(item, level + 1) for item in value]
        if not multiline:
            line_length = 4 + (len(value) - 1) * 2 + sum(len(item) for item in rendered)
            multiline = line_length >= 74
        if not multiline:
            return "[ " + ", ".join(rendered) + " ]"
        pad = "   " * (level + 1)
        inner = ",\n".join(pad + item for item in rendered)
        return "[\n" + inner + "\n" + "   " * level + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        pad = "   " * (level + 1)
        parts = []
        for key in sorted(value, key=lambda item: str(item)):
            encoded_key = json.dumps(str(key), ensure_ascii=True)
            parts.append(pad + encoded_key + " : " + _styled_json(value[key], level + 1))
        return "{\n" + ",\n".join(parts) + "\n" + "   " * level + "}"
    return json.dumps(value, ensure_ascii=True)


def jsoncpp_styled(value: Any) -> str:
    """Render JSON like jsoncpp's ``Json::Value::toStyledString()``.

    Three-space indentation, ``"key" : value`` separators, sorted object keys
    and a trailing newline.  Valid JSON for all inputs used by the plugin.
    """

    return _styled_json(value, 0) + "\n"


@dataclass(slots=True)
class _PendingAdd:
    group_id: int
    trigger: str
    expires_at: float


# ------------------------------------------------------------------- plugin
class Responder(Plugin):
    name = "responder"
    version = "1.0.0"
    description = "固定消息回复功能"
    kind = "function"
    resource_name = "reply"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._replies: dict[int, dict[str, str]] = {}
        self._trigger_by: dict[int, bool] = {}
        self._pending: dict[PendingKey, _PendingAdd] = {}
        self.pending_ttl = PENDING_TTL_SECONDS
        self.max_pending = MAX_PENDING

    async def setup(self) -> None:
        reply_dir = self.ctx.resource_root / "reply"
        reply_dir.mkdir(parents=True, exist_ok=True)
        self.ctx.backup_add(reply_dir, rele_path="resource/reply/")
        self._load_config()

    async def teardown(self) -> None:
        self._pending.clear()
        self._replies.clear()
        self._trigger_by.clear()

    # ----------------------------------------------------------- persistence
    def _load_config(self) -> None:
        try:
            data = self.ctx.load_config({}, CONFIG_FILENAME)
        except Exception as exc:
            self.ctx.logger.warning(f"failed to load responder config: {exc}")
            data = {}
        replies: dict[int, dict[str, str]] = {}
        trigger_by: dict[int, bool] = {}
        if isinstance(data, dict):
            for key, value in data.items():
                if key == "trigger_by":
                    continue
                if not isinstance(value, dict):
                    continue
                group_id = _parse_u64_prefix(str(key))
                if group_id is None:
                    continue
                group: dict[str, str] = {}
                for trigger, response in value.items():
                    text = _config_string(response)
                    if text is not None:
                        group[str(trigger)] = text
                replies[group_id] = group
            raw_trigger = data.get("trigger_by")
            if isinstance(raw_trigger, dict):
                for key, value in raw_trigger.items():
                    group_id = _parse_u64_prefix(str(key))
                    if group_id is None:
                        continue
                    if isinstance(value, bool):
                        flag = value
                    elif isinstance(value, (int, float)):
                        flag = int(value) == 1
                    elif isinstance(value, str):
                        try:
                            flag = int(value.strip()) == 1
                        except ValueError:
                            continue
                    else:
                        continue
                    trigger_by[group_id] = flag
        self._replies = replies
        self._trigger_by = trigger_by

    def _save(self) -> None:
        payload: dict[str, Any] = {}
        for group_id in sorted(self._replies):
            group = self._replies[group_id]
            payload[str(group_id)] = {trigger: group[trigger] for trigger in sorted(group)}
        if self._trigger_by:
            payload["trigger_by"] = {
                str(group_id): (1 if flag else 0)
                for group_id, flag in sorted(self._trigger_by.items())
            }
        self.ctx.save_config(payload, CONFIG_FILENAME)

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self._load_config()
        return True

    # -------------------------------------------------------------- helpers
    async def _is_admin_or_op(self, user_id: int, group_id: int) -> bool:
        if self.ctx.bot.is_op(user_id):
            return True
        try:
            return bool(await self.ctx.bot.is_group_admin(group_id, user_id))
        except Exception as exc:
            self.ctx.logger.warning(f"failed to query group role: {exc}")
            return False

    @staticmethod
    def _pending_key(meta: MsgMeta) -> PendingKey:
        if meta.message_type == "group":
            return ("group", int(meta.group_id), int(meta.user_id))
        return (str(meta.message_type), 0, int(meta.user_id))

    def _prune_pending(self, now: float) -> None:
        expired = [key for key, item in self._pending.items() if item.expires_at <= now]
        for key in expired:
            self._pending.pop(key, None)

    def _take_pending(self, key: PendingKey, now: float) -> _PendingAdd | None:
        item = self._pending.get(key)
        if item is None:
            return None
        if item.expires_at <= now:
            self._pending.pop(key, None)
            return None
        self._pending.pop(key, None)
        return item

    def _arm_pending(self, key: PendingKey, item: _PendingAdd, now: float) -> None:
        self._prune_pending(now)
        self._pending.pop(key, None)
        limit = max(1, int(self.max_pending))
        while len(self._pending) >= limit:
            oldest = next(iter(self._pending))
            self._pending.pop(oldest, None)
        self._pending[key] = item

    # ------------------------------------------------------------- commands
    async def _handle_add(self, body: str, meta: MsgMeta) -> None:
        group_id = int(meta.group_id)
        if meta.message_type != "group":
            parsed = _split_private_group(body)
            if parsed is None:
                await self.ctx.bot.send(ADD_PRIVATE_ERROR, meta)
                return
            group_id, body = parsed
        if not await self._is_admin_or_op(meta.user_id, group_id):
            return
        if body == "":
            await self.ctx.bot.send(ADD_USAGE, meta)
            return
        space_pos = body.find(" ")
        if space_pos < 0:
            space_pos = body.find("[")
        if space_pos < 0:
            await self.ctx.bot.send(SEND_MESSAGE_PROMPT, meta)
            now = time.monotonic()
            self._arm_pending(
                self._pending_key(meta),
                _PendingAdd(group_id, body, now + float(self.pending_ttl)),
                now,
            )
            return
        trigger = trim(body[:space_pos])
        response = trim(body[space_pos + 1 :])
        reply = await self._get_reply_message(response, meta)
        self._replies.setdefault(group_id, {})[trigger] = reply
        self._save()
        await self.ctx.bot.send(ADD_SUCCESS, meta)

    async def _handle_del(self, body: str, meta: MsgMeta) -> None:
        group_id = int(meta.group_id)
        if meta.message_type != "group":
            parsed = _split_private_group(body)
            if parsed is None:
                # The reference uses the reply.add wording for this error.
                await self.ctx.bot.send(ADD_PRIVATE_ERROR, meta)
                return
            group_id, body = parsed
        if not await self._is_admin_or_op(meta.user_id, group_id):
            return
        trigger = trim(body)
        group = self._replies.get(group_id)
        if group is not None and trigger in group:
            del group[trigger]
            self._save()
            await self.ctx.bot.send(DEL_SUCCESS, meta)
        else:
            await self.ctx.bot.send(DEL_NOT_FOUND, meta)

    async def _handle_trigger(self, body: str, meta: MsgMeta) -> None:
        group_id = int(meta.group_id)
        if meta.message_type != "group":
            parsed = _split_private_group(body)
            if parsed is None:
                await self.ctx.bot.send(TRIGGER_PRIVATE_ERROR, meta)
                return
            group_id, body = parsed
        if not await self._is_admin_or_op(meta.user_id, group_id):
            await self.ctx.bot.send(TRIGGER_PERMISSION, meta)
            return
        value = _parse_stoi_prefix(trim(body))
        if value is None:
            await self.ctx.bot.send(TRIGGER_INVALID, meta)
            return
        flag = value == 1
        self._trigger_by[group_id] = flag
        self._save()
        await self.ctx.bot.send("触发人设置为管理" if flag else "触发人设置为全员", meta)

    async def _handle_list(self, raw: str, meta: MsgMeta) -> None:
        if meta.message_type == "group":
            group_id = int(meta.group_id)
        else:
            parsed_id = _parse_u64_prefix(trim(raw[10:]))
            if parsed_id is None or parsed_id == 0:
                await self.ctx.bot.send(LIST_PRIVATE_ERROR, meta)
                return
            group_id = parsed_id
        if not await self._is_admin_or_op(meta.user_id, group_id):
            return
        lines = "".join(f"{trigger}\n" for trigger in sorted(self._replies.get(group_id, {})))
        await self.ctx.bot.send(lines, meta)

    # -------------------------------------------------------------- message
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if meta.message_type not in ("group", "private"):
            return
        raw = message.text
        key = self._pending_key(meta)
        now = time.monotonic()
        pending = self._take_pending(key, now)
        if pending is not None:
            reply = await self._get_reply_message(raw, meta)
            self._replies.setdefault(pending.group_id, {})[pending.trigger] = reply
            self._save()
            await self.ctx.bot.send(ADD_SUCCESS, meta)
            return

        if raw == "reply.help":
            await self.ctx.bot.send(HELP_TEXT, meta)
            return
        if raw.startswith("reply.add "):
            await self._handle_add(trim(raw[len("reply.add ") :]), meta)
            return
        if raw.startswith("reply.del "):
            await self._handle_del(trim(raw[len("reply.del ") :]), meta)
            return
        if raw.startswith("reply.trigger "):
            await self._handle_trigger(trim(raw[len("reply.trigger ") :]), meta)
            return
        if raw.startswith("reply.list"):
            await self._handle_list(raw, meta)
            return

        if meta.message_type == "private":
            text = trim(raw)
            space_pos = text.find(" ")
            if space_pos < 0:
                return
            group_id = my_string_to_uint64(text[space_pos + 1 :])
            text = text[:space_pos]
        else:
            text = raw
            group_id = int(meta.group_id)
            if self._trigger_by.get(group_id, False) and not self.ctx.bot.is_op(meta.user_id):
                if not await self._is_admin_or_op(meta.user_id, group_id):
                    return
        if group_id == 0:
            return
        await self._send_reply_by_trigger(group_id, trim(text), meta)

    async def _send_reply_by_trigger(self, group_id: int, trigger: str, meta: MsgMeta) -> None:
        if group_id == 0:
            return
        stored = self._replies.get(group_id, {}).get(trim(trigger))
        if stored is None:
            return
        response = stored
        if "{{username}}" in response:
            try:
                username = await self.ctx.bot.get_username(meta.user_id, group_id)
            except Exception as exc:
                self.ctx.logger.warning(f"failed to resolve username: {exc}")
                username = ""
            response = response.replace("{{username}}", username)

        if response.startswith("[fwd]"):
            try:
                payload = json.loads(response[5:])
            except (TypeError, ValueError) as exc:
                self.ctx.logger.error(f"invalid stored forward reply: {exc}")
                return
            if not isinstance(payload, dict) or "messages" not in payload:
                self.ctx.logger.error("invalid stored forward reply: missing messages")
                return
            messages = payload.get("messages")
            if meta.message_type == "private":
                await self.ctx.bot.call(
                    "send_private_forward_msg",
                    {"message": messages, "user_id": int(meta.user_id)},
                )
            else:
                await self.ctx.bot.call(
                    "send_group_forward_msg",
                    {"message": messages, "group_id": int(group_id)},
                )
            return
        await self.ctx.bot.send(response, meta)

    # --------------------------------------------------------------- images
    def _reply_dir(self) -> Any:
        return self.ctx.resource_root / "reply"

    async def _download_reply_image(self, raw_name: str, url: str) -> Any:
        if not _is_http_url(url):
            raise ValueError("unsupported image URL")
        reply_dir = self._reply_dir()
        reply_dir.mkdir(parents=True, exist_ok=True)
        root = reply_dir.resolve()
        name = safe_reply_filename(raw_name)
        target = root / name
        if target.parent != root:
            raise ValueError("unsafe reply image path")
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            digest = hashlib.sha1(name.encode("utf-8", "surrogatepass")).hexdigest()[:16]
            stem, dot, extension = name.rpartition(".")
            suffix = f".{extension}" if dot and 0 < len(extension) <= 16 else ""
            candidate = root / f"image_{digest}{suffix}"
            counter = 1
            while candidate.is_dir() or candidate.is_symlink():
                counter += 1
                candidate = root / f"image_{digest}_{counter}{suffix}"
            target = candidate
        await self.ctx.http.download(url.strip(), target)
        return target.resolve()

    async def _substitute_image_string(self, res: str) -> str:
        pos = 0
        while True:
            pos = res.find("[CQ:image", pos)
            if pos < 0:
                break
            end = res.find("]", pos)
            if end < 0:
                break
            segment = res[pos + 1 : end]
            params: dict[str, str] = {}
            for item in segment.split(",")[1:]:
                if "=" in item:
                    key, value = item.split("=", 1)
                    params.setdefault(key, value)
            raw_file = params.get("file")
            raw_url = params.get("url")
            if not raw_file or not raw_url:
                pos = end + 1
                continue
            try:
                local_path = await self._download_reply_image(raw_file, cq_decode(raw_url))
            except Exception as exc:
                self.ctx.logger.warning(f"failed to localize reply image: {type(exc).__name__}")
                pos = end + 1
                continue
            replacement = f"[CQ:image,file=file://{local_path},id=40000]"
            res = res[:pos] + replacement + res[end + 1 :]
            pos += len(replacement)
        return res

    async def _localize_segments(self, segments: list[Any]) -> list[Any]:
        localized: list[Any] = []
        for segment in segments:
            if not isinstance(segment, dict) or segment.get("type") != "image":
                localized.append(segment)
                continue
            data = segment.get("data")
            if not isinstance(data, dict):
                localized.append(segment)
                continue
            raw_file = data.get("file")
            raw_url = data.get("url")
            if not isinstance(raw_file, str) or not isinstance(raw_url, str):
                localized.append(segment)
                continue
            try:
                local_path = await self._download_reply_image(raw_file, cq_decode(raw_url))
            except Exception as exc:
                self.ctx.logger.warning(f"failed to localize forwarded image: {type(exc).__name__}")
                localized.append(segment)
                continue
            localized.append(
                {
                    "type": "image",
                    "data": {"file": f"file://{local_path}", "id": "40000"},
                }
            )
        return localized

    async def _localize_content(self, content: Any) -> str:
        if isinstance(content, str):
            if "[CQ:image" not in content:
                return content
            segments = expand_string_to_message_array(content)
            localized = await self._localize_segments(segments)
            return message_array_to_string(localized)
        if isinstance(content, list):
            localized = await self._localize_segments(content)
            return message_array_to_string(localized)
        if content is None:
            return ""
        return message_array_to_string(content)

    async def _substitute_json(self, messages: Any) -> list[dict[str, Any]]:
        if isinstance(messages, list):
            iterable = messages
        elif isinstance(messages, dict):
            iterable = list(messages.values())
        else:
            iterable = []
        result: list[dict[str, Any]] = []
        for item in iterable:
            if not isinstance(item, dict):
                continue
            sender = item.get("sender")
            nickname = sender.get("nickname") if isinstance(sender, dict) else None
            content = await self._localize_content(item.get("message"))
            result.append(
                {
                    "type": "node",
                    "data": {
                        "user_id": item.get("user_id"),
                        "nickname": nickname,
                        "content": content,
                        "time": item.get("time"),
                    },
                }
            )
        return result

    async def _get_reply_message(self, message: str, meta: MsgMeta) -> str:
        if "[CQ:forward" not in message:
            return await self._substitute_image_string(message)

        try:
            response = await self.ctx.bot.call(
                "get_forward_msg", {"message_id": int(meta.message_id)}
            )
        except Exception as exc:
            self.ctx.logger.error(f"Failed to get forward message: {exc}")
            await self.ctx.bot.send(FORWARD_FAILED, meta)
            return ""
        ok = isinstance(response, dict)
        if ok:
            retcode = response.get("retcode", 0)
            try:
                ok = int(retcode or 0) == 0
            except (TypeError, ValueError):
                ok = False
        if not ok or not isinstance(response.get("data"), dict):
            try:
                detail = jsoncpp_styled(response)
            except Exception:
                detail = repr(response)
            self.ctx.logger.error(f"Failed to get forward message: {detail}")
            await self.ctx.bot.send(FORWARD_FAILED, meta)
            return ""
        data = dict(response["data"])
        try:
            data["messages"] = await self._substitute_json(data.get("messages"))
        except Exception as exc:
            self.ctx.logger.error(f"Failed to get forward message: {exc}")
            await self.ctx.bot.send(FORWARD_FAILED, meta)
            return ""
        return "[fwd]" + jsoncpp_styled(data)

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return HELP_SHORT


PLUGIN = Responder
