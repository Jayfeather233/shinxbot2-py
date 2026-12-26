"""Bot logging: stdout/stderr plus per-QQ daily files like the C++ runtime."""

from __future__ import annotations

import sys
import threading
from datetime import datetime
from typing import TextIO
from zoneinfo import ZoneInfo

from shinxbot.paths import RuntimePaths

_TAGS = {"INFO": "INFO", "WARNING": "WARNING", "ERROR": "ERROR"}
_FILES = {"INFO": "info.log", "WARNING": "warn.log", "ERROR": "erro.log"}


class BotLog:
    def __init__(self, paths: RuntimePaths, *, timezone: str = "Asia/Shanghai") -> None:
        self.paths = paths
        self.timezone = ZoneInfo(timezone)
        self.qq = 0
        self._lock = threading.RLock()
        self._day = ""
        self._streams: dict[str, TextIO] = {}

    def set_qq(self, qq: int) -> None:
        with self._lock:
            self.qq = int(qq)
            self._refresh(self._now())

    def _now(self) -> datetime:
        return datetime.now(self.timezone)

    def _refresh(self, now: datetime) -> None:
        day = now.strftime("%Y-%m-%d")
        if not self.qq:
            return
        if day == self._day and self._streams:
            return
        self._close_streams()
        directory = self.paths.log_dir / str(self.qq) / now.strftime("%Y_%m_%d")
        directory.mkdir(parents=True, exist_ok=True)
        for level, name in _FILES.items():
            self._streams[level] = (directory / name).open("a", encoding="utf-8", newline="\n")
        self._day = day

    def _close_streams(self) -> None:
        for stream in self._streams.values():
            try:
                stream.close()
            except OSError:
                pass
        self._streams.clear()

    def close(self) -> None:
        with self._lock:
            self._close_streams()
            self._day = ""

    def log(self, level: str, message: str, *, source: str | None = None) -> None:
        level = level.upper()
        if level == "WARN":
            level = "WARNING"
        if level not in _TAGS:
            level = "INFO"
        now = self._now()
        text = message if source is None else f"{source}: {message}"
        line = f"[{now:%H:%M:%S}][{_TAGS[level]}] {text}\n"
        with self._lock:
            try:
                self._refresh(now)
            except OSError:
                pass
            stream = sys.stderr if level == "ERROR" else sys.stdout
            try:
                stream.write(line)
                stream.flush()
            except (OSError, ValueError):
                pass
            output = self._streams.get(level)
            if output is not None:
                try:
                    output.write(line)
                    output.flush()
                except (OSError, ValueError):
                    pass

    def info(self, message: str, *, source: str | None = None) -> None:
        self.log("INFO", message, source=source)

    def warning(self, message: str, *, source: str | None = None) -> None:
        self.log("WARNING", message, source=source)

    warn = warning

    def error(self, message: str, *, source: str | None = None) -> None:
        self.log("ERROR", message, source=source)


__all__ = ["BotLog"]
