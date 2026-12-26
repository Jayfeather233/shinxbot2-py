"""Default ``ocr`` function plugin: recognise text in an image."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import cq_decode

__all__ = ["PLUGIN", "Ocr", "extract_image_url", "ocr_to_string"]


def _to_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            try:
                return int(float(value.strip()))
            except (ValueError, OverflowError):
                return 0
    return 0


def _item_text(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    value = item.get("text", "")
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _item_y(item: Any, point: str) -> int:
    if not isinstance(item, dict):
        return 0
    coordinates = item.get(point)
    if not isinstance(coordinates, dict):
        return 0
    return _to_int(coordinates.get("y"))


def ocr_to_string(items: Any) -> str:
    """Port of ``ocr::ocr_tostring`` (including its trailing newline).

    Regions are emitted in order.  A region whose vertical span does not
    intersect the running centre of the current line starts a new line;
    otherwise it is appended with a single space and the centre is updated.
    """

    regions = items if isinstance(items, list) else []
    size = len(regions)
    parts: list[str] = []
    index = 0
    while index < size:
        top = _item_y(regions[index], "pt1")
        bottom = _item_y(regions[index], "pt3")
        center = (top + bottom) >> 1
        parts.append(_item_text(regions[index]))
        index += 1
        while index < size:
            new_top = _item_y(regions[index], "pt1")
            new_bottom = _item_y(regions[index], "pt3")
            if new_top > center or new_bottom < center:
                parts.append("\n")
                index -= 1
                break
            top = (top + new_top) >> 1
            bottom = (bottom + new_bottom) >> 1
            parts.append(" " + _item_text(regions[index]))
            index += 1
        index += 1
    parts.append("\n")
    return "".join(parts)


def _cq_params(inner: str) -> dict[str, str]:
    """Parse the inside of ``[CQ:image,...]`` (without brackets)."""

    params: dict[str, str] = {}
    parts = inner.split(",")
    for part in parts[1:]:
        if not part:
            continue
        key, separator, value = part.partition("=")
        if separator:
            params[key] = cq_decode(value)
        else:
            params.setdefault("0", cq_decode(part))
    return params


def _candidate(data: dict[str, Any]) -> str | None:
    url = data.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    file_value = data.get("file")
    if isinstance(file_value, str):
        file_value = file_value.strip()
        if file_value.startswith(("http://", "https://", "base64://")):
            return file_value
    return None


def extract_image_url(message: Message) -> str | None:
    """Extract the first image URL from OneBot segments or the CQ string."""

    for segment in message.segments or []:
        if not isinstance(segment, dict) or segment.get("type") != "image":
            continue
        data = segment.get("data")
        if isinstance(data, dict):
            candidate = _candidate(data)
            if candidate:
                return candidate

    text = message.text or ""
    position = text.find("[CQ:image")
    while position != -1:
        end = text.find("]", position)
        if end == -1:
            break
        inner = text[position + 1 : end]
        if inner.startswith("CQ:"):
            inner = inner[3:]
        candidate = _candidate(_cq_params(inner))
        if candidate:
            return candidate
        position = text.find("[CQ:image", end + 1)
    return None


class Ocr(Plugin):
    name = "ocr"
    version = "1.0.0"
    description = "图片ocr"
    kind = "function"
    # NapCat's ocr_image action can block indefinitely for some images or
    # unavailable backends. The global OneBot timeout is intentionally long
    # for uploads, so bound this interactive request separately or it stalls
    # the runtime's single event worker for every group.
    request_timeout: float = 30.0

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        # Users who asked for OCR and were prompted with "图来！".
        self._waiting: set[int] = set()

    def ocr_tostring(self, data: Any) -> str:
        return ocr_to_string(data)

    def check(self, message: str, subject: Any = None) -> bool:
        if isinstance(subject, MsgMeta):
            user_id = int(subject.user_id)
        else:
            try:
                user_id = int(subject) if subject is not None else 0
            except (TypeError, ValueError):
                user_id = 0
        return message.startswith(".ocr") or message.startswith(".OCR") or user_id in self._waiting

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text or ""
        uid = int(meta.user_id)
        if not self.check(text, uid):
            return

        has_image = "[CQ:image" in text or any(
            isinstance(segment, dict) and segment.get("type") == "image"
            for segment in (message.segments or [])
        )
        if not has_image:
            if uid in self._waiting:
                self._waiting.discard(uid)
                return
            self._waiting.add(uid)
            await self.ctx.bot.send("图来！", meta)
            return

        self._waiting.discard(uid)
        url = extract_image_url(message)
        if not url:
            # The C++ code would read past the end of the string here; ask for
            # the picture again instead.
            self._waiting.add(uid)
            await self.ctx.bot.send("图来！", meta)
            return

        try:
            async with asyncio.timeout(self.request_timeout):
                response = await self.ctx.bot.call("ocr_image", {"image": url})
        except TimeoutError:
            self.ctx.logger.warning(f"ocr: ocr_image timed out after {self.request_timeout:g}s")
            await self.ctx.bot.send("OCR识别失败，请稍后重试", meta)
            return
        except Exception as exc:
            self.ctx.logger.warning(f"ocr: ocr_image failed: {exc}")
            await self.ctx.bot.send("OCR识别失败，请稍后重试", meta)
            return

        data: Any = None
        if isinstance(response, dict):
            data = response.get("data")
        elif isinstance(response, str):
            try:
                parsed = json.loads(response)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                data = parsed.get("data")
        if data is None:
            return
        if isinstance(data, dict):
            for key in ("texts", "items", "result", "ocr_result"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                self.ctx.logger.warning("ocr: unexpected ocr_image data object")
                return
        if not isinstance(data, list):
            return

        result = ocr_to_string(data)
        await self.ctx.bot.send(result, meta)
        self.ctx.logger.info(f"OCR at group {meta.group_id} by {meta.user_id}")

    async def teardown(self) -> None:
        self._waiting.clear()

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "图片ocr。 .ocr 图片"


PLUGIN = Ocr
