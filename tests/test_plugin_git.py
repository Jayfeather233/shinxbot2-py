from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from shinxbot.config import AppConfig
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime


def git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def make_git_plugin(base: Path, version: str) -> tuple[Path, str]:
    repo = base / "remote-demo"
    repo.mkdir(parents=True)
    (repo / "plugin.py").write_text(
        f'''
from shinxbot import Plugin
class RemoteDemo(Plugin):
    name = "remote-demo"
    version = "{version}"
    description = "git installed demo"
    async def on_message(self, message, meta):
        if message.text == "version":
            await self.ctx.bot.send("{version}", meta)
PLUGIN = RemoteDemo
'''.lstrip(),
        encoding="utf-8",
    )
    git(repo, "init", "-b", "main")
    git(repo, "add", "plugin.py")
    git(repo, "commit", "-m", f"version {version}")
    return repo, repo.as_uri()


@pytest.mark.asyncio
async def test_install_update_hot_reload_and_uninstall_git_plugin(fake_onebot, tmp_path: Path):
    repo, url = make_git_plugin(tmp_path / "git-src", "1.0")
    config = AppConfig()
    config.onebot.api_base = fake_onebot.api_base
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.listen_port = 0
    config.onebot.access_token = "t"
    config.onebot.request_timeout = 5.0
    config.admin.operators = [10001]
    config.recovery.check_interval_seconds = 3600
    config.plugins.allow_file_git_urls = True
    root = tmp_path / "bot"
    registry = root / "data" / "core" / "plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text('{"version":1,"enabled":[],"external":{}}', encoding="utf-8")
    runtime = BotRuntime(RuntimePaths.at(root), config)
    await runtime.start()
    try:
        # Explicit alias, cloned into root/plugins/remote-demo and enabled.
        result = await runtime.manager.install_git(url, "remote-demo")
        assert result.ok, result.message
        assert (root / "plugins/remote-demo/plugin.py").exists()
        assert "remote-demo" in runtime.manager.active
        assert "remote-demo" in runtime.manager.external
        event = {
            "post_type": "message",
            "message_type": "private",
            "user_id": 20001,
            "message_id": 1,
            "message": "version",
        }
        await runtime.submit_event(event)
        assert fake_onebot.find("send_msg", user_id=20001)[-1]["message"] == "1.0"

        # New upstream commit -> update pulls, hot-reloads code, keeps process alive.
        (repo / "plugin.py").write_text(
            (repo / "plugin.py")
            .read_text(encoding="utf-8")
            .replace('"1.0"', '"2.0"')
            .replace('send("1.0"', 'send("2.0"'),
            encoding="utf-8",
        )
        # The replace above only changed the class version; make the reply explicit too.
        source = (repo / "plugin.py").read_text(encoding="utf-8")
        source = source.replace(
            'await self.ctx.bot.send("1.0", meta)', 'await self.ctx.bot.send("2.0", meta)'
        )
        (repo / "plugin.py").write_text(source, encoding="utf-8")
        git(repo, "add", "plugin.py")
        git(repo, "commit", "-m", "version 2.0")
        fake_onebot.clear()
        result = await runtime.manager.update_git("remote-demo")
        assert result.ok, result.message
        await runtime.submit_event({**event, "message_id": 2})
        assert fake_onebot.find("send_msg", user_id=20001)[-1]["message"] == "2.0"

        # Reject duplicate installs, unknown aliases, and unsafe URLs.
        result = await runtime.manager.install_git(url, "remote-demo")
        assert not result.ok and "已存在" in result.message
        assert not (await runtime.manager.update_git("not-installed")).ok
        config.plugins.allow_file_git_urls = False
        assert not (await runtime.manager.install_git(url, "other")).ok
        assert not (await runtime.manager.install_git("https://example.com/a b", "x")).ok
        assert not (await runtime.manager.install_git("https://example.com/ok", "../escape")).ok
        # Built-ins cannot be uninstalled (none exist yet in this fresh checkout).
        assert not (await runtime.manager.uninstall("not-external")).ok

        result = await runtime.manager.uninstall("remote-demo")
        assert result.ok, result.message
        assert "remote-demo" not in runtime.manager.active
        assert "remote-demo" not in runtime.manager.external
        assert not (root / "plugins/remote-demo").exists()
    finally:
        await runtime.stop()
