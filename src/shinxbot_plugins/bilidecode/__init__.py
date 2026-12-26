"""Default ``bilidecode`` function plugin: show Bilibili video metadata.

The original plugin only inspects OneBot ``text`` message segments, so this
port deliberately does the same instead of scanning the flattened CQ string.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import cq_encode, to_human_string, trim
from shinxbot.storage import read_json

__all__ = [
    "PLUGIN",
    "DEFAULT_BASE",
    "DEFAULT_HEADERS",
    "BiliDecode",
    "format_video_info",
    "get_av",
    "get_bv",
]

DEFAULT_BASE = "https://api.bilibili.com"
VIDEO_PATH = "/x/web-interface/view"
DEFAULT_HEADERS: dict[str, str] = {
    "user-agent": "curl/8.5.0",
    "accept": "*/*",
    "Referer": "https://www.bilibili.com/",
    "Proxy-Connection": "Keep-Alive",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Connection": "keep-alive",
}
_INT_RE = re.compile(r"^[+-]?\d+")


def _config_file(ctx: Any) -> Path | None:
    try:
        return Path(ctx.config_path("config.json"))
    except Exception:
        base = getattr(ctx, "config_dir", None)
        return Path(base) / "config.json" if base is not None else None


def _merge_headers(defaults: dict[str, str], extra: Any) -> dict[str, str]:
    merged = dict(defaults)
    if not isinstance(extra, dict):
        return merged
    for key, value in extra.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            continue
        for existing in [name for name in merged if name.lower() == key.lower()]:
            merged.pop(existing, None)
        merged[key] = str(value)
    return merged


def _load_settings(ctx: Any) -> dict[str, Any]:
    settings: dict[str, Any] = {
        "api_base": DEFAULT_BASE,
        "timeout": 10.0,
        "use_proxy": False,
        "headers": dict(DEFAULT_HEADERS),
        "dedupe_seconds": 10.0,
    }
    path = _config_file(ctx)
    if path is None or not path.is_file():
        return settings
    try:
        raw = read_json(path, {})
    except (OSError, ValueError) as exc:
        logger = getattr(ctx, "logger", None)
        if logger is not None:
            logger.warning(f"bilidecode: ignoring invalid config.json: {exc}")
        return settings
    if not isinstance(raw, dict):
        return settings

    for key in ("api_base", "base_url", "base", "api"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            settings["api_base"] = value.strip()
            break
    timeout = raw.get("timeout", raw.get("request_timeout"))
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
        settings["timeout"] = float(timeout)
    if isinstance(raw.get("use_proxy"), bool):
        settings["use_proxy"] = raw["use_proxy"]
    if isinstance(raw.get("headers"), dict):
        settings["headers"] = _merge_headers(DEFAULT_HEADERS, raw["headers"])
    dedupe = raw.get("dedupe_seconds", raw.get("cooldown_seconds", raw.get("dedupe_interval")))
    if isinstance(dedupe, (int, float)) and not isinstance(dedupe, bool) and dedupe >= 0:
        settings["dedupe_seconds"] = float(dedupe)
    return settings


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return 0
    if isinstance(value, str):
        match = _INT_RE.match(value.strip())
        if match:
            try:
                return int(match.group(0))
            except ValueError:
                return 0
    return 0


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _sanitize_text(value: Any) -> str:
    """Escape CQ metacharacters so titles cannot inject CQ segments."""

    text = _as_text(value).replace("\x00", "")
    return text.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")


def _code_of(raw_info: Any) -> int:
    if not isinstance(raw_info, dict):
        return -1
    return _as_int(raw_info.get("code"))


def get_bv(s: str, pos: int = 0) -> tuple[str, int]:
    """Port of ``bili_decode::get_bv``; returns ``("", -1)`` when absent."""

    start = s.find("BV", max(0, pos))
    if start < 0:
        return "", -1
    end = start
    while end < len(s) and ("0" <= s[end] <= "9" or "a" <= s[end] <= "z" or "A" <= s[end] <= "Z"):
        end += 1
    return s[start:end], end


def get_av(s: str, pos: int = 0) -> tuple[int, int]:
    """Port of ``bili_decode::get_av``; returns ``(0, -1)`` when absent."""

    start = s.find("av", max(0, pos))
    if start < 0:
        return 0, -1
    end = start + 2
    value = 0
    while end < len(s) and "0" <= s[end] <= "9":
        value = value * 10 + (ord(s[end]) - 48)
        end += 1
    return value, end


def format_video_info(raw_info: Any) -> str:
    """Format the reply exactly like the C++ ``get_decode_info``."""

    data = raw_info.get("data") if isinstance(raw_info, dict) else None
    if not isinstance(data, dict):
        data = {}
    owner = data.get("owner")
    owner = owner if isinstance(owner, dict) else {}
    stat = data.get("stat")
    stat = stat if isinstance(stat, dict) else {}

    raw_bvid = _as_text(data.get("bvid"))
    bvid = _sanitize_text(raw_bvid)
    tname = _sanitize_text(data.get("tname"))
    title = _sanitize_text(data.get("title"))
    desc_raw = _as_text(data.get("desc"))
    if len(desc_raw) >= 100:
        desc_raw = desc_raw[:100] + "..."
    desc = _sanitize_text(desc_raw).replace("\n", "\n    ")
    owner_name = _sanitize_text(owner.get("name"))
    pic = cq_encode(_as_text(data.get("pic")))
    link = "https://www.bilibili.com/video/" + quote(raw_bvid, safe="") + "/"

    lines = [
        f"[CQ:image,file={pic},id=40000]",
        f"{bvid} 分区：{tname}",
        f"标题：{title}",
        f"简介：{desc}",
        f"UP: {owner_name}",
        (
            f"播放 {to_human_string(_as_int(stat.get('view'))):<8} "
            f"点赞 {to_human_string(_as_int(stat.get('like'))):<8}"
        ),
        (
            f"回复 {to_human_string(_as_int(stat.get('reply'))):<8} "
            f"弹幕 {to_human_string(_as_int(stat.get('danmaku'))):<8}"
        ),
        f"Link: {link}",
    ]
    return trim("\n".join(lines))


class BiliDecode(Plugin):
    name = "bilidecode"
    version = "1.0.0"
    description = "对av和BV号，下载封面图和视频数据"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        # Tests may replace this with a fake monotonic clock.
        self._clock: Any = time.monotonic
        self._last_decode: dict[int, tuple[str, float]] = {}
        settings = _load_settings(ctx)
        self._apply_settings(settings)

    def _apply_settings(self, settings: dict[str, Any]) -> None:
        self._api_base = str(settings.get("api_base", DEFAULT_BASE)).rstrip("/")
        self._timeout = float(settings.get("timeout", 10.0))
        self._use_proxy = bool(settings.get("use_proxy", False))
        headers = settings.get("headers")
        self._headers = dict(headers) if isinstance(headers, dict) else dict(DEFAULT_HEADERS)
        if not any(name.lower() == "host" for name in self._headers):
            netloc = urlsplit(self._api_base).netloc
            if netloc:
                self._headers["Host"] = netloc
        self._dedupe_seconds = float(settings.get("dedupe_seconds", 10.0))

    async def setup(self) -> None:
        self._apply_settings(_load_settings(self.ctx))

    async def reload_state(self, meta: MsgMeta | None = None) -> bool:
        self._apply_settings(_load_settings(self.ctx))
        return True

    def check(self, message: str, meta: MsgMeta | None = None) -> bool:
        # The C++ plugin claims every message and filters text segments itself.
        return True

    def update_group_decode(self, group_id: int, code: str) -> bool:
        gid = int(group_id)
        now = float(self._clock())
        previous = self._last_decode.get(gid)
        if (
            previous is not None
            and previous[0] == code
            and now - previous[1] < self._dedupe_seconds
        ):
            return False
        self._last_decode[gid] = (code, now)
        return True

    async def _get_raw_info(self, identifier: int | str) -> dict[str, Any] | None:
        if isinstance(identifier, int):
            query = f"aid={identifier}"
        else:
            query = f"bvid={identifier}"
        url = f"{self._api_base}{VIDEO_PATH}?{query}"
        try:
            body = await self.ctx.http.get(
                url,
                headers=dict(self._headers),
                use_proxy=self._use_proxy,
                timeout=self._timeout,
            )
            raw = body if isinstance(body, dict) else json.loads(body)
            if not isinstance(raw, dict):
                raise ValueError("Bilibili response is not a JSON object")
            return raw
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning(f"bilidecode: request failed for {identifier}: {exc}")
            return None

    async def _send_decode_info(self, raw_info: dict[str, Any], meta: MsgMeta) -> None:
        await self.ctx.bot.send(format_video_info(raw_info), meta)
        data = raw_info.get("data")
        bvid = data.get("bvid", "") if isinstance(data, dict) else ""
        self.ctx.logger.info(f"bilidecoder: group {meta.group_id} user {meta.user_id}{bvid}")

    async def _process_string(self, text: str, meta: MsgMeta) -> None:
        bvid, _ = get_bv(text)
        if bvid:
            if not meta.group_id or self.update_group_decode(meta.group_id, bvid):
                raw_info = await self._get_raw_info(bvid)
                if raw_info is None:
                    return
                if _code_of(raw_info) == 0:
                    await self._send_decode_info(raw_info, meta)
                    return

        aid, _ = get_av(text)
        if aid:
            if not meta.group_id or self.update_group_decode(meta.group_id, str(aid)):
                raw_info = await self._get_raw_info(aid)
                if raw_info is not None and _code_of(raw_info) == 0:
                    await self._send_decode_info(raw_info, meta)

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        for segment in message.segments or []:
            if not isinstance(segment, dict) or segment.get("type") != "text":
                continue
            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            text = data.get("text")
            if not isinstance(text, str):
                continue
            try:
                await self._process_string(text, meta)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ctx.logger.warning(f"bilidecode: failed to process text: {exc}")

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "对av和BV号，下载封面图和视频数据"


PLUGIN = BiliDecode
