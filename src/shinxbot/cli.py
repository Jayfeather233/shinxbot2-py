"""Command line entry point: ``shinxbot run|init|migrate|version``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from typing import Any

from shinxbot import __version__
from shinxbot.config import AppConfig, init_config, load_config
from shinxbot.errors import ConfigError, MigrationError
from shinxbot.migration import migrate_from_backup, migrate_from_directory
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime


def _paths(args: argparse.Namespace) -> RuntimePaths:
    return RuntimePaths.at(getattr(args, "root", None))


def _cmd_init(args: argparse.Namespace) -> int:
    paths = _paths(args)
    config = AppConfig()
    if args.api_base:
        config.onebot.api_base = args.api_base
    if args.listen_port is not None:
        config.onebot.listen_port = args.listen_port
    if args.token is not None:
        config.onebot.access_token = args.token
    if args.operators:
        config.admin.operators = [int(item) for item in args.operators]
    if args.timezone:
        config.bot.timezone = args.timezone
    paths.ensure_runtime_dirs()
    created = init_config(paths, config, force=args.force)
    if created:
        print(f"已写入配置：{paths.config_file}")
        print("请填写 onebot 端口/Token 与 admin.operators，然后运行 `shinxbot run`。")
    else:
        print(f"配置已存在，未覆盖：{paths.config_file}（如需重写请加 --force）")
    return 0


async def _serve(paths: RuntimePaths) -> int:
    config = load_config(paths)
    runtime = BotRuntime(paths, config)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[int] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    started = False
    start_task = asyncio.create_task(runtime.start(), name="shinxbot-startup")
    stop_waiter = asyncio.create_task(stop_event.wait(), name="shinxbot-stop-waiter")
    try:
        done, _ = await asyncio.wait({start_task, stop_waiter}, return_when=asyncio.FIRST_COMPLETED)
        if start_task in done:
            await start_task
            started = True
            if not stop_waiter.done():
                await stop_event.wait()
        else:
            # SIGINT/SIGTERM arrived while login polling was still retrying.
            start_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await start_task
    except asyncio.CancelledError:
        start_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await start_task
    finally:
        stop_waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_waiter
        if started:
            await runtime.stop()
        elif runtime._worker_task is not None or runtime.server is not None:
            with contextlib.suppress(Exception):
                await runtime.stop()
        for sig in installed:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    paths = _paths(args)
    paths.ensure_runtime_dirs()
    if not paths.config_file.exists():
        init_config(paths)
        print(f"首次运行：已生成默认配置 {paths.config_file}")
        print("请设置 OneBot API/监听端口、Token 与 admin.operators 后重新运行。")
        if not args.allow_default_config:
            return 2
    try:
        return asyncio.run(_serve(paths))
    except KeyboardInterrupt:
        return 130
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1


def _cmd_migrate(args: argparse.Namespace) -> int:
    paths = _paths(args)
    kwargs: dict[str, Any] = {
        "overwrite": args.overwrite,
        "copy_resources": not args.no_resources,
        "dry_run": args.dry_run,
    }
    try:
        if args.legacy and args.backup:
            raise MigrationError("--legacy 与 --backup 只能二选一")
        if args.legacy:
            report = migrate_from_directory(args.legacy, paths, **kwargs)
        elif args.backup:
            report = migrate_from_backup(args.backup, args.password or "", paths, **kwargs)
        else:
            raise MigrationError("请提供 --legacy <旧版目录> 或 --backup <备份.zip>")
    except MigrationError as exc:
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    print(report.summary())
    if report.dry_run:
        print("这是演练模式，没有写入任何文件。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shinxbot", description="shinxbot2-py — async QQ bot framework"
    )
    parser.add_argument("--version", action="version", version=f"shinxbot2-py {__version__}")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="启动机器人")
    run.add_argument("--root", help="部署根目录（默认当前目录）")
    run.add_argument("--allow-default-config", action="store_true", help=argparse.SUPPRESS)
    run.set_defaults(func=_cmd_run)

    init = sub.add_parser("init", help="生成 config/shinxbot.toml")
    init.add_argument("--root", help="部署根目录（默认当前目录）")
    init.add_argument("--force", action="store_true")
    init.add_argument("--api-base")
    init.add_argument("--listen-port", type=int)
    init.add_argument("--token")
    init.add_argument("--operators", nargs="*", help="机器人管理员 QQ 号列表")
    init.add_argument("--timezone", help="IANA 时区，例如 Asia/Shanghai")
    init.set_defaults(func=_cmd_init)

    migrate = sub.add_parser("migrate", help="从旧版目录或加密备份导入配置/存档/资源")
    migrate.add_argument("--root", help="新项目根目录（默认当前目录）")
    migrate.add_argument("--legacy", help="旧版运行目录（包含 config/ 和 resource/）")
    migrate.add_argument("--backup", help="旧版生成的 AES-256 备份 zip")
    migrate.add_argument("--password", help="备份密码")
    migrate.add_argument("--overwrite", action="store_true", help="覆盖目标已有的配置/文件")
    migrate.add_argument("--no-resources", action="store_true", help="不复制 resource/")
    migrate.add_argument("--dry-run", action="store_true", help="只报告，不写入")
    migrate.set_defaults(func=_cmd_migrate)

    version = sub.add_parser("version", help="显示版本")
    version.set_defaults(func=lambda _args: print(f"shinxbot2-py {__version__}") or 0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # `shinxbot` with no subcommand means run, like the C++ executable.
        args = parser.parse_args(["run", *(argv if argv is not None else sys.argv[1:])])
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2


__all__ = ["build_parser", "main"]
