"""Default ``hhsh`` function plugin: Chinese abbreviation lookup.

Messages starting with the raw prefix ``hhsh `` are sent to the nbnhhsh API
(``https://lab.magiconch.com`` by default) and the returned entries are
formatted in the same Chinese wording as the reference plugin.

The API base is configurable through the optional file
``config/plugins/hhsh/hhsh.json``::

    {"api_base": "https://lab.magiconch.com"}

or with a complete endpoint as ``"api_url"``.  The file is never created by
the plugin; it is read lazily on first use (and again after
``/plugin reload-config hhsh``).  The class attribute :attr:`Hhsh.api_base`
can also be overridden by embedders and tests.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.storage import read_json

__all__ = [
    "API_PATH",
    "DEFAULT_API_BASE",
    "PLUGIN",
    "CONFIG_FILENAME",
    "Hhsh",
    "format_results",
]

DEFAULT_API_BASE = "https://lab.magiconch.com"
API_PATH = "/api/nbnhhsh/guess"
CONFIG_FILENAME = "hhsh.json"

SHORT_USAGE = "首字母缩写识别： hhsh + 缩写 "
SHORT_HELP = "首字母缩写识别： hhsh+缩写"
CONNECTION_FAILED = "failed to connect to hhsh"


def _validate_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.netloc)


def _join_endpoint(base: str) -> str:
    base = base.strip().rstrip("/")
    if base.endswith(API_PATH):
        return base
    return base + API_PATH


def _as_text(value: Any) -> str:
    """Approximate jsoncpp ``asString()`` for nullable API values."""

    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def format_results(items: Any) -> str:
    """Format the JSON array returned by ``/api/nbnhhsh/guess``.

    Each entry contributes one paragraph; results are separated by a real
    newline.  ``inputting`` (fallback guesses) takes precedence over
    ``trans``, ``null`` trans means not recorded, and candidate words keep the
    reference's trailing space.
    """

    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for raw_item in items:
        item = raw_item if isinstance(raw_item, dict) else {}
        name = _as_text(item.get("name"))
        if "inputting" in item:
            maybe = item.get("inputting")
            if not isinstance(maybe, list) or len(maybe) == 0:
                parts.append(name + "尚未录入")
            else:
                body = "".join(_as_text(value) + " " for value in maybe)
                parts.append(name + "有可能是：\n" + body)
        elif "trans" in item:
            trans = item.get("trans")
            if trans is None:
                parts.append(name + "未收录")
            else:
                values = trans if isinstance(trans, list) else [trans]
                body = "".join(_as_text(value) + " " for value in values)
                parts.append(name + "是：\n" + body)
        else:
            parts.append(name + "未收录")
    return "\n".join(parts)


class Hhsh(Plugin):
    name = "hhsh"
    version = "1.0.0"
    description = "首字母缩写识别"
    kind = "function"
    #: Default service origin; may be overridden by subclasses/tests or config.
    api_base = DEFAULT_API_BASE

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._endpoint_cache: str | None = None

    @staticmethod
    def check(message: str) -> bool:
        return message.startswith("hhsh ")

    def _config_path(self) -> Any:
        return self.ctx.config_dir / CONFIG_FILENAME

    def resolve_endpoint(self) -> str:
        """Return the API endpoint, reading the optional config lazily."""

        if self._endpoint_cache is not None:
            return self._endpoint_cache
        endpoint: str | None = None
        path = self._config_path()
        if path.is_file():
            try:
                data = read_json(path, {}, create_default=False)
            except Exception as exc:
                self.ctx.logger.warning(f"failed to load hhsh config: {exc}")
                data = None
            if isinstance(data, dict):
                raw_url = data.get("api_url", data.get("url"))
                if isinstance(raw_url, str) and raw_url.strip():
                    candidate = raw_url.strip()
                    if _validate_http_url(candidate):
                        endpoint = candidate
                    else:
                        self.ctx.logger.warning(f"ignoring invalid hhsh api_url: {candidate!r}")
                if endpoint is None:
                    raw_base = data.get("api_base", data.get("base_url"))
                    if isinstance(raw_base, str) and raw_base.strip():
                        candidate = _join_endpoint(raw_base)
                        if _validate_http_url(candidate):
                            endpoint = candidate
                        else:
                            self.ctx.logger.warning(f"ignoring invalid hhsh api_base: {raw_base!r}")
        if endpoint is None:
            default_base = str(getattr(self, "api_base", "") or DEFAULT_API_BASE)
            candidate = _join_endpoint(default_base)
            endpoint = candidate if _validate_http_url(candidate) else DEFAULT_API_BASE + API_PATH
        self._endpoint_cache = endpoint
        return endpoint

    async def _mark_read(self, meta: MsgMeta) -> None:
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        except Exception as exc:  # best-effort read receipt
            self.ctx.logger.warning(f"failed to mark message as read: {exc}")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        raw = message.text
        if not raw.startswith("hhsh "):
            return
        await self._mark_read(meta)
        if len(raw) <= 5:
            await self.ctx.bot.send(SHORT_USAGE, meta)
            return

        query = ",".join(raw[5:].split())
        try:
            body = await self.ctx.http.post(self.resolve_endpoint(), json={"text": query})
            data = json.loads(body) if isinstance(body, (str, bytes, bytearray)) else body
            if isinstance(data, dict) and "name" in data:
                data = [data]
            if not isinstance(data, list):
                raise ValueError("unexpected hhsh response")
        except Exception as exc:
            self.ctx.logger.warning(f"{CONNECTION_FAILED}: {exc}")
            await self.ctx.bot.send(CONNECTION_FAILED, meta)
            return

        result = format_results(data)
        self.ctx.logger.info(f"nbnhhsh at group {meta.group_id} by {meta.user_id}")
        await self.ctx.bot.send(result, meta)

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return SHORT_HELP

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self._endpoint_cache = None
        return True


PLUGIN = Hhsh
