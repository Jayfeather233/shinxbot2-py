"""Default ``httpcats`` function plugin: HTTP status cats."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.storage import read_json

__all__ = ["PLUGIN", "DEFAULT_ENDPOINT", "HttpCats", "parse_status_code"]

DEFAULT_ENDPOINT = "https://httpcats.com/{code}.jpg"
DEFAULT_CONFIG: dict[str, Any] = {
    "endpoint": DEFAULT_ENDPOINT,
    "timeout": 10.0,
    "use_proxy": False,
}

_INT_RE = re.compile(r"^[+-]?\d+")


def _config_file(ctx: Any) -> Path | None:
    try:
        return Path(ctx.config_path("config.json"))
    except Exception:
        base = getattr(ctx, "config_dir", None)
        return Path(base) / "config.json" if base is not None else None


def _load_settings(ctx: Any) -> dict[str, Any]:
    """Read optional endpoint overrides without creating a config file.

    The original plugin had no configuration.  Keeping the defaults file-less
    preserves that behaviour while still allowing deployments to point the
    command at a mirror.
    """

    settings = dict(DEFAULT_CONFIG)
    path = _config_file(ctx)
    if path is None or not path.is_file():
        return settings
    try:
        raw = read_json(path, {})
    except (OSError, ValueError) as exc:
        logger = getattr(ctx, "logger", None)
        if logger is not None:
            logger.warning(f"httpcats: ignoring invalid config.json: {exc}")
        return settings
    if not isinstance(raw, dict):
        return settings

    endpoint = raw.get("endpoint") or raw.get("template") or raw.get("url")
    base = raw.get("base_url") or raw.get("base") or raw.get("api_base") or raw.get("api_url")
    if not isinstance(endpoint, str) and isinstance(base, str) and base.strip():
        endpoint = base.strip()
        path = raw.get("path")
        if isinstance(path, str) and path.strip():
            endpoint = endpoint.rstrip("/") + "/" + path.lstrip("/")
    if isinstance(endpoint, str) and endpoint.strip():
        settings["endpoint"] = endpoint.strip()
    timeout = raw.get("timeout", raw.get("request_timeout"))
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
        settings["timeout"] = float(timeout)
    if isinstance(raw.get("use_proxy"), bool):
        settings["use_proxy"] = raw["use_proxy"]
    return settings


def _endpoint_url(template: str, code: int) -> str:
    text = template.strip()
    if "{code}" in text:
        return text.replace("{code}", str(code))
    return text.rstrip("/") + f"/{code}.jpg"


def parse_status_code(message: str) -> int:
    """Port of the C++ ``stoi(message.substr(8))`` clamp, without crashes."""

    # The C++ code always drops the first eight bytes ("httpcat" + one more
    # character) and parses the integer prefix of the remainder.
    tail = message[8:] if len(message) > 8 else ""
    match = _INT_RE.match(tail.lstrip())
    if match is None:
        return 404
    try:
        code = int(match.group(0))
    except ValueError:
        return 404
    if code < 100 or code > 599:
        return 404
    return code


class HttpCats(Plugin):
    name = "httpcats"
    version = "1.0.0"
    description = "HTTP status code with cats"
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
        return message.startswith("httpcat")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text or ""
        if not self.check(text):
            return
        code = parse_status_code(text)
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        except Exception as exc:
            self.ctx.logger.warning(f"httpcats: mark_msg_as_read failed: {exc}")
        url = _endpoint_url(str(self._settings.get("endpoint", DEFAULT_ENDPOINT)), code)
        await self.ctx.bot.send(f"[CQ:image,file={url},id=40000]", meta)
        self.ctx.logger.info(f"httpcats at group {meta.group_id} by {meta.user_id}")

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "Http status code with cats. httpcats 404"


PLUGIN = HttpCats
