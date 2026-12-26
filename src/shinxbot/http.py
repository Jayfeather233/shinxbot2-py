"""Async HTTP helper for external services and file downloads."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from typing import Any

import aiohttp

from shinxbot.log import BotLog


class HttpRequestError(RuntimeError):
    """Non-2xx response or transport failure.

    ``status`` is the HTTP status when a response was received (otherwise
    ``None``); ``body`` keeps the full response body for programmatic callers
    such as AI plugins that need provider error JSON. ``str(error)`` remains
    short and safe to show in chat.
    """

    def __init__(self, message: str, *, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _summarize(body: str) -> str:
    if not body:
        return "empty"
    if "<!DOCTYPE html" in body or "<html" in body or "<noscript" in body:
        return f"[html body omitted, {len(body.encode('utf-8'))} bytes]"
    flat = "".join(ch if ch.isprintable() else "?" for ch in body[:180])
    return flat + ("..." if len(body) > 180 else "")


class HttpClient:
    """Two aiohttp sessions: direct, and environment-proxy aware.

    ``use_proxy=True`` mirrors the C++ helpers' proxy flag and honours
    ``HTTP_PROXY``/``HTTPS_PROXY`` (also lowercase).
    """

    def __init__(self, log: BotLog, *, default_timeout: float = 600.0) -> None:
        self.log = log
        self.default_timeout = default_timeout
        self._direct: aiohttp.ClientSession | None = None
        self._proxied: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        if self._direct is None:
            connector = aiohttp.TCPConnector(limit=64)
            self._direct = aiohttp.ClientSession(connector=connector, trust_env=False)
            try:
                # A separate connector is required because proxy handling is session-wide.
                proxy_connector = aiohttp.TCPConnector(limit=64)
                self._proxied = aiohttp.ClientSession(connector=proxy_connector, trust_env=True)
            except BaseException:
                await self._direct.close()
                self._direct = None
                raise

    async def close(self) -> None:
        for session in (self._direct, self._proxied):
            if session is not None:
                await session.close()
        self._direct = self._proxied = None

    def _session(self, use_proxy: bool) -> aiohttp.ClientSession:
        session = self._proxied if use_proxy else self._direct
        if session is None:
            raise RuntimeError("HttpClient.start() has not been called")
        return session

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: Any = None,
        data: bytes | str | None = None,
        use_proxy: bool = False,
        timeout: float | None = None,
    ) -> tuple[int, str]:
        session = self._session(use_proxy)
        client_timeout = aiohttp.ClientTimeout(
            total=self.default_timeout if timeout is None else timeout
        )
        try:
            async with session.request(
                method.upper(),
                url,
                headers=headers,
                params=params,
                json=json,
                data=data,
                timeout=client_timeout,
            ) as response:
                body = await response.text(errors="replace")
                if response.status // 100 != 2:
                    message = f"HTTP {response.status} for {url}: {_summarize(body)}"
                    self.log.error(message)
                    raise HttpRequestError(message, status=response.status, body=body)
                return response.status, body
        except HttpRequestError:
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            message = f"HTTP request to {url} failed: {exc}"
            self.log.error(message)
            raise HttpRequestError(message) from exc

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        use_proxy: bool = False,
        timeout: float | None = None,
    ) -> str:
        _, body = await self.request(
            "GET", url, headers=headers, params=params, use_proxy=use_proxy, timeout=timeout
        )
        return body

    async def post(
        self,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        use_proxy: bool = False,
        timeout: float | None = None,
    ) -> str:
        _, body = await self.request(
            "POST", url, headers=headers, json=json, use_proxy=use_proxy, timeout=timeout
        )
        return body

    async def download(
        self,
        url: str,
        destination: str | Path,
        *,
        headers: dict[str, str] | None = None,
        use_proxy: bool = False,
        timeout: float | None = None,
    ) -> Path:
        """Download bytes to a file, creating parent directories."""

        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        session = self._session(use_proxy)
        client_timeout = aiohttp.ClientTimeout(
            total=self.default_timeout if timeout is None else timeout
        )
        fd, temporary_name = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
        os.close(fd)
        temporary = Path(temporary_name)
        try:
            async with session.get(
                url, headers=headers, timeout=client_timeout, allow_redirects=True
            ) as response:
                if response.status // 100 != 2:
                    body = (await response.text(errors="replace"))[:500]
                    raise HttpRequestError(
                        f"download {url} failed: HTTP {response.status} {body}",
                        status=response.status,
                        body=body,
                    )
                with temporary.open("wb") as handle:
                    async for chunk in response.content.iter_chunked(65536):
                        handle.write(chunk)
            os.replace(temporary, target)
            return target
        except BaseException as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(exc, HttpRequestError):
                raise
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
                raise HttpRequestError(f"download {url} failed: {exc}") from exc
            raise


__all__ = ["HttpClient", "HttpRequestError"]
