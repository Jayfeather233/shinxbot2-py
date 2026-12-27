"""OneBot 11 HTTP transport: reverse event intake and forward API calls."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from aiohttp import web

from shinxbot.errors import OneBotError
from shinxbot.log import BotLog


class OneBotAPI:
    """Forward HTTP API client (``POST /<action>`` / ``GET /<action>``)."""

    def __init__(
        self,
        api_base: str,
        access_token: str = "",
        *,
        timeout: float = 600.0,
        log: BotLog | None = None,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.access_token = access_token
        self.timeout = timeout
        self.log = log
        self._session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        if self._session is not None:
            return
        # The C++ implementation always sends the header, even for an empty token.
        headers: dict[str, str] = {"Authorization": f"Bearer {self.access_token}"}
        self._session = aiohttp.ClientSession(
            base_url=self.api_base + "/",
            headers=headers,
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=64),
        )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _request(
        self,
        method: str,
        action: str,
        payload: Any = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if self._session is None:
            raise RuntimeError("OneBotAPI.start() has not been called")
        action = action.lstrip("/")
        effective_timeout = self.timeout if timeout is None else timeout
        client_timeout = aiohttp.ClientTimeout(total=effective_timeout)
        kwargs: dict[str, Any] = {"timeout": client_timeout}
        if method == "POST":
            kwargs["json"] = {} if payload is None else payload
        elif payload is not None:
            kwargs["params"] = payload
        try:
            async with self._session.request(method, action, **kwargs) as response:
                raw = await response.text(errors="replace")
                if response.status // 100 != 2:
                    if self.log:
                        self.log.error(
                            f"Connect to {self.api_base}/{action} failed with code {response.status}"
                        )
                    raise OneBotError(
                        f"HTTP request failed: status={response.status}",
                        status=response.status,
                        body=raw[:500],
                    )
        except OneBotError:
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            if self.log:
                self.log.error(f"Connect to {self.api_base}/{action} failed: {exc}")
            raise OneBotError(f"Connect to {self.api_base}/{action} failed: {exc}") from exc
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    async def call(
        self,
        action: str,
        payload: Any = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return await self._request("POST", action, payload, timeout=timeout)

    async def get(
        self,
        action: str,
        payload: Any = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return await self._request("GET", action, payload, timeout=timeout)


EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


class OneBotServer:
    """Receive OneBot 11 HTTP POST events on ``/`` and answer ``{}``."""

    def __init__(
        self,
        host: str,
        port: int,
        handler: EventHandler,
        *,
        log: BotLog | None = None,
        event_token: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.handler = handler
        self.log = log
        self.event_token = event_token
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.bound_port: int | None = None

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        if self.event_token:
            authorization = request.headers.get("Authorization", "")
            header_token = request.headers.get("X-ShinxBot-Token", "")
            authorized = hmac.compare_digest(
                authorization.encode("utf-8"), f"Bearer {self.event_token}".encode()
            ) or hmac.compare_digest(header_token.encode("utf-8"), self.event_token.encode("utf-8"))
            if not authorized:
                # NapCat/OneBot 11 HTTP callbacks sign the raw request body:
                # X-Signature: sha1=<hex(HMAC-SHA1(token, body))>.
                signature = request.headers.get("X-Signature", "").strip()
                algorithm, _, provided = signature.partition("=")
                if algorithm.lower() == "sha1" and provided:
                    expected = hmac.new(
                        self.event_token.encode("utf-8"), body, hashlib.sha1
                    ).hexdigest()
                    authorized = hmac.compare_digest(provided.strip().lower(), expected)
            if not authorized:
                if self.log:
                    self.log.warning("rejected reverse-HTTP event: missing or invalid event token")
                return web.json_response({"error": "unauthorized"}, status=401)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            if self.log:
                self.log.error(f"invalid OneBot event JSON: {exc}")
            return web.json_response({})
        if isinstance(payload, dict):
            try:
                await self.handler(payload)
            except Exception as exc:  # the worker normally contains plugin errors
                if self.log:
                    self.log.error(f"unhandled event processing error: {exc!r}")
        return web.Response(text="{}", content_type="application/json")

    async def start(self) -> int:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port, reuse_address=True)
        await self._site.start()
        sockets = self._site._server.sockets  # type: ignore[union-attr]
        self.bound_port = sockets[0].getsockname()[1]
        return self.bound_port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None


__all__ = ["OneBotAPI", "OneBotServer"]
