"""Small, dependency-free JSON/text persistence helpers."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def read_text(path: str | Path, default: str = "") -> str:
    file_path = Path(path)
    try:
        return file_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default


def write_text(path: str | Path, content: str, *, atomic: bool = True) -> None:
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    if not atomic:
        file_path.write_text(content, encoding="utf-8", newline="\n")
        return
    fd, temporary = tempfile.mkstemp(prefix=file_path.name + ".", dir=str(file_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, file_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def read_json(path: str | Path, default: Any = None, *, create_default: bool = False) -> Any:
    """Read JSON, returning a deep copy of ``default`` if the file is absent.

    The original helpers often create the default file on first read.  Pass
    ``create_default=True`` for that behaviour.
    """

    file_path = Path(path)
    if not file_path.exists():
        value = copy.deepcopy(default)
        if create_default:
            write_json(file_path, value, pretty=True)
        return value
    try:
        return json.loads(file_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON in {file_path}: {exc}") from exc


def write_json(path: str | Path, data: Any, *, pretty: bool = False, atomic: bool = True) -> None:
    if pretty:
        content = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        content = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    write_text(path, content + "\n", atomic=atomic)


__all__ = ["read_json", "read_text", "write_json", "write_text"]
