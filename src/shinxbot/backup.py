"""AES-256 encrypted ZIP backups, compatible with libzip's AES archives."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pyzipper

from shinxbot.log import BotLog


def _safe_relative(value: str) -> PurePosixPath | None:
    if not value.strip():
        return None
    if "\x00" in value:
        raise ValueError("backup relative path contains NUL")
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized.split("/", 1)[0]:
        raise ValueError(f"backup relative path must be relative: {value!r}")
    parts = [part for part in normalized.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise ValueError(f"backup relative path cannot contain '..': {value!r}")
    return PurePosixPath(*parts) if parts else None


@dataclass(slots=True)
class BackupEntry:
    path: Path
    rele_path: PurePosixPath | None
    password: str


class BackupRegistry:
    def __init__(self, log: BotLog) -> None:
        self.log = log
        self._entries: dict[str, list[BackupEntry]] = {}

    def add(
        self,
        owner: str,
        path: str | Path,
        rele_path: str = "",
        password: str = "",
    ) -> None:
        source = Path(path)
        relative = _safe_relative(rele_path)
        self._entries.setdefault(owner, []).append(BackupEntry(source, relative, password))

    def remove_owner(self, owner: str) -> None:
        self._entries.pop(owner, None)

    def clear(self) -> None:
        self._entries.clear()

    def snapshot(self) -> dict[str, list[BackupEntry]]:
        return {owner: list(entries) for owner, entries in self._entries.items()}

    def _iter_files(self, entry: BackupEntry) -> list[tuple[Path, PurePosixPath]]:
        source = entry.path
        if source.is_symlink():
            return []
        if source.is_file():
            base_name = (
                entry.rele_path / source.name if entry.rele_path else PurePosixPath(source.name)
            )
            return [(source, base_name)]
        if not source.is_dir():
            self.log.warning(f"backup source does not exist: {source}")
            return []
        prefix = entry.rele_path or PurePosixPath(source.name)
        files: list[tuple[Path, PurePosixPath]] = []
        for current, directories, names in os.walk(source, followlinks=False):
            directories[:] = sorted(
                name for name in directories if not (Path(current) / name).is_symlink()
            )
            for name in sorted(names):
                path = Path(current) / name
                if path.is_symlink() or not path.is_file():
                    continue
                relative = path.relative_to(source).as_posix()
                files.append((path, prefix / relative))
        return files

    def build(self, destination: str | Path, default_password: str) -> Path:
        """Create an encrypted archive synchronously (run in a worker thread)."""

        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not default_password:
            raise ValueError("AES backup requires a non-empty default password")
        fd, temporary_name = tempfile.mkstemp(
            prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
        )
        os.close(fd)
        temporary = Path(temporary_name)
        try:
            with pyzipper.AESZipFile(
                temporary,
                "w",
                compression=pyzipper.ZIP_DEFLATED,
                encryption=pyzipper.WZ_AES,
                allowZip64=True,
            ) as archive:
                archive.setencryption(pyzipper.WZ_AES, nbits=256)
                for entries in self.snapshot().values():
                    for entry in entries:
                        password = entry.password or default_password
                        archive.setpassword(password.encode("utf-8"))
                        for file_path, arcname in self._iter_files(entry):
                            archive.write(file_path, str(arcname))
            os.replace(temporary, target)
        except BaseException:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise
        return target

    async def create(self, destination: str | Path, default_password: str) -> Path:
        return await asyncio.to_thread(self.build, destination, default_password)


__all__ = ["BackupEntry", "BackupRegistry"]
