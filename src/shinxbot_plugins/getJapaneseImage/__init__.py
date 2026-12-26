"""Default ``getJapaneseImage`` function plugin (随机二次元图片)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.storage import read_json

__all__ = ["PLUGIN", "DEFAULT_ENDPOINT", "ERROR_TEXT", "JapaneseImage"]

DEFAULT_ENDPOINT = "https://www.dmoe.cc/random.php?return=json"
ERROR_TEXT = "dmoe网站链接有问题"
DEFAULT_CONFIG: dict[str, Any] = {
    "url": DEFAULT_ENDPOINT,
    "timeout": 10.0,
    "use_proxy": False,
}


def _config_file(ctx: Any) -> Path | None:
    try:
        return Path(ctx.config_path("config.json"))
    except Exception:
        base = getattr(ctx, "config_dir", None)
        return Path(base) / "config.json" if base is not None else None


def _load_settings(ctx: Any) -> dict[str, Any]:
    settings = dict(DEFAULT_CONFIG)
    path = _config_file(ctx)
    if path is None or not path.is_file():
        return settings
    try:
        raw = read_json(path, {})
    except (OSError, ValueError) as exc:
        logger = getattr(ctx, "logger", None)
        if logger is not None:
            logger.warning(f"getJapaneseImage: ignoring invalid config.json: {exc}")
        return settings
    if not isinstance(raw, dict):
        return settings

    endpoint = raw.get("url") or raw.get("endpoint") or raw.get("template")
    base = raw.get("base_url") or raw.get("base") or raw.get("api_base") or raw.get("api_url")
    if not isinstance(endpoint, str) and isinstance(base, str) and base.strip():
        path = raw.get("path")
        if not isinstance(path, str) or not path.strip():
            path = "/random.php?return=json"
        endpoint = base.strip().rstrip("/") + "/" + path.lstrip("/")
    if isinstance(endpoint, str) and endpoint.strip():
        settings["url"] = endpoint.strip().replace("{base}", str(base or "").rstrip("/"))
    timeout = raw.get("timeout", raw.get("request_timeout"))
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
        settings["timeout"] = float(timeout)
    if isinstance(raw.get("use_proxy"), bool):
        settings["use_proxy"] = raw["use_proxy"]
    return settings


class JapaneseImage(Plugin):
    name = "getJapaneseImage"
    version = "1.0.0"
    description = "随机二次元图片"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._settings = _load_settings(ctx)

    async def setup(self) -> None:
        self._settings = _load_settings(self.ctx)

    async def reload_state(self, meta: MsgMeta | None = None) -> bool:
        self._settings = _load_settings(self.ctx)
        return True

    def check(self, message: str, meta: MsgMeta | None = None) -> bool:
        return message == "来点二次元"

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if not self.check(message.text or ""):
            return
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        except Exception as exc:
            self.ctx.logger.warning(f"getJapaneseImage: mark_msg_as_read failed: {exc}")

        url = str(self._settings.get("url", DEFAULT_ENDPOINT))
        timeout = float(self._settings.get("timeout", 10.0))
        use_proxy = bool(self._settings.get("use_proxy", False))
        try:
            body = await self.ctx.http.get(url, use_proxy=use_proxy, timeout=timeout)
            data = body if isinstance(body, dict) else json.loads(body)
            image_url = data.get("imgurl") if isinstance(data, dict) else None
            if not isinstance(image_url, str) or not image_url.strip():
                raise ValueError("response has no imgurl")
        except Exception as exc:
            self.ctx.logger.warning(
                f"Auto2DAnimateImg at group {meta.group_id} Connect error: {exc}"
            )
            await self.ctx.bot.send(ERROR_TEXT, meta)
            return

        await self.ctx.bot.send(f"[CQ:image,file={image_url.strip()},id=40000]", meta)
        self.ctx.logger.info(f"Auto2DAnimateImg at group {meta.group_id} by {meta.user_id}")

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "纸片人图片：来点二次元"


PLUGIN = JapaneseImage
