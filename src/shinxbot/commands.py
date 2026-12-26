"""Core administrator commands.

Canonical commands are bilingual slash subcommands (``/plugin list`` /
``/插件 列表``).  The legacy ``bot.*`` commands remain available as hidden
compatibility aliases.  Plugin-owned commands are not handled here.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from shinxbot import __version__
from shinxbot.cq import trim
from shinxbot.models import CommandResult, HelpLevel, Message, MsgMeta

if TYPE_CHECKING:
    from shinxbot.runtime import BotRuntime

_PROJECT_URL = "https://github.com/Jayfeather233/shinxbot2-py"


def _is_one_of(token: str, *names: str) -> bool:
    return token.lower() in {name.lower() for name in names}


class CommandRouter:
    def __init__(self, runtime: BotRuntime) -> None:
        self.runtime = runtime
        self.bot = runtime.bot

    # ------------------------------------------------------------ entrypoint
    async def handle(self, message: Message, meta: MsgMeta) -> bool:
        """Return True when a core command consumed the message."""

        original = trim(message.text)
        normalized = original
        at_me = f"[CQ:at,qq={self.bot.qq}]"
        starts_at_me = normalized.startswith(at_me)
        if starts_at_me:
            normalized = trim(normalized[normalized.find("]") + 1 :])
        if normalized.startswith("/") and len(normalized) > 1:
            return await self._handle_slash(normalized[1:], message, meta)
        if normalized.startswith("bot."):
            return await self._handle_legacy(normalized, message, meta, starts_at_me)
        return False

    async def _reply(self, meta: MsgMeta, text: str) -> None:
        await self.bot.send(text, meta)

    # --------------------------------------------------------------- slash
    async def _handle_slash(self, body: str, message: Message, meta: MsgMeta) -> bool:
        body = trim(body)
        if not body:
            return False
        pieces = body.split(None, 1)
        root = pieces[0]
        rest = trim(pieces[1]) if len(pieces) > 1 else ""
        if _is_one_of(root, "help", "帮助", "h", "?"):
            await self._cmd_help(rest, meta)
            return True
        if _is_one_of(root, "admin-help", "adminhelp", "管理帮助", "管理员帮助"):
            await self._cmd_admin_help(meta)
            return True
        if _is_one_of(root, "plugin", "plugins", "插件"):
            await self._cmd_plugin(rest, meta)
            return True
        if _is_one_of(root, "group", "群", "本群"):
            await self._cmd_group(rest, meta, legacy=False)
            return True
        if _is_one_of(root, "backup", "备份"):
            await self._cmd_backup(meta, legacy=False)
            return True
        if _is_one_of(root, "progress", "进度"):
            await self._cmd_progress(meta)
            return True
        if _is_one_of(root, "status", "状态") or (
            _is_one_of(root, "bot", "机器人") and _is_one_of(rest, "status", "状态", "info", "信息")
        ):
            await self._cmd_status(meta)
            return True
        if _is_one_of(root, "on", "开启", "打开"):
            await self._cmd_toggle(meta, enable=True, legacy=False)
            return True
        if _is_one_of(root, "off", "关闭"):
            await self._cmd_toggle(meta, enable=False, legacy=False)
            return True
        if _is_one_of(root, "bot", "机器人"):
            if _is_one_of(rest, "on", "开启", "打开"):
                await self._cmd_toggle(meta, enable=True, legacy=False)
                return True
            if _is_one_of(rest, "off", "关闭"):
                await self._cmd_toggle(meta, enable=False, legacy=False)
                return True
            await self._reply(meta, "用法：/bot on|off|status  ｜  /机器人 开启|关闭|状态")
            return True
        if _is_one_of(root, "admin", "管理员", "op"):
            await self._cmd_admins(rest, meta)
            return True
        return False

    # ----------------------------------------------------------------- help
    async def _level_for(self, meta: MsgMeta) -> HelpLevel:
        if meta.message_type == "private" and self.bot.is_op(meta.user_id):
            return HelpLevel.BOT_ADMIN
        if meta.message_type == "group":
            try:
                if await self.bot.is_group_admin(meta.group_id, meta.user_id):
                    return HelpLevel.GROUP_ADMIN
            except Exception:
                pass
        return HelpLevel.PUBLIC_ONLY

    async def _public_help(self, meta: MsgMeta) -> str:
        level = await self._level_for(meta)
        pieces: list[str] = [f"shinxbot2-py {__version__} 功能帮助", ""]
        for loaded in list(self.runtime.manager.active.values()):
            if meta.message_type == "group" and self.runtime.is_plugin_blocked(
                meta.group_id, loaded.name
            ):
                continue
            try:
                text = await loaded.plugin.help(meta, level)
            except Exception as exc:
                self.runtime.log.warning(f"help of plugin {loaded.name} failed: {exc!r}")
                continue
            if trim(text):
                pieces.append(text + "\n")
        pieces.append(f"项目地址：{_PROJECT_URL}")
        pieces.append("管理命令：/插件、/群、/备份、/开关 等，详见 /管理帮助 或 /help admin")
        return "\n".join(piece.rstrip("\n") for piece in pieces).rstrip("\n")

    async def _cmd_help(self, argument: str, meta: MsgMeta) -> None:
        arg = trim(argument)
        if not arg:
            await self._reply(meta, await self._public_help(meta))
            return
        if _is_one_of(arg, "admin", "管理", "管理员", "op"):
            await self._cmd_admin_help(meta)
            return
        loaded = self.runtime.manager.active.get(arg)
        if loaded is not None:
            level = await self._level_for(meta)
            text = await loaded.plugin.help(meta, level)
            await self._reply(meta, trim(text) or f"插件 {arg} 暂无可用的帮助信息。")
            return
        await self._reply(
            meta, f"未找到帮助条目：{arg}\n使用 /help 查看公开功能，或 /管理帮助 查看管理命令。"
        )

    def _core_admin_lines(self) -> list[str]:
        return [
            "【机器人管理员】以下命令用于机器人全局管理（建议私聊使用；群内请谨慎操作）：",
            "  /help 或 /帮助                 查看公开功能帮助",
            "  /help <插件名>                 查看指定插件的帮助",
            "  /管理帮助 或 /help admin       查看本帮助",
            "  /状态 或 /status               查看运行状态、插件与心跳信息",
            "  /开启 或 /on                   开启消息/事件处理",
            "  /关闭 或 /off                  暂停消息/事件处理（定时器和核心管理命令仍可用）",
            "  /备份 或 /backup               创建 AES-256 加密备份并发送到当前会话",
            "  /进度 或 /progress             查看图片处理等任务的进度条",
            "  /管理员 列表 | 添加 QQ | 移除 QQ  （/admin list|add|remove）管理机器人管理员",
            "",
            "【插件管理】/plugin … 与 /插件 … 等价：",
            "  /plugin list | /插件 列表                 列出已启用、未启用及异常插件",
            "  /plugin info <name> | /插件 信息 <name>     查看插件详情",
            "  /plugin enable <name…> | /插件 启用 <name…>  启用并持久化（可一次多个）",
            "  /plugin disable <name…> | /插件 停用 <name…> 停用并卸载（可一次多个）",
            "  /plugin reload <name|all> | /插件 重载 <名称|all>",
            "      从磁盘重新加载插件代码，旧实例被清理；新版本加载失败时保留旧版本",
            "  /plugin reload-config <name|all> | /插件 重载配置 <名称|all>",
            "      调用插件自身的热重载钩子，重新读取配置/存档（不同于重载代码）",
            "  /plugin install <git-url> [名称] | /插件 安装 <git-url> [名称]",
            "      安装并启用 Python 插件（只接受校验过的 Git 地址，不经过 shell）",
            "  /plugin update <名称|all> | /插件 更新 <名称|all>  拉取外部插件更新并热重载",
            "  /plugin uninstall <名称> | /插件 移除 <名称>       停用并删除 Git 安装的外部插件",
            "",
            "【群管理员】仅在群聊中生效（群主/管理员或机器人管理员可用）：",
            "  /群 状态 | /group status                         查看本群插件策略和生效插件",
            "  /群 屏蔽 <插件…> | /group block <插件…>           黑名单模式，屏蔽指定插件",
            "  /群 解除屏蔽 <插件…> | /group unblock <插件…>     从黑名单移除",
            "  /群 白名单 <插件…> | /group whitelist <插件…>     白名单模式，仅允许指定插件",
            "  /群 移除白名单 <插件…> | /group unwhitelist <插件…> 从白名单移除",
            "  /群 重置 | /group reset                          清空名单并恢复默认黑名单模式",
            "",
            "旧版 bot.* 管理命令仍作为兼容别名可用；/plugin reload 重载代码，/plugin reload-config 重读配置。",
        ]

    async def _cmd_admin_help(self, meta: MsgMeta) -> None:
        if meta.message_type == "private" and self.bot.is_op(meta.user_id):
            lines = [f"shinxbot2-py {__version__} 管理帮助", ""] + self._core_admin_lines()
            extras: list[str] = []
            probe_meta = MsgMeta("group", meta.user_id, max(1, meta.user_id), 0)
            for loaded in list(self.runtime.manager.active.values()):
                try:
                    op_help = trim(await loaded.plugin.help(meta, HelpLevel.BOT_ADMIN))
                    public_help = trim(await loaded.plugin.help(meta, HelpLevel.PUBLIC_ONLY))
                except Exception:
                    continue
                parts: list[str] = []
                if op_help and op_help != public_help:
                    parts.append(op_help)
                try:
                    # Ask for the extra group-admin guidance too, so one
                    # private /管理帮助 really lists every management command.
                    with self.bot.admin_help_probe():
                        group_help = trim(
                            await loaded.plugin.help(probe_meta, HelpLevel.GROUP_ADMIN)
                        )
                except Exception:
                    group_help = ""
                if group_help and group_help != public_help and group_help not in parts:
                    parts.append(group_help)
                if parts:
                    extras.append(f"[{loaded.name}]\n" + "\n".join(parts))
            if extras:
                lines += ["", "【功能插件管理命令】", *extras]
            await self._reply(meta, "\n".join(lines))
            return
        if meta.message_type == "group":
            can_group = self.bot.is_op(meta.user_id)
            if not can_group:
                try:
                    can_group = await self.bot.is_group_admin(meta.group_id, meta.user_id)
                except Exception:
                    can_group = False
            if can_group:
                lines = [
                    f"shinxbot2-py {__version__} 群管理帮助",
                    "",
                    "【核心群管理命令】",
                    "  /群 状态 | /group status                查看本群策略与生效插件",
                    "  /群 屏蔽 <插件…> | /group block <插件…>",
                    "  /群 解除屏蔽 <插件…> | /group unblock <插件…>",
                    "  /群 白名单 <插件…> | /group whitelist <插件…>",
                    "  /群 移除白名单 <插件…> | /group unwhitelist <插件…>",
                    "  /群 重置 | /group reset",
                    "  机器人全局管理帮助请由机器人管理员私聊发送 /管理帮助。",
                ]
                extras = []
                for loaded in list(self.runtime.manager.active.values()):
                    try:
                        group_help = trim(await loaded.plugin.help(meta, HelpLevel.GROUP_ADMIN))
                        public_help = trim(await loaded.plugin.help(meta, HelpLevel.PUBLIC_ONLY))
                    except Exception:
                        continue
                    if group_help and group_help != public_help:
                        extras.append(f"[{loaded.name}]\n{group_help}")
                if extras:
                    lines += ["", "【功能插件管理命令】", *extras]
                await self._reply(meta, "\n".join(lines))
                return
        if meta.message_type == "private":
            await self._reply(
                meta, "仅机器人管理员可查看管理帮助。发送 /开启 前请先在配置中设置管理员。"
            )
        else:
            await self._reply(meta, "仅机器人管理员或本群管理员可查看管理帮助。")

    # --------------------------------------------------------- plugin mgmt
    async def _cmd_plugin(self, rest: str, meta: MsgMeta) -> None:
        if not self.bot.is_op(meta.user_id):
            await self._reply(meta, "权限不足：只有机器人管理员可以使用插件管理命令。")
            return
        pieces = rest.split(None, 1)
        if not pieces:
            await self._reply(
                meta,
                "用法：/plugin list|info|enable|disable|reload|reload-config|install|update|uninstall …",
            )
            return
        action = pieces[0]
        args = trim(pieces[1]) if len(pieces) > 1 else ""
        manager = self.runtime.manager
        if _is_one_of(action, "list", "ls", "列表", "查看"):
            await self._reply(meta, self._render_plugin_list())
            return
        if _is_one_of(action, "info", "show", "信息", "详情"):
            name = args.split()[0] if args else ""
            if not name:
                await self._reply(meta, "用法：/plugin info <插件名>")
                return
            await self._reply(meta, self._render_plugin_info(name))
            return
        if _is_one_of(action, "enable", "load", "on", "启用", "开启", "加载"):
            names = args.split()
            if not names:
                await self._reply(meta, "用法：/plugin enable <插件名> [更多插件名…]")
                return
            results = [await manager.enable(name) for name in names]
            await self._reply(meta, self._render_results(results))
            return
        if _is_one_of(action, "disable", "unload", "off", "停用", "禁用", "关闭"):
            names = args.split()
            if not names:
                await self._reply(meta, "用法：/plugin disable <插件名> [更多插件名…]")
                return
            results = [await manager.disable(name) for name in names]
            await self._reply(meta, self._render_results(results))
            return
        if _is_one_of(action, "reload", "重载", "重启"):
            await self._reload_plugins(args, meta, state_only=False)
            return
        if _is_one_of(
            action, "reload-config", "reload_config", "reloadstate", "重载配置", "重读配置"
        ):
            await self._reload_plugins(args, meta, state_only=True)
            return
        if _is_one_of(action, "install", "add", "安装"):
            parts = args.split()
            if not parts:
                await self._reply(meta, "用法：/plugin install <git-url> [插件名]")
                return
            url = parts[0]
            alias = parts[1] if len(parts) > 1 else None
            result = await manager.install_git(url, alias)
            await self._reply(meta, result.message)
            return
        if _is_one_of(action, "update", "upgrade", "更新"):
            names = args.split()
            if not names:
                await self._reply(meta, "用法：/plugin update <插件名|all>")
                return
            if names == ["all"] or "all" in names:
                names = sorted(manager.external)
                if not names:
                    await self._reply(meta, "没有通过 Git 安装的外部插件。")
                    return
            results = [await manager.update_git(name) for name in names]
            await self._reply(meta, self._render_results(results))
            return
        if _is_one_of(action, "uninstall", "remove", "移除"):
            names = args.split()
            if not names:
                await self._reply(
                    meta, "用法：/plugin uninstall <插件名>（只适用于 Git 安装的外部插件）"
                )
                return
            results = []
            for name in names:
                if name in manager.active or name in manager.enabled:
                    if name in manager.external:
                        results.append(await manager.uninstall(name))
                    else:
                        results.append(
                            CommandResult(False, f"{name} 是内置插件，只能停用，不能移除")
                        )
                else:
                    results.append(await manager.uninstall(name))
            await self._reply(meta, self._render_results(results))
            return
        await self._reply(
            meta, f"未知插件子命令：{action}。使用 /plugin list 或 /管理帮助 查看用法。"
        )

    @staticmethod
    def _render_results(results: list[CommandResult]) -> str:
        return "\n".join(("✅ " if result.ok else "❌ ") + result.message for result in results)

    def _render_plugin_list(self) -> str:
        statuses = self.runtime.manager.list_status()
        active = [item for item in statuses if item.active]
        inactive = [item for item in statuses if not item.active]
        lines = [f"插件总览（已加载 {len(active)}，可用 {len(statuses)}）", "", "已启用并加载："]
        if active:
            for item in active:
                lines.append(f"  ✅ {item.name}  [{item.origin}]")
        else:
            lines.append("  （无）")
        lines += ["", "未加载："]
        if inactive:
            for item in inactive:
                state = "已启用但未加载" if item.enabled else "未启用"
                if not item.available:
                    state = "源文件缺失"
                mark = "⚠️" if item.error else "⬜"
                suffix = f"  ({state})"
                if item.error:
                    suffix += f"  错误：{item.error}"
                lines.append(f"  {mark} {item.name}  [{item.origin}]{suffix}")
        else:
            lines.append("  （无）")
        lines += [
            "",
            "操作：/plugin enable|disable|reload|reload-config|info|install|update|uninstall …",
        ]
        return "\n".join(lines)

    def _render_plugin_info(self, name: str) -> str:
        manager = self.runtime.manager
        manager.refresh_sources()
        status = next((item for item in manager.list_status() if item.name == name), None)
        if status is None:
            return f"未找到插件：{name}"
        lines = [
            f"插件：{name}",
            f"来源：{status.origin}",
            f"可用：{'是' if status.available else '否'}",
        ]
        lines.append(
            f"已启用：{'是' if status.enabled else '否'}    已加载：{'是' if status.active else '否'}"
        )
        loaded = manager.active.get(name)
        if loaded is not None:
            cls = type(loaded.plugin)
            lines.append(
                f"版本：{getattr(cls, 'version', '?')}    类型：{getattr(cls, 'kind', 'function')}"
            )
            description = getattr(cls, "description", "")
            if description:
                lines.append(f"说明：{description}")
            lines.append(f"入口：{loaded.source.entry}")
        if status.error:
            lines.append(f"最近错误：{status.error}")
        return "\n".join(lines)

    async def _reload_plugins(self, args: str, meta: MsgMeta, *, state_only: bool) -> None:
        manager = self.runtime.manager
        names = args.split()
        if not names:
            await self._reply(
                meta,
                "用法：/plugin reload-config <插件名|all>"
                if state_only
                else "用法：/plugin reload <插件名|all>",
            )
            return
        if names == ["all"] or "all" in names:
            names = list(manager.active)
            if not names:
                await self._reply(meta, "当前没有已加载的插件。")
                return
        results = []
        for name in names:
            if state_only:
                results.append(await manager.reload_state(name, meta))
            else:
                results.append(await manager.reload_code(name))
        await self._reply(meta, self._render_results(results))

    # ---------------------------------------------------------- group policy
    async def _cmd_group(
        self,
        rest: str,
        meta: MsgMeta,
        *,
        legacy: bool = False,
        legacy_action: str = "",
        legacy_args: str = "",
    ) -> None:
        if legacy:
            action, args = legacy_action, legacy_args
        else:
            pieces = rest.split(None, 1)
            if not pieces:
                await self._reply(
                    meta,
                    "用法：/群 状态|屏蔽|解除屏蔽|白名单|移除白名单|重置 …（/group status|block|unblock|whitelist|unwhitelist|reset）",
                )
                return
            action = pieces[0]
            args = trim(pieces[1]) if len(pieces) > 1 else ""
        if meta.message_type != "group":
            if legacy:
                return
            await self._reply(meta, "该命令只能在群聊中使用。")
            return
        is_op = self.bot.is_op(meta.user_id)
        allowed = is_op
        if not allowed:
            try:
                allowed = await self.bot.is_group_admin(meta.group_id, meta.user_id)
            except Exception as exc:
                self.runtime.log.warning(f"failed to query group role: {exc}")
                allowed = False
        if not allowed:
            if legacy:
                # Original unauthorised handlers returned into the normal plugin pipeline silently.
                return
            await self._reply(
                meta, "权限不足：只有群主、群管理员或机器人管理员可以管理本群插件策略。"
            )
            return
        policy = self.runtime.policy(meta.group_id)
        if legacy:
            # bot.blockclear has no trailing-space argument
            if legacy_action == "blockclear":
                policy.clear()
                self.runtime.save_policies()
                await self._reply(meta, "已清除屏蔽功能")
                return
            tokens = args.split()
            if legacy_action == "block":
                for token in tokens:
                    policy.add_block(token)
                self.runtime.save_policies()
                await self._reply(meta, "已添加屏蔽功能")
                return
            if legacy_action == "unblock":
                for token in tokens:
                    policy.remove_block(token)
                self.runtime.save_policies()
                await self._reply(meta, "已移除屏蔽功能")
                return
            if legacy_action == "white":
                for token in tokens:
                    policy.add_white(token)
                self.runtime.save_policies()
                await self._reply(meta, "已添加白名单功能")
                return
            if legacy_action == "unwhite":
                for token in tokens:
                    policy.remove_white(token)
                self.runtime.save_policies()
                await self._reply(meta, "已移除白名单功能")
                return
        if _is_one_of(action, "status", "show", "状态", "查看"):
            await self._reply(meta, self._render_group_status(policy))
            return
        if _is_one_of(action, "reset", "clear", "重置", "清空"):
            policy.clear()
            self.runtime.save_policies()
            await self._reply(meta, "已重置本群插件策略：黑名单模式，名单为空。")
            return
        action_map = {
            "block": "block",
            "deny": "block",
            "屏蔽": "block",
            "禁止": "block",
            "unblock": "unblock",
            "解除屏蔽": "unblock",
            "取消屏蔽": "unblock",
            "whitelist": "white",
            "white": "white",
            "白名单": "white",
            "unwhitelist": "unwhite",
            "unwhite": "unwhite",
            "移除白名单": "unwhite",
            "取消白名单": "unwhite",
        }
        normalized_action = action_map.get(action.lower())
        if normalized_action is None:
            await self._reply(
                meta, f"未知群管理子命令：{action}。使用 /群 状态 查看，或 /管理帮助 获取用法。"
            )
            return
        tokens = args.split()
        if not tokens:
            await self._reply(meta, "请提供至少一个插件名，例如：/群 屏蔽 openai fudu")
            return
        known = set(self.runtime.manager.refresh_sources()) | set(self.runtime.manager.active)
        unknown = [token for token in tokens if token not in known]
        if unknown:
            await self._reply(
                meta, "未知插件：" + "、".join(unknown) + "\n可用 /plugin list 查看插件名。"
            )
            return
        if normalized_action == "block":
            for token in tokens:
                policy.add_block(token)
            reply = "已屏蔽插件：" + "、".join(tokens) + "（黑名单模式）"
        elif normalized_action == "unblock":
            for token in tokens:
                policy.remove_block(token)
            reply = "已解除屏蔽：" + "、".join(tokens) + "（黑名单模式）"
        elif normalized_action == "white":
            for token in tokens:
                policy.add_white(token)
            reply = "已加入白名单：" + "、".join(tokens) + "（白名单模式：仅名单内插件生效）"
        else:
            for token in tokens:
                policy.remove_white(token)
            reply = "已移除白名单：" + "、".join(tokens) + "（白名单模式）"
        self.runtime.save_policies()
        await self._reply(meta, reply)

    def _render_group_status(self, policy: Any) -> str:
        mode = (
            "白名单模式（仅白名单内插件生效）"
            if policy.mode == "whitelist"
            else "黑名单模式（屏蔽黑名单内插件）"
        )
        active_names = sorted(self.runtime.manager.active)
        effective = [name for name in active_names if not policy.is_blocked(name)]
        blocked = [name for name in active_names if policy.is_blocked(name)]
        lines = [
            f"本群插件策略：{mode}",
            "黑名单：" + ("、".join(sorted(policy.block)) if policy.block else "（空）"),
            "白名单：" + ("、".join(sorted(policy.white)) if policy.white else "（空）"),
            f"当前生效（{len(effective)}）：" + ("、".join(effective) if effective else "（无）"),
        ]
        if blocked:
            lines.append(f"当前被屏蔽（{len(blocked)}）：" + "、".join(blocked))
        return "\n".join(lines)

    # ------------------------------------------------------- status/toggle/ops
    async def _cmd_toggle(self, meta: MsgMeta, *, enable: bool, legacy: bool) -> None:
        if not self.bot.is_op(meta.user_id):
            if legacy:
                return
            await self._reply(meta, "权限不足：只有机器人管理员可以开启或关闭机器人。")
            return
        self.runtime.bot_enabled = enable
        if legacy:
            await self._reply(meta, f"isopen={1 if enable else 0}")
        else:
            await self._reply(
                meta, "机器人已开启。" if enable else "机器人已关闭（管理员命令仍可用）。"
            )

    async def _cmd_status(self, meta: MsgMeta) -> None:
        if not self.bot.is_op(meta.user_id):
            await self._reply(meta, "权限不足：只有机器人管理员可以查看运行状态。")
            return
        manager = self.runtime.manager
        statuses = manager.list_status()
        loaded = [item.name for item in statuses if item.active]
        failed = [item.name for item in statuses if item.error and item.enabled]
        if self.runtime._last_heartbeat is None:
            heartbeat = "尚未收到"
        else:
            elapsed = asyncio.get_running_loop().time() - self.runtime._last_heartbeat
            limit = self.runtime.config.recovery.timeout_hours * 3600
            if elapsed >= limit or self.runtime._recovering:
                heartbeat = "超时/恢复中"
            else:
                heartbeat = f"正常（{int(elapsed)} 秒前）"
        server = getattr(self.runtime.server, "bound_port", None)
        lines = [
            f"shinxbot2-py {__version__}",
            f"机器人 QQ：{self.bot.qq}",
            f"消息处理：{'开启' if self.runtime.bot_enabled else '关闭'}",
            f"监听端口：{server if server is not None else '-'}",
            f"心跳：{heartbeat}",
            f"已加载插件（{len(loaded)}）：" + ("、".join(loaded) if loaded else "（无）"),
        ]
        if failed:
            lines.append("加载异常：" + "、".join(failed))
        lines.append(
            f"外部插件：{len(manager.external)}    备份：{'开启' if self.runtime.config.backup.enabled else '关闭'}"
        )
        await self._reply(meta, "\n".join(lines))

    async def _cmd_backup(self, meta: MsgMeta, *, legacy: bool) -> None:
        if not self.bot.is_op(meta.user_id):
            await self._reply(meta, "权限不足：只有机器人管理员可以创建备份。")
            return
        if not self.runtime.config.backup.enabled:
            await self._reply(meta, "备份功能已在配置中关闭。")
            return
        try:
            path = await self.runtime.create_backup()
            if meta.message_type == "private":
                await self.bot.send_file_private(meta.user_id, path.resolve())
            else:
                await self.bot.upload_file_to_group(meta.group_id, path.resolve(), "backup")
            if not legacy:
                await self._reply(meta, f"备份已生成：{path.name}（AES-256 加密）")
        except Exception as exc:
            self.runtime.log.error(f"backup failed: {exc!r}")
            await self._reply(meta, f"备份失败：{exc}")

    async def _cmd_progress(self, meta: MsgMeta) -> None:
        await self._reply(meta, self.runtime.progress.describe())

    async def _cmd_admins(self, rest: str, meta: MsgMeta) -> None:
        if not self.bot.is_op(meta.user_id):
            await self._reply(meta, "权限不足：只有机器人管理员可以管理管理员名单。")
            return
        pieces = rest.split(None, 1)
        if not pieces:
            await self._reply(
                meta, "用法：/管理员 列表 | 添加 <QQ> | 移除 <QQ>（/admin list|add|remove <QQ>）"
            )
            return
        action = pieces[0].lower()
        arg = pieces[1].strip() if len(pieces) > 1 else ""
        current = sorted(self.runtime.config.admin.operators)
        if action in {"list", "ls", "列表", "查看"}:
            await self._reply(
                meta,
                "机器人管理员："
                + ("、".join(str(uid) for uid in current) if current else "（无）"),
            )
            return
        if action in {"add", "添加", "新增"}:
            try:
                uid = int(arg.split()[0]) if arg else 0
            except ValueError:
                uid = 0
            if uid <= 0:
                await self._reply(meta, "用法：/管理员 添加 <正整数QQ号>")
                return
            if uid in current:
                await self._reply(meta, f"{uid} 已经是机器人管理员。")
                return
            self.runtime.config.admin.operators = sorted(current + [uid])
            self.runtime.config.save(self.runtime.paths.config_file)
            await self._reply(meta, f"已添加机器人管理员：{uid}")
            return
        if action in {"remove", "del", "delete", "移除", "删除"}:
            try:
                uid = int(arg.split()[0]) if arg else 0
            except ValueError:
                uid = 0
            if uid not in current:
                await self._reply(meta, f"{uid} 不在机器人管理员名单中。")
                return
            if len(current) <= 1:
                await self._reply(meta, "不能移除最后一位机器人管理员。")
                return
            self.runtime.config.admin.operators = [item for item in current if item != uid]
            self.runtime.config.save(self.runtime.paths.config_file)
            await self._reply(meta, f"已移除机器人管理员：{uid}")
            return
        await self._reply(meta, "未知管理员子命令。用法：/管理员 列表 | 添加 <QQ> | 移除 <QQ>")

    # ---------------------------------------------------------- legacy bot.*
    async def _handle_legacy(
        self, normalized: str, message: Message, meta: MsgMeta, starts_at_me: bool
    ) -> bool:
        if normalized == "bot.help":
            await self._reply(meta, await self._public_help(meta))
            return True
        if normalized == "bot.op_help":
            await self._cmd_admin_help(meta)
            return True
        if normalized in {"bot.on", "bot.off"}:
            await self._cmd_toggle(meta, enable=normalized == "bot.on", legacy=True)
            # Unauthorised legacy commands fell through; still report handled=true only when operator.
            return self.bot.is_op(meta.user_id)
        if normalized == "bot.backup":
            await self._cmd_backup(meta, legacy=True)
            return self.bot.is_op(meta.user_id)
        if normalized == "bot.progress":
            await self._cmd_progress(meta)
            return True
        if normalized == "bot.list_module":
            if not self.bot.is_op(meta.user_id):
                return False
            functions = sorted(
                loaded.name
                for loaded in self.runtime.manager.active.values()
                if getattr(type(loaded.plugin), "kind", "function") != "event"
            )
            events = sorted(
                loaded.name
                for loaded in self.runtime.manager.active.values()
                if getattr(type(loaded.plugin), "kind", "function") == "event"
            )
            text = "functions:\n" + "".join(f"  {name}\n" for name in functions)
            text += "events:\n" + "".join(f"  {name}\n" for name in events)
            await self._reply(meta, text.rstrip())
            return True
        if normalized == "bot.list_alias":
            if not self.bot.is_op(meta.user_id):
                return False
            statuses = self.runtime.manager.list_status()
            lines = [f"function aliases({len(statuses)}):"]
            for item in statuses:
                lines.append(f"  {'loaded' if item.active else 'unloaded'}: {item.name}")
            await self._reply(meta, "\n".join(lines))
            return True
        if normalized == "bot.module.list":
            if not self._require_legacy_admin(meta, starts_at_me):
                return False
            await self._reply(meta, self._render_plugin_list())
            return True
        if normalized.startswith("bot.module.clone "):
            if not self._require_legacy_admin(meta, starts_at_me):
                return False
            args = normalized[len("bot.module.clone ") :].strip()
            pieces = args.split(None, 1)
            if len(pieces) < 2 or not pieces[0] or not pieces[1]:
                await self._reply(
                    meta, "命令格式错误，正确格式：bot.module.clone [alias] [git address]"
                )
                return True
            result = await self.runtime.manager.install_git(pieces[1].strip(), pieces[0].strip())
            await self._reply(meta, result.message)
            return True
        if normalized.startswith("bot.module.compile_and_load"):
            if not self._require_legacy_admin(meta, starts_at_me):
                return False
            await self._reply(
                meta,
                "Python 插件无需编译。请使用 /plugin update <名称> 更新，再用 /plugin reload <名称> 热重载。",
            )
            return True
        if normalized == "bot.blockclear" or normalized.startswith(
            ("bot.block ", "bot.unblock ", "bot.white ", "bot.unwhite ")
        ):
            if not (meta.message_type == "group" and starts_at_me):
                return True
            for command in ("block", "unblock", "white", "unwhite"):
                prefix = f"bot.{command} "
                if normalized.startswith(prefix):
                    await self._cmd_group(
                        "",
                        meta,
                        legacy=True,
                        legacy_action=command,
                        legacy_args=normalized[len(prefix) :],
                    )
                    return self.bot.is_op(meta.user_id) or await self.bot.is_group_admin(
                        meta.group_id, meta.user_id
                    )
            if normalized == "bot.blockclear":
                await self._cmd_group("", meta, legacy=True, legacy_action="blockclear")
                return self.bot.is_op(meta.user_id) or await self.bot.is_group_admin(
                    meta.group_id, meta.user_id
                )
        if normalized.startswith("bot.load"):
            if not self.bot.is_op(meta.user_id):
                return False
            await self._legacy_load(normalized, meta)
            return True
        if normalized.startswith("bot.unload"):
            if not self.bot.is_op(meta.user_id):
                return False
            await self._legacy_unload(normalized, meta)
            return True
        if normalized.startswith("bot.reload"):
            if not self.bot.is_op(meta.user_id):
                return False
            await self._legacy_reload(normalized, meta)
            return True
        return False

    def _require_legacy_admin(self, meta: MsgMeta, starts_at_me: bool) -> bool:
        if meta.message_type == "group" and not starts_at_me:
            return False
        return self.bot.is_op(meta.user_id)

    async def _legacy_load(self, normalized: str, meta: MsgMeta) -> None:
        pieces = normalized[len("bot.load") :].split()
        if len(pieces) < 2 or pieces[0] not in {"function", "event"}:
            await self._reply(meta, "useage: bot.load [function|event] name")
            return
        names = pieces[1:]
        manager = self.runtime.manager
        manager.refresh_sources()
        expected_kind = pieces[0]
        lines = []
        for name in names:
            if name not in manager.sources or manager.kind_of(name) != expected_kind:
                lines.append(f"load {name} failed: module not found (use bot.list_alias)")
                continue
            if name in manager.active:
                result = await manager.reload_code(name)
                lines.append(f"reload {name}" if result.ok else f"load {name} failed")
            else:
                result = await manager.enable(name)
                lines.append(f"load {name}" if result.ok else f"load {name} failed")
        await self._reply(meta, "\n".join(lines))

    async def _legacy_unload(self, normalized: str, meta: MsgMeta) -> None:
        pieces = normalized[len("bot.unload") :].split()
        if len(pieces) < 2 or pieces[0] not in {"function", "event"}:
            await self._reply(meta, "useage: bot.unload [function|event] name")
            return
        manager = self.runtime.manager
        expected_kind = pieces[0]
        lines = []
        for name in pieces[1:]:
            actual_kind = manager.kind_of(name)
            was_active = name in manager.active
            if actual_kind == expected_kind:
                await manager.disable(name)
            if was_active and actual_kind == expected_kind:
                lines.append(f"unload {name}")
            else:
                lines.append(f"{name} not found (removed from module_load if existed)")
        await self._reply(meta, "\n".join(lines))

    async def _legacy_reload(self, normalized: str, meta: MsgMeta) -> None:
        pieces = normalized[len("bot.reload") :].split()
        if not pieces or pieces[0] != "function":
            await self._reply(meta, "useage: bot.reload function [name|all]")
            return
        manager = self.runtime.manager
        functions = [
            loaded
            for loaded in manager.active.values()
            if getattr(type(loaded.plugin), "kind", "function") != "event"
        ]
        if not functions:
            await self._reply(meta, "No loaded functions.")
            return
        names = pieces[1:]
        targets = functions if not names or names == ["all"] else names
        lines = []
        for target in targets:
            if isinstance(target, str):
                loaded = manager.active.get(target)
                if loaded is None or getattr(type(loaded.plugin), "kind", "function") == "event":
                    lines.append(f"reload {target} failed: not loaded")
                    continue
                alias = target
            else:
                loaded = target
                alias = loaded.name
            ok = False
            try:
                ok = bool(await loaded.plugin.reload_state(meta))
            except Exception:
                ok = False
            if ok:
                lines.append(f"reload {alias} ok")
            else:
                lines.append(f"reload {alias} skipped (stateless or unsupported)")
        await self._reply(meta, "\n".join(lines))


__all__ = ["CommandRouter"]
