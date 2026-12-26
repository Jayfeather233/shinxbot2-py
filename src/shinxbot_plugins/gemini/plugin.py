"""Async port of the C++ ``gemini`` plugin.

Original triggers (unchanged)::

    .gem <text>        text chat with per-session in-memory history
    .gemvi <text> [CQ:image,...]   single-shot vision request
    .gem.reset         clear text history (``.gemvi.reset`` clears vision state)
    .gem.help          list usage

The legacy C++ plugin crashed on a missing config/key (uninitialised iterator),
sent the API key in the URL query string, and used retired ``gemini-pro`` model
names.  This port fixes those problems: keys are read from the
``x-goog-api-key`` header and rotated safely, model/base URL are configurable
(modern ``gemini-2.5-flash`` by default), and every request failure becomes a
``Gemini ERROR: ...`` reply.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import uuid
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.http import HttpRequestError

from .config import (
    CONFIG_FILENAME,
    GeminiSettings,
    default_config,
    parse_settings,
)
from .helpers import (
    SUPPORTED_GEMINI_MIME,
    ImageRef,
    apply_black_list,
    convert_to_png,
    decode_base64_image,
    encode_base64,
    estimate_contents_tokens,
    find_first_image,
    is_safety_finish_reason,
    redact_keys,
    sniff_image_mime,
    split_command,
    suffix_from_url,
    trim,
)

HELP_MSG = (
    "Gemini by Google.\nUseage:\n.gem For text only\n.gemvi For image with text\n"
    ".gem.reset for reset histroy."
)
HELP_TEXT = "gemini: MultiModal AI,\n\tuseage: .gem for text only,\n\t.gemvi for image with text"

CLEAR_DONE = "clear done."
PICTURE_PLEASE = "Picture please."
NO_KEY_MESSAGE = (
    "Gemini ERROR: No available API key. "
    "请在 config/plugins/gemini/gemini.json 的 keys 中配置有效的 Gemini API key。"
)
EMPTY_REPLY = "Gemini ERROR: API空返回！"
FETCH_FAILED = "Gemini ERROR: API 响应格式异常"
MAX_IMAGE_BYTES = 8 * 1024 * 1024

_VERSION_PATH_RE = re.compile(r"/v\d+[a-z0-9]*$", re.IGNORECASE)
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b")

_RETRYABLE_STATUSES = frozenset({401, 403, 408, 429, 500, 502, 503, 504})
_RETRYABLE_BODY_CODES = frozenset({401, 403, 429, 500, 502, 503, 504})
_RETRYABLE_BODY_STATUSES = frozenset(
    {
        "UNAUTHENTICATED",
        "PERMISSION_DENIED",
        "RESOURCE_EXHAUSTED",
        "UNAVAILABLE",
        "INTERNAL",
        "DEADLINE_EXCEEDED",
    }
)
_HTTP_HINTS = {
    400: "请求参数错误 (HTTP 400)",
    401: "API key 无效或无权限 (HTTP 401)",
    403: "API key 无权访问 (HTTP 403)",
    404: "模型或接口地址不存在 (HTTP 404)",
    429: "请求过于频繁或额度不足 (HTTP 429)",
    500: "Gemini 服务内部错误 (HTTP 500)",
    502: "Gemini 网关错误 (HTTP 502)",
    503: "Gemini 服务暂时不可用 (HTTP 503)",
    504: "Gemini 服务响应超时 (HTTP 504)",
}


class ImageFetchError(Exception):
    """Raised when the image referenced by a CQ code cannot be obtained."""


def _status_from_exception(exc: BaseException, text: str) -> int | None:
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return status
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    match = _HTTP_STATUS_RE.search(text)
    if match:
        return int(match.group(1))
    return None


def _looks_like_invalid_key(text: str) -> bool:
    lowered = text.lower()
    return (
        "api key not valid" in lowered
        or "api_key_invalid" in lowered
        or "api key expired" in lowered
        or "invalid api key" in lowered
    )


def _is_retryable_http(exc: BaseException, detail: str) -> bool:
    status = _status_from_exception(exc, detail)
    if status is None:
        # Connection reset / timeout / DNS failure: another key may still work.
        return True
    if status in _RETRYABLE_STATUSES:
        return True
    if status == 400 and _looks_like_invalid_key(detail):
        return True
    return False


def _format_http_error(exc: BaseException, detail: str) -> str:
    status = _status_from_exception(exc, detail)
    if _looks_like_invalid_key(detail):
        suffix = f" (HTTP {status})" if status is not None else ""
        return "Gemini ERROR: API key 无效" + suffix
    hint = _HTTP_HINTS.get(status) if status is not None else None
    if hint:
        return "Gemini ERROR: " + hint
    return "Gemini ERROR: " + detail


def _error_from_body(error: Any) -> tuple[str, bool]:
    retryable = False
    if isinstance(error, dict):
        message = error.get("message")
        if not isinstance(message, str) or not message:
            message = json.dumps(error, ensure_ascii=False)
        code = error.get("code")
        status = error.get("status")
        if isinstance(code, int) and code in _RETRYABLE_BODY_CODES:
            retryable = True
        if isinstance(status, str) and status in _RETRYABLE_BODY_STATUSES:
            retryable = True
    else:
        message = str(error) if error is not None else ""
    if _looks_like_invalid_key(message):
        retryable = True
    return message, retryable


class GeminiPlugin(Plugin):
    name = "gemini"
    version = "2.0.0"
    description = "Gemini 多模态对话：文本与图片输入（.gem / .gemvi）"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._settings: GeminiSettings = parse_settings(default_config())
        self._raw_config: dict[str, Any] = default_config()
        self._histories: dict[int, list[dict[str, Any]]] = {}
        # C++ declared history[1] for vision but never stored anything in it;
        # kept separately so ``.gemvi.reset`` keeps its original trigger.
        self._vision_histories: dict[int, list[dict[str, Any]]] = {}
        self._key_cursor = 0

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        self._load_config(strict=False)

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self._load_config(strict=True)
        self._key_cursor = 0
        return True

    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return HELP_TEXT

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

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _session_id(meta: MsgMeta) -> int:
        if meta.message_type == "group":
            return int(meta.group_id) << 1
        return (int(meta.user_id) << 1) | 1

    def _redact(self, text: Any) -> str:
        return redact_keys(text, self._settings.usable_keys)

    def _build_url(self, model: str) -> str:
        settings = self._settings
        base = settings.base_url.rstrip("/")
        name = model.strip()
        if name.startswith("models/"):
            name = name[len("models/") :]
        if base.endswith(":generateContent"):
            return base
        if base.endswith("/models"):
            return f"{base}/{name}:generateContent"
        if _VERSION_PATH_RE.search(base):
            return f"{base}/models/{name}:generateContent"
        version = settings.api_version.strip("/") or "v1beta"
        return f"{base}/{version}/models/{name}:generateContent"

    # -------------------------------------------------------------- trigger
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text
        if not text.startswith(".gem"):
            return
        body = trim(text[4:])
        is_vision = False
        if body.startswith("vi"):
            is_vision = True
            body = trim(body[2:])
        command, _args = split_command(body)
        sid = self._session_id(meta)

        if command == ".reset":
            if is_vision:
                self._vision_histories.pop(sid, None)
            else:
                self._histories.pop(sid, None)
            await self.ctx.bot.send(CLEAR_DONE, meta)
            return
        if command == ".help":
            await self.ctx.bot.send(HELP_MSG, meta)
            return

        if is_vision:
            result = await self._generate_image(body, sid, meta)
        else:
            result = await self._generate_text(body, sid, meta)
        await self.ctx.bot.send(result, meta)

    # ------------------------------------------------------------- text flow
    def _shrink_contents(
        self, contents: list[dict[str, Any]], *, is_vision: bool
    ) -> list[dict[str, Any]]:
        settings = self._settings
        if is_vision:
            limit = settings.max_vision_prompt_tokens - settings.max_vision_reply_tokens
        else:
            limit = settings.max_prompt_tokens - settings.max_reply_tokens
        limit = max(1, limit)
        items = list(contents)
        while len(items) > 1 and estimate_contents_tokens(items) > limit:
            items.pop(0)
            # Keep the first remaining turn a user turn so the request stays valid.
            while len(items) > 1 and isinstance(items[0], dict) and items[0].get("role") == "model":
                items.pop(0)
        return items

    async def _generate_text(self, text: str, sid: int, meta: MsgMeta) -> str:
        settings = self._settings
        filtered = apply_black_list(text, settings.black_list)
        user_content = {
            "role": "user",
            "parts": [{"text": f"[User: {meta.user_id}] {filtered}"}],
        }
        history = self._histories.get(sid, [])
        contents = [copy.deepcopy(item) for item in history] + [user_content]
        contents = self._shrink_contents(contents, is_vision=False)
        payload: dict[str, Any] = {"contents": contents}
        if settings.system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": settings.system_instruction}]}

        answer, error = await self._generate(payload, settings.model)
        if error is not None:
            return error
        filtered_answer = apply_black_list(answer or "", settings.black_list)
        new_history = [copy.deepcopy(item) for item in contents]
        new_history.append({"role": "model", "parts": [{"text": filtered_answer}]})
        self._histories[sid] = new_history
        return filtered_answer

    # ----------------------------------------------------------- vision flow
    async def _generate_image(self, message: str, sid: int, meta: MsgMeta) -> str:
        settings = self._settings
        ref = find_first_image(message)
        if ref is None:
            return PICTURE_PLEASE
        if not settings.usable_keys:
            return NO_KEY_MESSAGE

        try:
            data, hint = await self._load_image(ref)
        except ImageFetchError as exc:
            return "Gemini ERROR: 图片下载失败: " + self._redact(str(exc))
        if not data:
            return "Gemini ERROR: 图片下载失败: 空图片"
        if len(data) > MAX_IMAGE_BYTES:
            return "Gemini ERROR: 图片文件过大。"
        try:
            mime, encoded = await self._prepare_inline_image(data, hint)
        except Exception:
            return "Gemini ERROR: 不支持的图片格式。"

        text_only = message[: ref.start] + message[ref.end :]
        filtered_text = apply_black_list(text_only, settings.black_list)
        prompt_text = f"[User: {meta.user_id}] {filtered_text}"
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt_text},
                        {"inline_data": {"mime_type": mime, "data": encoded}},
                    ],
                }
            ]
        }
        if settings.system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": settings.system_instruction}]}
        answer, error = await self._generate(payload, settings.vision_model)
        if error is not None:
            return error
        return apply_black_list(answer or "", settings.black_list)

    async def _load_image(self, ref: ImageRef) -> tuple[bytes, str | None]:
        """Fetch image bytes for a CQ image code.

        Supported sources: ``url=`` (http/https), ``file=`` http(s) URL,
        ``file=base64://...`` and OneBot ``get_image`` metadata (url/base64).
        Local paths are never read directly (a crafted CQ code must not be able
        to exfiltrate files from the bot host).
        """

        if ref.url and ref.url.startswith(("http://", "https://")):
            data = await self._download_image(ref.url)
            return data, ref.url
        if ref.file:
            if ref.file.startswith("base64://"):
                try:
                    data = await asyncio.to_thread(decode_base64_image, ref.file[9:])
                except ValueError as exc:
                    raise ImageFetchError("base64 图片数据无效") from exc
                return data, None
            if ref.file.startswith(("http://", "https://")):
                data = await self._download_image(ref.file)
                return data, ref.file
            try:
                info = await self.ctx.bot.call("get_image", {"file": ref.file})
            except Exception as exc:
                raise ImageFetchError("无法通过 get_image 获取图片") from exc
            data_obj = info.get("data") if isinstance(info, dict) else None
            if isinstance(data_obj, dict):
                url = data_obj.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    return await self._download_image(url), url
                encoded = data_obj.get("base64")
                if isinstance(encoded, str) and encoded:
                    try:
                        if encoded.startswith("base64://"):
                            encoded = encoded[9:]
                        data = await asyncio.to_thread(decode_base64_image, encoded)
                    except ValueError as exc:
                        raise ImageFetchError("base64 图片数据无效") from exc
                    return data, None
            raise ImageFetchError("无法获取图片地址")
        raise ImageFetchError("无法获取图片地址")

    async def _download_image(self, url: str) -> bytes:
        if not url.startswith(("http://", "https://")):
            raise ImageFetchError("不支持的图片地址")
        directory = self.ctx.download_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"gemini_{uuid.uuid4().hex}{suffix_from_url(url)}"
        try:
            await self.ctx.http.download(url, path, use_proxy=True)
            return await asyncio.to_thread(path.read_bytes)
        except HttpRequestError as exc:
            raise ImageFetchError(self._redact(str(exc))) from exc
        except OSError as exc:
            raise ImageFetchError("图片文件读写失败") from exc
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    async def _prepare_inline_image(self, data: bytes, hint: str | None) -> tuple[str, str]:
        mime = sniff_image_mime(data, hint)
        if mime is None:
            raise ValueError("unsupported image format")
        if mime not in SUPPORTED_GEMINI_MIME:
            data = await asyncio.to_thread(convert_to_png, data)
            mime = "image/png"
        return mime, encode_base64(data)

    # ----------------------------------------------------------- API access
    async def _generate(self, payload: dict[str, Any], model: str) -> tuple[str | None, str | None]:
        """Call generateContent, rotating keys safely.

        Returns ``(answer_text, None)`` on success or ``(None, error_reply)``
        on failure.  Every usable key is tried at most once per call; keys are
        sent only through the ``x-goog-api-key`` header and are redacted from
        every error string.
        """

        settings = self._settings
        keys = settings.usable_keys
        if not keys:
            return None, NO_KEY_MESSAGE
        url = self._build_url(model)
        attempts = len(keys)
        start = self._key_cursor % attempts
        last_error = "Gemini ERROR: request failed."
        for offset in range(attempts):
            index = (start + offset) % attempts
            key = keys[index]
            headers = {"Content-Type": "application/json", "x-goog-api-key": key}
            try:
                body = await self.ctx.http.post(
                    url,
                    json=payload,
                    headers=headers,
                    use_proxy=True,
                    timeout=settings.timeout,
                )
            except HttpRequestError as exc:
                self._key_cursor = (index + 1) % attempts
                detail = self._redact(str(exc))
                self.ctx.logger.warning(f"request failed: {detail}")
                last_error = _format_http_error(exc, detail)
                if _is_retryable_http(exc, detail):
                    continue
                return None, last_error
            except Exception as exc:
                self._key_cursor = (index + 1) % attempts
                self.ctx.logger.warning(f"request failed ({type(exc).__name__})")
                last_error = "Gemini ERROR: http connection failed."
                continue

            self._key_cursor = (index + 1) % attempts
            try:
                resp = json.loads(body)
            except (TypeError, ValueError):
                return None, "Gemini ERROR: API 响应格式异常(不是有效的 JSON)"
            if not isinstance(resp, dict):
                return None, FETCH_FAILED
            if "error" in resp and resp.get("error") is not None:
                message, retryable = _error_from_body(resp["error"])
                text = self._redact(message)
                last_error = "Gemini ERROR: " + text
                self.ctx.logger.warning(f"API error: {last_error}")
                if retryable:
                    continue
                return None, last_error
            return self._extract_answer(resp)
        return None, last_error

    def _extract_answer(self, resp: dict[str, Any]) -> tuple[str | None, str | None]:
        candidates = resp.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            feedback = resp.get("promptFeedback")
            if isinstance(feedback, dict):
                block = feedback.get("blockReason") or feedback.get("block_reason")
                if block:
                    return None, f"Gemini ERROR: 请求被安全策略拦截 (blockReason: {block})"
            return None, "Gemini ERROR: API 响应格式异常(缺少 candidates)"
        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content = first.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        pieces: list[str] = []
        if isinstance(parts, list):
            for part in parts:
                if (
                    isinstance(part, dict)
                    and isinstance(part.get("text"), str)
                    and not part.get("thought")
                ):
                    pieces.append(part["text"])
        answer = "".join(pieces)
        raw_finish = first.get("finishReason")
        finish_reason = raw_finish if isinstance(raw_finish, str) else ""
        if trim(answer) == "":
            if is_safety_finish_reason(finish_reason):
                return (
                    None,
                    f"Gemini ERROR: 响应被安全策略拦截 (finishReason: {finish_reason})",
                )
            suffix = (
                f" (finishReason: {finish_reason})"
                if finish_reason and finish_reason != "STOP"
                else ""
            )
            return None, EMPTY_REPLY + suffix
        return answer, None


__all__ = ["GeminiPlugin", "HELP_MSG", "HELP_TEXT", "NO_KEY_MESSAGE"]
