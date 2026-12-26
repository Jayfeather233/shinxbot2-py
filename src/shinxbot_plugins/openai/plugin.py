"""Async port of the C++ ``gpt3_5`` (openai) plugin.

Commands (unchanged triggers from the C++ plugin)::

    .ai <text>                 chat with the model
    .ai.test <text>            echo the (black-list filtered) message; no API call
    .ai.reset                  clear the current session context
    .ai.status                 show model / thresholds / last usage / history size
    .ai.compress               summarise older messages and keep recent rounds
    .ai.change <mode>          switch prompt mode (private chat or bot OP)
    .ai.arc [list [page] | restore <index|file>]
    .ai.sw [reason]            toggle maintenance switch (bot OP only)
    .ai.debug                  toggle debug flag (bot OP only)
    .ai.set reply|token|red|compress <number>   (bot OP only)

Storage (see docs/plugin-development.md)::

    config/plugins/openai/openai.json
    data/plugins/openai/gpt3_5/<session>.json
    data/plugins/openai/gpt3_5/backups/<session>/<timestamp>.json
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import message_array_to_string, trim
from shinxbot.http import HttpRequestError
from shinxbot.storage import read_json, write_json

from .config import (
    CONFIG_FILENAME,
    DEFAULT_SUMMARY_PROMPT,
    OpenAISettings,
    build_saved_config,
    default_config,
    parse_settings,
)
from .formatting import (
    apply_black_list,
    get_history_length,
    is_context_length_error,
    normalize_message_content,
    parse_leading_reply,
    parse_stream_int,
    simplify_cq,
    simplify_cq_extended,
    split_command,
)

_HISTORY_FILE_RE = re.compile(r"(-?\d+)\.json")
_UTC8 = timezone(timedelta(hours=8))
_ARCHIVE_LIMIT_BYTES = 250 * 1024 * 1024
_VERSION_SUFFIX_RE = re.compile(r"/v\d+[a-z0-9]*$", re.IGNORECASE)
_DIGITS_RE = re.compile(r"[0-9]+")

HELP_TEXT = (
    "OpenAI GPT-3.5：使用 .ai [内容] 开始对话\n"
    "指令列表：\n"
    ".ai.reset - 重置当前对话上下文\n"
    ".ai.status - 查看当前实际生效的模型/阈值/历史长度估算\n"
    ".ai.compress - 压缩旧上下文并保留最近对话\n"
    ".ai.change [模式] - 切换提示词模式\n"
    ".ai.arc - 手动归档当前上下文\n"
    ".ai.arc list [页码] - 查看归档列表（每页5条）\n"
    ".ai.arc restore [编号/文件名] - 从归档中恢复上下文\n"
    ".ai.sw - 仅 OP 可用, 关闭模型作维护用\n"
    ".ai.set reply/token/red/compress [数值] - 修改 MAX_REPLY/MAX_TOKEN/RED_LINE/compress_recent_rounds\n"
    "权限说明：归档与恢复功能在群聊中需 OP权限，私聊可直接使用。"
)

CLOSED_PREFIX = "已关闭。"
WAIT_OTHER_CONVERSATION = "请等待其他对话中输入的回复。"
WAIT_OTHER_SESSION = "请等待该对话中上一个输入的回复。"
NOT_ON_OP_LIST = "Not on op list."
NO_AVAILABLE_KEY = "No avaliable key!"
RESET_DONE = "reset done."
COMPRESS_DONE = "compress done."
COMPRESS_FAILED = "compress failed."
EMPTY_REPLY = "API空返回！"
ARCHIVE_NOT_ALLOWED = "Not on op list."
IPC_QUOTE_PREFIX = " 引用聊天记录："
IPC_BODY_PREFIX = " 正文："
REJECT_PHRASE = "你说的话我不喜欢"


def _utc8_now() -> datetime:
    """Current time in UTC+8 (the C++ plugin adds 8 hours to UTC)."""

    return datetime.now(UTC).astimezone(_UTC8)


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == value else default
    if isinstance(value, str):
        match = re.match(r"\s*([+-]?\d+)", value)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return default
    return default


def _to_uint(value: Any) -> int:
    number = _to_int(value, 0)
    return number if number > 0 else 0


def _extract_error(resp: dict[str, Any]) -> str | None:
    """Return the C++ ``error.message`` string when ``resp`` carries an error."""

    if "error" not in resp or resp.get("error") is None:
        return None
    error = resp["error"]
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str):
            return message
        if message is not None:
            return str(message)
        return json.dumps(error, ensure_ascii=False)
    if isinstance(error, str):
        return error
    return json.dumps(error, ensure_ascii=False)


def _list_archive_files(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    try:
        names = [
            entry.name
            for entry in directory.iterdir()
            if entry.is_file() and entry.suffix == ".json"
        ]
    except OSError:
        return []
    names.sort(reverse=True)
    return names


@dataclass
class _Session:
    history: list[dict[str, Any]] = field(default_factory=list)
    pre_prompt: str = ""
    last_prompt_tokens: int = 0
    last_completion_tokens: int = 0
    last_total_tokens: int = 0


class OpenAIPlugin(Plugin):
    name = "openai"
    version = "2.0.0"
    description = "OpenAI 兼容模型对话：上下文、模式、黑名单、压缩与归档（.ai）"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._history_dir: Path = ctx.data_dir / "gpt3_5"
        self._backups_dir: Path = self._history_dir / "backups"
        self._settings: OpenAISettings = parse_settings(default_config())
        self._raw_config: dict[str, Any] = default_config()
        self._sessions: dict[int, _Session] = {}
        self._is_open = True
        self._is_debug = False
        self._close_message = ""
        self._busy_keys: set[int] = set()
        self._active_ids: set[int] = set()
        self._key_cursor = 0
        self._arc_check_counter = 0
        self._arc_is_full = False
        self._clock: Callable[[], datetime] = _utc8_now
        # Serialises snapshot-and-write so two saves cannot finish out of order.
        self._io_lock = asyncio.Lock()

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        self._history_dir.mkdir(parents=True, exist_ok=True)
        self._load_config(strict=False)
        self._load_histories()

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        """Re-read the JSON config in place (keeps loaded histories/flags)."""

        self._load_config(strict=True)
        return True

    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return HELP_TEXT

    # -------------------------------------------------------------- config
    def _load_config(self, *, strict: bool) -> None:
        try:
            raw = self.ctx.load_config(default_config(), CONFIG_FILENAME)
        except (ValueError, OSError) as exc:
            self.ctx.logger.error(f"cannot read {CONFIG_FILENAME}: {exc}")
            if strict:
                raise
            raw = default_config()
        if not isinstance(raw, dict):
            self.ctx.logger.error(f"{CONFIG_FILENAME} is not a JSON object; using defaults")
            if strict:
                raise ValueError(f"{CONFIG_FILENAME} must contain a JSON object")
            raw = default_config()
        self._raw_config = raw
        self._settings = parse_settings(raw)
        self._key_cursor = 0

    async def _save_config(self) -> None:
        saved = build_saved_config(self._raw_config, self._settings)
        async with self._io_lock:
            await asyncio.to_thread(self.ctx.save_config, saved, CONFIG_FILENAME)
        self._raw_config = saved

    def _load_histories(self) -> None:
        if not self._history_dir.is_dir():
            return
        for path in sorted(self._history_dir.iterdir()):
            if not path.is_file():
                continue
            match = _HISTORY_FILE_RE.fullmatch(path.name)
            if match is None:
                continue
            sid = int(match.group(1))
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                self.ctx.logger.warning(f"ignoring invalid history file {path.name}: {exc}")
                continue
            if not isinstance(data, dict):
                self.ctx.logger.warning(f"ignoring malformed history file {path.name}")
                continue
            raw_history = data.get("history")
            history = (
                [copy.deepcopy(item) for item in raw_history if isinstance(item, dict)]
                if isinstance(raw_history, list)
                else []
            )
            pre_prompt = data.get("pre_prompt")
            if not isinstance(pre_prompt, str):
                pre_prompt = self._settings.default_prompt
            self._sessions[sid] = _Session(history=history, pre_prompt=pre_prompt)

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _session_id(meta: MsgMeta) -> int:
        if meta.message_type == "group":
            return int(meta.group_id) << 1
        return (int(meta.user_id) << 1) | 1

    def _usable_keys(self) -> list[str]:
        return self._settings.usable_keys

    def _redact(self, text: str) -> str:
        result = str(text)
        for key in sorted(self._settings.usable_keys, key=len, reverse=True):
            if key:
                result = result.replace(key, "***")
        return result

    def _ensure_session(self, sid: int) -> _Session:
        session = self._sessions.get(sid)
        if session is None:
            session = _Session(history=[], pre_prompt=self._settings.default_prompt)
            self._sessions[sid] = session
        return session

    def _mode_prompt(self, name: str) -> list[dict[str, Any]]:
        return self._settings.mode_prompts.get(name, [])

    async def _save_history(self, sid: int) -> None:
        session = self._sessions.get(sid)
        if session is None:
            return
        payload = {
            "pre_prompt": session.pre_prompt,
            "history": copy.deepcopy(session.history),
        }
        self._history_dir.mkdir(parents=True, exist_ok=True)
        async with self._io_lock:
            await asyncio.to_thread(
                write_json, self._history_dir / f"{sid}.json", payload, pretty=True
            )

    def _get_available_key(self) -> int:
        count = len(self._usable_keys())
        if count == 0:
            return 0
        for offset in range(count):
            candidate = (self._key_cursor + offset) % count
            if candidate not in self._busy_keys:
                self._key_cursor = candidate
                return candidate
        return self._key_cursor % count

    async def _try_acquire_session(
        self, sid: int, keyid: int, meta: MsgMeta, *, ensure_default_prompt: bool = True
    ) -> bool:
        if keyid in self._busy_keys:
            await self.ctx.bot.send(WAIT_OTHER_CONVERSATION, meta)
            return False
        if sid in self._active_ids:
            await self.ctx.bot.send(WAIT_OTHER_SESSION, meta)
            return False
        if not self._is_open:
            await self.ctx.bot.send(CLOSED_PREFIX + self._close_message, meta)
            return False
        if ensure_default_prompt and sid not in self._sessions:
            self._sessions[sid] = _Session(history=[], pre_prompt=self._settings.default_prompt)
        self._busy_keys.add(keyid)
        self._active_ids.add(sid)
        return True

    def _release_session(self, sid: int, keyid: int) -> None:
        self._busy_keys.discard(keyid)
        self._active_ids.discard(sid)

    # -------------------------------------------------------------- trigger
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        reply_id, stripped = parse_leading_reply(message.text)

        if stripped == REJECT_PHRASE:
            if reply_id != -1:
                await self._delete_if_bot_message(reply_id)
            return

        if not stripped.startswith(".ai"):
            return

        await self._process_ai(stripped, reply_id, meta)

    async def _delete_if_bot_message(self, reply_id: int) -> None:
        try:
            info = await self.ctx.bot.call("get_msg", {"message_id": reply_id})
        except Exception as exc:
            self.ctx.logger.warning(f"get_msg failed: {exc}")
            return
        if not isinstance(info, dict):
            return
        data = info.get("data")
        sender = data.get("sender") if isinstance(data, dict) else None
        uid = _to_uint(sender.get("user_id")) if isinstance(sender, dict) else 0
        if uid == int(self.ctx.bot.qq):
            try:
                await self.ctx.bot.call("delete_msg", {"message_id": reply_id})
            except Exception as exc:
                self.ctx.logger.warning(f"delete_msg failed: {exc}")

    # ------------------------------------------------------------- commands
    async def _process_ai(self, message: str, reply_id: int, meta: MsgMeta) -> None:
        settings = self._settings
        message = apply_black_list(trim(message[3:]), settings.black_list)
        command, args = split_command(message)
        sid = self._session_id(meta)
        session = self._ensure_session(sid)
        bot = self.ctx.bot

        if command == ".test":
            await bot.send(message, meta)
            return

        if command == ".arc":
            await self._command_arc(sid, meta, args)
            return

        if command == ".reset":
            session.history.clear()
            await self._save_history(sid)
            await bot.send(RESET_DONE, meta)
            return

        if command == ".compress":
            await self._command_compress(sid, meta)
            return

        if command == ".change":
            reply = ""
            need_save = False
            if bot.is_op(meta.user_id) or (sid & 1):
                mode = args
                reply = "avaliable modes:"
                for name in settings.modes:
                    reply += " " + name
                    if name == mode:
                        session.history.clear()
                        session.pre_prompt = mode
                        reply = "change done."
                        need_save = True
                        break
            else:
                reply = NOT_ON_OP_LIST
            await bot.send(reply, meta)
            if need_save:
                await self._save_history(sid)
            return

        if command == ".sw":
            if not bot.is_op(meta.user_id):
                await bot.send(NOT_ON_OP_LIST, meta)
                return
            self._is_open = not self._is_open
            self._close_message = args
            await bot.send(f"is_open: {1 if self._is_open else 0}", meta)
            return

        if command == ".debug":
            if not bot.is_op(meta.user_id):
                await bot.send(NOT_ON_OP_LIST, meta)
                return
            self._is_debug = not self._is_debug
            await bot.send(f"is_debug: {1 if self._is_debug else 0}", meta)
            return

        if command == ".set":
            await self._command_set(sid, meta, args)
            return

        if command == ".status":
            await bot.send(self._status_text(session), meta)
            return

        await self._chat(message, reply_id, sid, meta)

    async def _command_compress(self, sid: int, meta: MsgMeta) -> None:
        bot = self.ctx.bot
        if not self._usable_keys():
            await bot.send(NO_AVAILABLE_KEY, meta)
            return
        keyid = self._get_available_key()
        if not await self._try_acquire_session(sid, keyid, meta):
            return
        try:
            ok, error = await self._compress_history(sid, keyid, meta)
            if ok:
                await self._save_history(sid)
                await bot.send(COMPRESS_DONE, meta)
            else:
                await bot.send(error if error else COMPRESS_FAILED, meta)
        finally:
            self._release_session(sid, keyid)

    async def _command_set(self, sid: int, meta: MsgMeta, args: str) -> None:
        bot = self.ctx.bot
        if not bot.is_op(meta.user_id):
            await bot.send(NOT_ON_OP_LIST, meta)
            return
        settings = self._settings
        type_token, rest = split_command(args)
        num_token, _ = split_command(rest)
        number = parse_stream_int(num_token)
        reply = "Unknown type"
        do_save = False
        if type_token and number is not None:
            if type_token == "reply":
                settings.max_reply = number
                reply = f"set MAX_REPLY to {number}"
                do_save = True
            elif type_token == "token":
                settings.max_token = number
                reply = f"set MAX_TOKEN to {number}"
                do_save = True
            elif type_token == "red":
                settings.red_line = number
                reply = f"set RED_LINE to {number}"
                do_save = True
            elif type_token == "compress":
                if number < 1:
                    reply = "compress rounds must be >= 1"
                else:
                    settings.compress_recent_rounds = number
                    reply = f"set compress_recent_rounds to {number}"
                    do_save = True
        await bot.send(reply, meta)
        if do_save:
            await self._save_config()

    def _status_text(self, session: _Session) -> str:
        settings = self._settings
        compress_threshold = settings.max_token - settings.red_line
        trim_threshold = settings.max_token - settings.max_reply
        lines = [
            "current ai status:",
            f"model: {settings.model}",
            f"mode: {session.pre_prompt}",
            f"MAX_TOKEN: {settings.max_token}",
            f"MAX_REPLY: {settings.max_reply}",
            f"RED_LINE: {settings.red_line}",
            f"compress keep rounds: {settings.compress_recent_rounds}",
            f"compress keep messages: {settings.compress_recent_rounds * 2}",
            f"compress threshold (MAX_TOKEN-RED_LINE): {compress_threshold}",
            f"trim threshold (MAX_TOKEN-MAX_REPLY): {trim_threshold}",
            f"last api prompt_tokens: {session.last_prompt_tokens}",
            f"last api completion_tokens: {session.last_completion_tokens}",
            f"last api total_tokens: {session.last_total_tokens}",
            f"history message count: {len(session.history)}",
            "note: context will be conpressed when prompt_tokens > compress threshold, "
            "context will be conpressed when prompt_tokens > trim threshold",
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------ chat flow
    def _over_threshold(self, session: _Session, threshold: int) -> bool:
        if session.last_prompt_tokens > 0:
            return session.last_prompt_tokens > threshold
        return get_history_length(session.history) > threshold

    async def _apply_pre_request_limits(self, sid: int, keyid: int, meta: MsgMeta) -> None:
        settings = self._settings
        compress_threshold = settings.max_token - settings.red_line
        trim_threshold = settings.max_token - settings.max_reply
        session = self._ensure_session(sid)
        if len(session.history) > 2 and self._over_threshold(session, compress_threshold):
            await self._compress_history(sid, keyid, meta)
        session = self._ensure_session(sid)
        if len(session.history) > 2 and self._over_threshold(session, trim_threshold):
            del session.history[:2]

    def _fallback_trim_history(self, sid: int, rounds: int = 1) -> None:
        history = self._ensure_session(sid).history
        for _ in range(rounds):
            if history:
                del history[0]
            if history:
                del history[0]
            if not history:
                break

    async def _chat(self, message: str, reply_id: int, sid: int, meta: MsgMeta) -> None:
        bot = self.ctx.bot
        settings = self._settings
        if not self._usable_keys():
            await bot.send(NO_AVAILABLE_KEY, meta)
            return
        keyid = self._get_available_key()
        if not await self._try_acquire_session(sid, keyid, meta, ensure_default_prompt=False):
            return
        try:
            session = self._ensure_session(sid)
            nickname = ""
            try:
                nickname = await bot.get_stranger_name(meta.user_id)
            except Exception as exc:
                self.ctx.logger.warning(f"get_stranger_name failed: {exc}")
            now = self._clock()
            time_buf = now.strftime("%Y/%m/%d %H:%M:%S")
            prompt_content = f"[User: {meta.user_id} ({nickname})] [Time: {time_buf}]"
            if reply_id != -1:
                quoted = await self._get_quoted_content(reply_id)
                prompt_content += f" [CQ:reply,id={reply_id}]{IPC_QUOTE_PREFIX}{quoted}"
            prompt_content += IPC_BODY_PREFIX + message
            user_input = {"role": "user", "content": prompt_content}

            await self._apply_pre_request_limits(sid, keyid, meta)
            session = self._ensure_session(sid)
            messages: list[dict[str, Any]] = [
                copy.deepcopy(item) for item in self._mode_prompt(session.pre_prompt)
            ]
            messages.extend(copy.deepcopy(session.history))
            messages.append(user_input)
            payload = {
                "model": settings.model,
                "messages": messages,
                "temperature": 0.7,
                "max_tokens": settings.max_reply,
            }
            resp = await self._request_completion(payload, keyid)
            self.ctx.logger.info(f"user {meta.user_id}")
            await self._handle_chat_response(resp, sid, keyid, meta, user_input)
        finally:
            self._release_session(sid, keyid)

    def _completion_url(self) -> str:
        base = self._settings.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if _VERSION_SUFFIX_RE.search(base):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    async def _request_completion(self, payload: dict[str, Any], keyid: int) -> dict[str, Any]:
        """POST a chat completion; transport errors become ``{"error": ...}``."""

        settings = self._settings
        keys = settings.usable_keys
        key = keys[keyid] if 0 <= keyid < len(keys) else ""
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        }
        try:
            body = await self.ctx.http.post(
                self._completion_url(),
                json=payload,
                headers=headers,
                use_proxy=True,
                timeout=settings.timeout,
            )
        except HttpRequestError as exc:
            return {"error": {"message": self._redact(str(exc))}}
        except Exception as exc:  # transport/decoding failure of any kind
            self.ctx.logger.warning(f"request failed ({type(exc).__name__})")
            return {"error": {"message": "http connection failed."}}
        try:
            data = json.loads(body)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    async def _handle_chat_response(
        self,
        resp: dict[str, Any],
        sid: int,
        keyid: int,
        meta: MsgMeta,
        user_input: dict[str, Any],
    ) -> None:
        bot = self.ctx.bot
        settings = self._settings
        session = self._ensure_session(sid)
        error = _extract_error(resp)
        if error is not None:
            error = self._redact(error)
            if is_context_length_error(error):
                await bot.send(
                    "Openai ERROR: history message is too long. Please try again or try .ai.reset",
                    meta,
                )
                if session.history:
                    del session.history[0]
                if session.history:
                    del session.history[0]
                await self._save_history(sid)
            else:
                await bot.send("Openai ERROR: " + error, meta)
            return

        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices:
            await bot.send("Openai ERROR: API 响应格式异常(缺少 choices)", meta)
            return
        first = choices[0] if isinstance(choices[0], dict) else {}
        message_obj = first.get("message")
        if not isinstance(message_obj, dict):
            message_obj = {}
        aimsg = normalize_message_content(message_obj.get("content"))
        raw_finish = first.get("finish_reason")
        finish_reason = raw_finish if isinstance(raw_finish, str) else ""

        if trim(aimsg) == "":
            if finish_reason == "content_filter":
                await bot.send("QAQ 响应被 OpenAI 安全策略过滤了", meta)
            else:
                await bot.send(EMPTY_REPLY, meta)
            return

        aimsg = apply_black_list(aimsg, settings.black_list)
        if finish_reason == "length":
            aimsg += "\n(QAQ 响应因长度限制未完成)"
        elif finish_reason == "content_filter":
            aimsg += "\n(QAQ 响应被 OpenAI 安全策略部分过滤)"

        usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
        prompt_tokens = _to_int(usage.get("prompt_tokens"), 0)
        completion_tokens = _to_int(usage.get("completion_tokens"), 0)
        total_tokens = _to_int(usage.get("total_tokens"), 0)

        reply_msg = f"[CQ:reply,id={meta.message_id}] {aimsg}"
        session.last_prompt_tokens = prompt_tokens
        session.last_completion_tokens = completion_tokens
        session.last_total_tokens = total_tokens

        if settings.max_token < prompt_tokens:
            session.history.clear()
        elif prompt_tokens > settings.max_token - settings.red_line:
            compressed, _ = await self._compress_history(sid, keyid, meta)
            if not compressed:
                for i in range(5, 0, -1):
                    if settings.max_token - (settings.red_line // i) < prompt_tokens:
                        self._fallback_trim_history(sid, i)
                        break

        session = self._ensure_session(sid)
        session.history.append(user_input)
        session.history.append({"role": "assistant", "content": aimsg})
        await bot.send(reply_msg, meta)
        await self._save_history(sid)

    # --------------------------------------------------------- compression
    async def _compress_history(self, sid: int, keyid: int, meta: MsgMeta) -> tuple[bool, str]:
        settings = self._settings
        session = self._sessions.get(sid)
        if session is None or len(session.history) <= 2:
            return False, "history too short to compress."
        old_history = copy.deepcopy(session.history)
        current_mode = session.pre_prompt
        total = len(old_history)
        recent_keep = settings.compress_recent_rounds * 2
        if total <= recent_keep:
            return False, "history too short to compress."
        split_idx = total - recent_keep
        older_history = old_history[:split_idx]
        recent_history = old_history[split_idx:]
        if not older_history:
            return False, "history too short to compress."

        await self._perform_archive(sid, meta, is_auto=True, silent=True)

        messages: list[dict[str, Any]] = [
            copy.deepcopy(item)
            for item in self._mode_prompt(current_mode or settings.default_prompt)
        ]
        messages.extend(copy.deepcopy(older_history))
        summary_prompt = settings.compress_summary_prompt
        if not summary_prompt.strip():
            summary_prompt = DEFAULT_SUMMARY_PROMPT
        messages.append({"role": "user", "content": summary_prompt})
        request = {
            "model": settings.model,
            "temperature": 0.3,
            "max_tokens": settings.max_reply,
            "messages": messages,
        }
        resp = await self._request_completion(request, keyid)

        error = _extract_error(resp)
        if error is not None:
            return False, self._redact(error)
        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices:
            return False, "summary response format invalid"
        first = choices[0] if isinstance(choices[0], dict) else {}
        message_obj = first.get("message")
        if not isinstance(message_obj, dict):
            message_obj = {}
        summary = trim(normalize_message_content(message_obj.get("content")))
        if not summary:
            return False, "summary is empty"

        new_history: list[dict[str, Any]] = [{"role": "system", "content": summary}]
        new_history.extend(recent_history)
        session = self._sessions.get(sid)
        if session is not None:
            session.history = new_history
            session.last_prompt_tokens = 0
            if not session.pre_prompt:
                session.pre_prompt = current_mode or settings.default_prompt
        return True, ""

    # -------------------------------------------------- quoted / forwards
    async def _get_quoted_content(self, reply_id: int, depth: int = 0) -> str:
        if depth > 5:
            return "...(too deep)"
        try:
            msg_info = await self.ctx.bot.call("get_msg", {"message_id": reply_id})
        except Exception:
            return "[Failed to fetch message]"
        if not isinstance(msg_info, dict):
            return "[Failed to fetch message]"
        if _to_int(msg_info.get("retcode"), 0) != 0 or "data" not in msg_info:
            return "[Failed to fetch message]"
        data = msg_info.get("data")
        if not isinstance(data, dict):
            return "[Failed to fetch message]"
        if "message" not in data:
            return "[Empty message content]"
        raw_message = data.get("message")
        content = message_array_to_string(raw_message) if raw_message is not None else ""

        fwd_pos = content.find("[CQ:forward,id=")
        if fwd_pos != -1:
            id_start = fwd_pos + 15
            id_end = len(content)
            for char in (",", "]"):
                position = content.find(char, id_start)
                if position != -1:
                    id_end = min(id_end, position)
            forward_id = content[id_start:id_end] if id_end != len(content) else content[id_start:]
            if forward_id:
                return await self._expand_forward_content(forward_id, depth)

        fwd_cont_pos = content.find("[CQ:forward,content=")
        if fwd_cont_pos != -1:
            cont_start = fwd_cont_pos + 20
            cont_end = content.rfind("]")
            if cont_end > cont_start:
                raw_json = content[cont_start:cont_end]
                raw_json = (
                    raw_json.replace("&#91;", "[")
                    .replace("&#93;", "]")
                    .replace("&#44;", ",")
                    .replace("&amp;", "&")
                )
                try:
                    fwd_data = json.loads(raw_json)
                except ValueError:
                    fwd_data = None
                if isinstance(fwd_data, list):
                    result = "合并转发记录:" if depth == 0 else ""
                    for item in fwd_data:
                        if not isinstance(item, dict):
                            continue
                        msg_value = (
                            item.get("message") if "message" in item else item.get("content")
                        )
                        msg_text = (
                            message_array_to_string(msg_value) if msg_value is not None else ""
                        )
                        msg_text = msg_text.replace("\n", " ").replace("\r", " ")
                        cleaned = simplify_cq(msg_text)
                        sender = item.get("sender")
                        sender = sender if isinstance(sender, dict) else {}
                        nick_value = sender.get("nickname")
                        nick = nick_value if isinstance(nick_value, str) else ""
                        uid = _to_uint(sender.get("user_id"))
                        if uid != 0:
                            result += f"[{nick}({uid})]：{cleaned}"
                        else:
                            result += f"[{nick}]：{cleaned}"
                    return trim(result)

        nickname = "Unknown"
        sender = data.get("sender")
        sender = sender if isinstance(sender, dict) else {}
        if isinstance(sender.get("nickname"), str):
            nickname = sender["nickname"]
        uid = _to_uint(sender.get("user_id"))
        if uid != 0:
            return f"[{nickname}({uid})]：{content}"
        return f"[{nickname}]：{content}"

    async def _expand_forward_content(self, forward_id: str, depth: int) -> str:
        if depth > 10:
            return "...(too deep)"
        try:
            fwd_info = await self.ctx.bot.call("get_forward_msg", {"id": forward_id})
        except Exception:
            return "[Failed to fetch forward message]"
        if not isinstance(fwd_info, dict):
            return "[Failed to fetch forward message]"
        if _to_int(fwd_info.get("retcode"), 0) != 0 or "data" not in fwd_info:
            return "[Failed to fetch forward message]"
        data = fwd_info.get("data")
        if isinstance(data, dict) and "messages" in data:
            messages = data.get("messages")
        else:
            messages = data
        result = "合并转发记录:" if depth == 0 else ""
        if isinstance(messages, list):
            for item in messages:
                if not isinstance(item, dict):
                    continue
                if "message" not in item and "content" not in item:
                    continue
                msg_value = item.get("message") if "message" in item else item.get("content")
                content = message_array_to_string(msg_value) if msg_value is not None else ""

                fwd_pos = content.find("[CQ:forward,id=")
                if fwd_pos != -1:
                    id_start = fwd_pos + 15
                    id_end = content.find("]", id_start)
                    if id_end == -1:
                        id_end = len(content)
                    nested_id = content[id_start:id_end]
                    for separator in (",", "]"):
                        position = nested_id.find(separator)
                        if position != -1:
                            nested_id = nested_id[:position]
                    result += "\n" + await self._expand_forward_content(nested_id, depth + 1)
                    continue

                content = content.replace("\n", " ").replace("\r", " ")
                content = simplify_cq_extended(content)
                sender = item.get("sender")
                if not isinstance(sender, dict):
                    continue
                nick_value = sender.get("nickname")
                nick = nick_value if isinstance(nick_value, str) else "Unknown"
                uid = _to_uint(sender.get("user_id"))
                if uid != 0:
                    result += f"[{nick}({uid})]：{content}"
                else:
                    result += f"[{nick}]：{content}"
        return trim(result)

    # -------------------------------------------------------- archive ops
    def _is_allowed_arc(self, sid: int, meta: MsgMeta) -> bool:
        if sid & 1:
            return True
        return bool(self.ctx.bot.is_op(meta.user_id))

    def _archives_total_size(self) -> int:
        root = self._backups_dir
        if not root.is_dir():
            return 0
        total = 0
        try:
            entries = list(root.rglob("*"))
        except OSError:
            return 0
        for entry in entries:
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                continue
        return total

    async def _command_arc(self, sid: int, meta: MsgMeta, args: str) -> None:
        bot = self.ctx.bot
        if not self._is_allowed_arc(sid, meta):
            await bot.send(ARCHIVE_NOT_ALLOWED, meta)
            return
        sub_cmd, rest = split_command(args)
        if sub_cmd == "list":
            page_token, _ = split_command(rest)
            page = parse_stream_int(page_token, 1)
            await self._list_archives(sid, meta, page if page is not None else 1)
        elif sub_cmd == "restore":
            target, _ = split_command(rest)
            if not target:
                await bot.send("用法: .ai arc restore [编号/文件名]", meta)
            else:
                await self._restore_archive(sid, meta, target)
        else:
            await self._perform_archive(sid, meta, is_auto=False, silent=False)

    async def _perform_archive(
        self, sid: int, meta: MsgMeta, *, is_auto: bool = False, silent: bool = False
    ) -> None:
        bot = self.ctx.bot
        if self._arc_is_full:
            if not is_auto:
                await bot.send("当前归档文件过大，已暂停生成。请联系管理员", meta)
            return
        session = self._sessions.get(sid)
        payload = {
            "pre_prompt": session.pre_prompt if session else self._settings.default_prompt,
            "history": copy.deepcopy(session.history) if session else [],
        }
        backup_dir = self._backups_dir / str(sid)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = self._clock().strftime("%Y-%m-%d_%H-%M-%S")
        base = stamp + ("_beforeCompress" if is_auto else "")
        filename = base + ".json"
        suffix = 1
        while (backup_dir / filename).exists():
            filename = f"{base}_{suffix}.json"
            suffix += 1
        full_path = backup_dir / filename
        async with self._io_lock:
            await asyncio.to_thread(write_json, full_path, payload, pretty=True)

        self._arc_check_counter += 1
        if self._arc_check_counter >= 10:
            self._arc_check_counter = 0
            total = await asyncio.to_thread(self._archives_total_size)
            self._arc_is_full = total >= _ARCHIVE_LIMIT_BYTES

        if not is_auto and not silent:
            await bot.send("归档已生成: " + filename, meta)

    async def _list_archives(self, sid: int, meta: MsgMeta, page: int) -> None:
        backup_dir = self._backups_dir / str(sid)
        files = await asyncio.to_thread(_list_archive_files, backup_dir)
        if not files:
            await self.ctx.bot.send("暂无归档记录。", meta)
            return
        total_pages = (len(files) + 4) // 5
        if page < 1:
            page = 1
        if page > total_pages:
            page = total_pages
        lines = [f"归档列表 (第 {page}/{total_pages} 页):"]
        start = (page - 1) * 5
        end = min(page * 5, len(files))
        for index in range(start, end):
            lines.append(f"{index + 1}. {files[index]}")
        lines.append("使用 .ai arc restore [编号/文件名] 恢复。")
        await self.ctx.bot.send(trim("\n".join(lines)), meta)

    async def _restore_archive(self, sid: int, meta: MsgMeta, arg: str) -> None:
        bot = self.ctx.bot
        backup_dir = self._backups_dir / str(sid)
        if not backup_dir.is_dir():
            await bot.send("暂无归档记录。", meta)
            return
        target = ""
        if _DIGITS_RE.fullmatch(arg):
            files = await asyncio.to_thread(_list_archive_files, backup_dir)
            index = int(arg) - 1
            if 0 <= index < len(files):
                target = files[index]
            if not target:
                # C++ returned silently here; reply with the existing not-found text.
                await bot.send(f"找不到指定的归档文件: {arg}", meta)
                return
        else:
            target = arg
            if ".json" not in target:
                target += ".json"
        if ".." in target or "/" in target or "\\" in target or ":" in target or "\x00" in target:
            await bot.send("非法的文件名格式。", meta)
            return
        full_path = backup_dir / target
        if not full_path.is_file():
            await bot.send(f"找不到指定的归档文件: {target}", meta)
            return
        try:
            data = await asyncio.to_thread(read_json, full_path, None)
        except (ValueError, OSError):
            await bot.send("归档文件格式错误。", meta)
            return
        if (
            isinstance(data, dict)
            and "history" in data
            and "pre_prompt" in data
            and isinstance(data["history"], list)
            and isinstance(data["pre_prompt"], str)
        ):
            session = self._ensure_session(sid)
            session.history = copy.deepcopy(
                [item for item in data["history"] if isinstance(item, dict)]
            )
            session.pre_prompt = data["pre_prompt"]
            await self._save_history(sid)
            await bot.send(f"归档 {target} 已成功恢复。", meta)
        else:
            await bot.send("归档文件格式错误。", meta)


__all__ = ["OpenAIPlugin"]
