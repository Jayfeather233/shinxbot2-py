from __future__ import annotations

import json
from pathlib import Path

import pytest
import pyzipper

from shinxbot.cli import main
from shinxbot.config import load_config
from shinxbot.errors import MigrationError
from shinxbot.migration import migrate_from_backup, migrate_from_directory
from shinxbot.paths import RuntimePaths


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, (dict, list)):
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    elif isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(str(data), encoding="utf-8")


def make_legacy(root: Path) -> Path:
    legacy = root / "legacy"
    _write(legacy / "config/port.txt", "3100 8100 secret-token\n")
    _write(legacy / "config/core/op_list.json", [123456, "789012", 123456, "bad"])
    _write(legacy / "config/core/recover.json", {"commands": ["echo alive", "", "date"]})
    _write(
        legacy / "config/core/module_load.json",
        {"functions": ["openai", "guessmap", "custom_cpp"], "events": ["poke"]},
    )
    _write(legacy / "config/features/openai/openai.json", {"keys": ["sk-test"], "model": "m"})
    _write(legacy / "config/features/openai/openai_example.json", {"example": True})
    _write(legacy / "config/gpt3_5/123.json", {"pre_prompt": [], "history": []})
    _write(legacy / "config/gpt3_5/backups/123/t.json", {"history": []})
    _write(legacy / "config/features/gpt3_5/456.json", {"pre_prompt": [], "history": []})
    _write(legacy / "config/features/warn_recorder/warns.json", {"1": {"2": ["x"]}})
    _write(legacy / "config/features/informer/informer.json", [])
    _write(legacy / "config/features/op_gray/g_list.json", {})
    _write(legacy / "config/features/cat/user_list.json", [2])
    _write(legacy / "config/features/cat/users/2.json", {"name": "kitty"})
    _write(legacy / "config/features/forwarder/forwarder.json", [])
    _write(legacy / "config/features/pkm/182.json", {"private": "preserve"})
    _write(legacy / "config/features/621/621_level.json", {"level": 1})
    _write(legacy / "resource/auto114/homodata.txt", "114514 114514\n")
    _write(legacy / "resource/mt/uuid/0", b"\x01\x02")
    _write(legacy / "resource/reply/a.png", b"png")
    _write(legacy / "resource/download/cache.bin", b"skip")
    _write(legacy / "resource/r_color/FFFFFF.png", b"skip")
    _write(legacy / "resource/guessmap/images/A/x.jpg", b"jpg")
    return legacy


def test_migrate_directory_extracts_core_and_preserves_unknown(tmp_path: Path):
    legacy = make_legacy(tmp_path)
    before = {
        p.relative_to(legacy).as_posix(): p.read_bytes() for p in legacy.rglob("*") if p.is_file()
    }
    target = tmp_path / "new"
    paths = RuntimePaths.at(target)
    report = migrate_from_directory(legacy, paths)
    assert report.config_written and report.registry_written
    config = load_config(paths)
    assert config.onebot.api_base == "http://127.0.0.1:3100"
    assert config.onebot.listen_port == 8100
    assert config.onebot.access_token == "secret-token"
    assert config.admin.operators == [123456, 789012]
    assert config.recovery.commands == ["echo alive", "", "date"]
    registry = json.loads((target / "data/core/plugins.json").read_text(encoding="utf-8"))
    assert registry["enabled"] == ["openai", "guessmap", "poke"]
    # known feature locations
    assert (target / "config/plugins/openai/openai.json").exists()
    assert (target / "data/plugins/openai/gpt3_5/123.json").exists()
    assert (target / "data/plugins/openai/gpt3_5/backups/123/t.json").exists()
    assert (target / "data/plugins/openai/gpt3_5/456.json").exists()
    assert (target / "data/plugins/warn_recorder/warns.json").exists()
    assert (target / "data/plugins/informer/informer.json").exists()
    assert (target / "data/plugins/op_gray/g_list.json").exists()
    assert (target / "data/plugins/cat/users/2.json").exists()
    assert (target / "config/plugins/msg_forwarder/forwarder.json").exists()
    # unknown production plugins preserved
    assert (target / "data/migration/unmapped/config/features/pkm/182.json").exists()
    assert (target / "data/migration/unmapped/config/features/621/621_level.json").exists()
    assert any("custom_cpp" in warning for warning in report.warnings)
    # resources copied except transient caches
    assert (target / "resource/mt/uuid/0").read_bytes() == b"\x01\x02"
    assert (target / "resource/reply/a.png").exists()
    assert (target / "resource/guessmap/images/A/x.jpg").exists()
    assert not (target / "resource/download/cache.bin").exists()
    assert not (target / "resource/r_color/FFFFFF.png").exists()
    assert "resource/download/cache.bin" in report.skipped
    # originals untouched, including secrets
    after = {
        p.relative_to(legacy).as_posix(): p.read_bytes() for p in legacy.rglob("*") if p.is_file()
    }
    assert before == after
    # rerun without overwrite does not clobber; overwrite updates
    marker = target / "config/plugins/openai/openai.json"
    marker.write_text('{"changed": true}', encoding="utf-8")
    report2 = migrate_from_directory(legacy, paths)
    assert report2.config_written is False
    assert json.loads(marker.read_text(encoding="utf-8")) == {"changed": True}
    report3 = migrate_from_directory(legacy, paths, overwrite=True)
    assert report3.config_written
    assert json.loads(marker.read_text(encoding="utf-8"))["model"] == "m"


def test_migrate_dry_run_and_no_resources(tmp_path: Path):
    legacy = make_legacy(tmp_path)
    target = tmp_path / "new"
    report = migrate_from_directory(
        legacy, RuntimePaths.at(target), dry_run=True, copy_resources=False
    )
    assert report.dry_run and report.config_written
    assert not target.exists()
    assert report.enabled == ["openai", "guessmap", "poke"]


def test_migrate_aes_backup_zip(tmp_path: Path):
    legacy = make_legacy(tmp_path)
    archive = tmp_path / "backup.zip"
    with pyzipper.AESZipFile(
        archive,
        "w",
        compression=pyzipper.ZIP_DEFLATED,
        encryption=pyzipper.WZ_AES,
    ) as zf:
        zf.setencryption(pyzipper.WZ_AES, nbits=256)
        zf.setpassword(b"synthetic-backup-password")
        for path in sorted(legacy.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(legacy).as_posix())
    target = tmp_path / "fromzip"
    paths = RuntimePaths.at(target)
    with pytest.raises(MigrationError):
        migrate_from_backup(archive, "wrong", paths)
    report = migrate_from_backup(archive, "synthetic-backup-password", paths)
    assert report.config_written
    assert load_config(paths).admin.operators == [123456, 789012]
    assert (target / "config/plugins/openai/openai.json").exists()
    assert (target / "resource/reply/a.png").exists()
    assert (target / "data/migration/unmapped/config/features/pkm/182.json").exists()


def test_cli_migrate_and_init(tmp_path: Path, capsys):
    legacy = make_legacy(tmp_path)
    target = tmp_path / "cli-target"
    rc = main(["migrate", "--root", str(target), "--legacy", str(legacy), "--no-resources"])
    assert rc == 0
    output = capsys.readouterr().out
    assert "迁移目标" in output
    assert "secret-token" not in output
    assert (target / "config/shinxbot.toml").exists()
    init_target = tmp_path / "init-target"
    rc = main(
        [
            "init",
            "--root",
            str(init_target),
            "--api-base",
            "http://127.0.0.1:4001",
            "--listen-port",
            "9001",
            "--operators",
            "42",
            "43",
        ]
    )
    assert rc == 0
    cfg = load_config(RuntimePaths.at(init_target))
    assert cfg.onebot.api_base == "http://127.0.0.1:4001"
    assert cfg.admin.operators == [42, 43]
