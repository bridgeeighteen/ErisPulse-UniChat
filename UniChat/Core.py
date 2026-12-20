"""UniChat 模块入口：生命周期、命令、事件与路由注册。"""

from __future__ import annotations

import time
from typing import Any

from ErisPulse.Core.Bases import BaseModule
from ErisPulse.Core.Event import Event, command, message, notice

from . import __version__
from . import config as config_mod
from . import dashboard
from .authority import Action, Authority
from .compat import ensure_module_reload
from .config import UniChatConfig
from .groups import DIRECTIONS, Group, GroupStore
from .identity import default_resolver
from .relay import EventKind, Relay
from .session import conversation_of
from .transport import Transport

MODULE_NAME = "UniChat"
API_NS = "UniChat"
VERSION = __version__


class Main(BaseModule):
    """网际互通（UniChat）。"""

    ConfigClass = UniChatConfig

    def __init__(self, sdk=None):
        from ErisPulse import sdk as _sdk

        self.sdk = sdk or _sdk
        self.logger = self.sdk.logger.get_child(MODULE_NAME)
        self.store = GroupStore(self.sdk)
        self.identity = default_resolver
        self.transport = Transport(self.sdk, self.logger)
        self.authority = Authority(
            self.sdk,
            self.store,
            self.identity,
            self._cfg,
        )
        self.relay = Relay(
            self.sdk,
            self.logger,
            self._cfg,
            self.identity,
            self.transport,
        )
        self.started_at = time.time()
        # 注意：ModuleManager 在实例化之后才注入 _module_name，此时 self.cfg
        # 会解析到类名 Main。初始化阶段用显式配置段读取，on_load 后再走
        # ConfigClass 的 self.cfg。
        initial = config_mod.live(self.sdk)
        self.relay.reset_msgmap(config_mod.value(initial, "msgmap_size", 200))

    @staticmethod
    def get_load_strategy():
        from ErisPulse.loaders import ModuleLoadStrategy

        # 每条消息都要参与转发，必须立即加载
        return ModuleLoadStrategy(lazy_load=False, priority=50)

    @staticmethod
    def get_meta():
        meta = {
            "name": "UniChat",
            "description": "网际互通，通用的 ErisPulse 适配器消息互联模块",
            "version": VERSION,
            "author": "The Bridge Eighteen Community",
            "homepage": "https://pypi.org/project/ErisPulse-UniChat/",
            "group": "工具",
            "tags": ["relay", "cross-platform", "chat"],
            "services": [
                {
                    "name": "register_identity_resolver",
                    "description": "注册跨平台统一身份解析器",
                }
            ],
            "min_sdk_version": "2.10.0",
        }
        try:
            from ErisPulse.Core.Bases import ModuleMeta

            return ModuleMeta(**meta)
        except Exception:
            return meta

    # ------------------------------------------------------------ 配置
    def _cfg(self) -> Any:
        try:
            return self.cfg
        except Exception:
            return config_mod.live(self.sdk)

    # ------------------------------------------------------------ 生命周期
    async def on_load(self, event: dict):
        self.started_at = time.time()
        # 旧版框架（2.10.0 - 2.10.2）未把 SDK 回绑到 ModuleManager，
        # 会让 sdk.module.reload("UniChat") 恒返回 False。这里做一次性修补。
        ensure_module_reload(self.sdk, self.logger)
        self.store.migrate_indexes()
        self._register_commands()
        self._register_events()
        self._register_routes()
        dashboard.register_view(self)
        cfg = self._cfg()
        self.logger.info(
            "UniChat 已加载（全局开关：%s，互通组：%s）",
            "开" if self.store.global_enabled() else "关",
            len(self.store.gids()),
        )
        self.relay.reset_msgmap(config_mod.value(cfg, "msgmap_size", 200))

    async def on_unload(self, event: dict):
        self.relay.reset_state()
        dashboard.unregister_view(self)
        # 自定义 resolver 由各注册模块的 on_cleanup 负责释放；这里只清
        # 本模块的身份缓存，避免 disable → enable 后丢失其它模块的注册。
        self.identity.clear_cache()
        self.logger.info("UniChat 已卸载")

    def on_config_update(self, old_config, new_config):
        self.relay.reset_msgmap(
            config_mod.value(self._cfg(), "msgmap_size", 200)
        )

    # ------------------------------------------------------------ 注册入口
    def _register_commands(self):
        @command(["unichat", "uc"], help="网际互通（/unichat help 查看用法）")
        async def unichat_command(event: Event):
            try:
                await self._dispatch_command(event)
            except Exception as exc:
                self.logger.error(f"命令执行失败: {exc}", exc_info=True)
                reason = str(exc).strip() or type(exc).__name__
                if len(reason) > 300:
                    reason = reason[:297] + "..."
                await event.reply(f"执行失败：{reason}")

    def _register_events(self):
        @message.on_message(priority=0)
        async def unichat_relay(event: Event):
            try:
                await self.relay.process(event, self.store)
            except Exception as exc:
                self.logger.error(f"转发失败: {exc}", exc_info=True)

        @notice.on_notice()
        async def unichat_notice(event: Event):
            try:
                await self._handle_notice(event)
            except Exception as exc:
                self.logger.error(f"通知处理失败: {exc}", exc_info=True)

        # 兼容旧版云湖适配器：未识别的原始事件（如撤回通知）会以
        # type="unknown" 上报，不会进入 message/notice 总线；这里监听通配
        # 事件，只处理其中的撤回/编辑同步，避免重复处理普通消息。
        adapter_bus = getattr(self.sdk, "adapter", None)
        register = getattr(adapter_bus, "on", None)
        if callable(register):
            try:
                @register("*")
                async def unichat_unhandled_event(raw_event):
                    try:
                        event = (
                            raw_event
                            if hasattr(raw_event, "get_detail_type")
                            else Event(dict(raw_event) if isinstance(raw_event, dict) else raw_event)
                        )
                        event_type = str(event.get("type") or "").lower()
                        if event_type in ("message", "notice", "meta", "request"):
                            return
                        kind = Relay.classify(event)
                        if kind is EventKind.RECALL:
                            await self.relay.sync_recall(event, self.store)
                        elif kind is EventKind.EDIT:
                            await self.relay.sync_edit(event, self.store)
                    except Exception as exc:
                        self.logger.error(
                            f"未分类事件处理失败: {exc}", exc_info=True
                        )
            except Exception as exc:
                self.logger.debug(f"注册通配事件监听失败: {exc}")

    async def _handle_notice(self, event: Event):
        kind = Relay.classify(event)
        if kind is EventKind.RECALL:
            await self.relay.sync_recall(event, self.store)
        elif kind is EventKind.EDIT:
            await self.relay.sync_edit(event, self.store)

    def _register_routes(self):
        routes = (
            ("/api/groups", self._api_groups, ["GET"]),
            ("/api/stats", self._api_stats, ["GET"]),
            ("/api/global", self._api_global, ["POST"]),
            ("/api/group/toggle", self._api_toggle, ["POST"]),
            ("/api/group/approve", self._api_approve, ["POST"]),
            ("/api/group/delete", self._api_delete, ["POST"]),
        )
        for path, handler, methods in routes:
            try:
                self.sdk.router.register_http_route(
                    module_name=API_NS,
                    path=path,
                    handler=handler,
                    methods=methods,
                )
            except Exception as exc:
                self.logger.warning(f"注册路由 {path} 失败: {exc}")

    # HTTP 处理器（薄封装，保证 request 参数被框架识别）
    async def _api_groups(self, request):
        return await dashboard.api_groups(self, request)

    async def _api_stats(self, request):
        return await dashboard.api_stats(self, request)

    async def _api_global(self, request):
        return await dashboard.api_global(self, request)

    async def _api_toggle(self, request):
        return await dashboard.api_toggle(self, request)

    async def _api_approve(self, request):
        return await dashboard.api_approve(self, request)

    async def _api_delete(self, request):
        return await dashboard.api_delete(self, request)

    # ------------------------------------------------------------ 命令分发
    async def _dispatch_command(self, event: Event):
        args = event.get_command_args() or []
        if not args:
            await event.reply(self._help_text())
            return
        sub = str(args[0]).lower()
        rest = args[1:]
        handlers = {
            "create": self._cmd_create,
            "join": self._cmd_join,
            "approve": self._cmd_approve,
            "deny": self._cmd_deny,
            "leave": self._cmd_leave,
            "list": self._cmd_list,
            "info": self._cmd_info,
            "on": self._cmd_on,
            "off": self._cmd_off,
            "direction": self._cmd_direction,
            "rm": self._cmd_rm,
            "delete": self._cmd_rm,
            "global": self._cmd_global,
            "admin": self._cmd_admin,
            "status": self._cmd_status,
            "help": self._cmd_help,
        }
        handler = handlers.get(sub)
        if handler is None:
            await event.reply(f"未知子命令：{sub}\n\n{self._help_text()}")
            return
        await handler(event, rest)

    def _help_text(self) -> str:
        return (
            "欢迎使用网际互通！以下是所有可用的命令：\n"
            "/unichat create <名称>      创建互通组（返回 6 位组号）\n"
            "/unichat join <组号>        申请加入（群主/管理员）\n"
            "/unichat approve <组号> <序号>  审批加入\n"
            "/unichat deny <组号> <序号>     拒绝加入\n"
            "/unichat leave              退出当前组\n"
            "/unichat list               列出互通组\n"
            "/unichat info <组号>        查看组详情\n"
            "/unichat on|off [组号]      组级开关\n"
            "/unichat direction <组号> both|in|out  转发方向\n"
            "/unichat rm <组号>          删除组（创建者/管理员）\n"
            "/unichat global on|off      全局总开关（仅主人）\n"
            "/unichat admin add|del|list 模块管理员（仅主人）\n"
            "/unichat status             运行状态"
        )

    @staticmethod
    def _to_int(value: Any, default: int = 0) -> int:
        try:
            return int(str(value))
        except (TypeError, ValueError):
            return default

    def _format_group(self, group: Group) -> str:
        active = group.active_endpoints
        pending = group.pending_endpoints
        lines = [
            f"组号：{group.gid}（{group.name}）",
            f"开关：{'开' if group.enabled else '关'}"
            f"｜方向：{group.direction}",
            f"成员会话（{len(active)}）：",
        ]
        for endpoint in active:
            lines.append(f"  · {endpoint.label}")
        if pending:
            lines.append(f"待审批（{len(pending)}）：")
            for index, endpoint in enumerate(pending, 1):
                lines.append(f"  {index}. {endpoint.label}")
        return "\n".join(lines)

    # ------------------------------------------------------------ 组命令
    async def _cmd_create(self, event: Event, args):
        conv = conversation_of(event)
        decision = await self.authority.decide(event, Action.CREATE)
        if not decision.allowed:
            await event.reply("权限不足：仅群主 / 管理员或模块管理员可创建互通组")
            return
        if not conv.is_group_like or not conv.target_id:
            await event.reply("仅支持群组 / 频道类会话创建互通组")
            return
        existing = decision.actor.membership
        if existing.gid:
            if existing.pending:
                await event.reply(
                    f"当前会话已有待审批申请（组 {existing.gid}），请先等待审批或退出"
                )
            else:
                await event.reply(
                    f"当前会话已在组 {existing.gid} 中，请先使用 /unichat leave 离开"
                )
            return
        if not args:
            await event.reply("用法：/unichat create <名称>")
            return
        name = " ".join(args)[:32]
        cfg = self._cfg()
        outcome = self.store.create(
            name,
            conv,
            decision.actor.identity,
            config_mod.value(cfg, "max_groups", 20),
        )
        if outcome.status != "created" or outcome.group is None:
            await event.reply(f"创建失败：{outcome.detail or outcome.status}")
            return
        group = outcome.group
        await event.reply(
            f"互通组已创建：{group.gid}（{name}）\n"
            f"目标会话可发送 /unichat join {group.gid} 申请加入"
        )

    async def _cmd_join(self, event: Event, args):
        if not args:
            await event.reply("用法：/unichat join <组号>")
            return
        conv = conversation_of(event)
        decision = await self.authority.decide(event, Action.JOIN)
        if not decision.allowed:
            await event.reply("权限不足：仅群主 / 管理员或模块管理员可申请加入")
            return
        if not conv.is_group_like or not conv.target_id:
            await event.reply("仅支持群组 / 频道类会话加入互通组")
            return

        gid = str(args[0])
        group = self.store.get(gid)
        if not group:
            await event.reply("加入失败：组不存在")
            return
        existing = decision.actor.membership
        if existing.gid and existing.gid != gid:
            await event.reply(
                f"当前会话已在 / 申请互通组 {existing.gid}，请先退出或等待审批"
            )
            return
        if existing.gid == gid:
            if existing.active:
                await event.reply(f"当前会话已在互通组 {gid} 中")
            else:
                await event.reply(
                    f"已提交申请，等待审批。（互通组创建者可以使用 /unichat approve {gid} <序号> 通过申请 ）"
                )
            return

        require_approve = bool(
            config_mod.value(self._cfg(), "require_approve", True)
        )
        outcome = self.store.join(
            gid,
            conv,
            decision.actor.identity,
            require_approve,
        )
        if outcome.status not in ("active", "pending", "already"):
            await event.reply(f"加入失败：{outcome.detail or outcome.status}")
            return
        group = outcome.group
        if outcome.status == "active" and group is not None:
            await event.reply(f"已加入互通组 {group.gid}（{group.name}）")
        elif outcome.status == "pending" and group is not None:
            await event.reply(
                f"已提交申请，等待审批。"
                f"互通组创建者可以使用 /unichat approve {gid} <序号> 通过申请。 "
            )
        elif group is not None:
            await event.reply(f"当前会话已在互通组 {group.gid} 中")

    async def _cmd_approve(self, event: Event, args):
        if len(args) < 2:
            await event.reply("用法：/unichat approve <组号> <序号>")
            return
        gid = str(args[0])
        group = self.store.get(gid)
        if not group:
            await event.reply("组不存在")
            return
        decision = await self.authority.decide(event, Action.APPROVE, group)
        if not decision.allowed:
            await event.reply("权限不足：仅创建者或模块管理员可审批")
            return
        outcome = self.store.approve(gid, self._to_int(args[1]))
        if outcome.status != "active" or outcome.group is None:
            await event.reply(f"审批失败：{outcome.detail or outcome.status}")
            return
        active = len(outcome.group.active_endpoints)
        await event.reply(f"已通过审批，互通组 {gid} 现有 {active} 个活跃会话")

    async def _cmd_deny(self, event: Event, args):
        if len(args) < 2:
            await event.reply("用法：/unichat deny <组号> <序号>")
            return
        gid = str(args[0])
        group = self.store.get(gid)
        if not group:
            await event.reply("组不存在")
            return
        decision = await self.authority.decide(event, Action.DENY, group)
        if not decision.allowed:
            await event.reply("权限不足：仅创建者或模块管理员可审批")
            return
        outcome = self.store.deny(gid, self._to_int(args[1]))
        if outcome.status != "denied":
            await event.reply(f"操作失败：{outcome.detail or outcome.status}")
            return
        await event.reply(f"已拒绝该申请（组 {gid}）")

    async def _cmd_leave(self, event: Event, args):
        decision = await self.authority.decide(event, Action.LEAVE)
        if not decision.allowed:
            await event.reply("权限不足：仅群主 / 管理员或模块管理员可退出")
            return
        conv = conversation_of(event)
        outcome = self.store.leave(conv)
        if outcome.status == "not_found":
            await event.reply("当前会话不在任何互通组中")
            return
        if outcome.status != "left" or outcome.group is None:
            await event.reply(f"退出失败：{outcome.detail or outcome.status}")
            return
        await event.reply(f"已退出互通组 {outcome.group.gid}")

    async def _cmd_list(self, event: Event, args):
        if not self.store.all():
            await event.reply("暂无互通组，可用 /unichat create <名称> 创建")
            return
        decision = await self.authority.decide(event, Action.LIST)
        groups = self.store.visible_for(
            decision.actor.membership,
            see_all=decision.actor.is_module_admin,
        )
        if not groups:
            await event.reply("当前会话未加入任何互通组")
            return
        lines = [f"互通组（{len(groups)}）："]
        for group in groups:
            active = len(group.active_endpoints)
            pending = len(group.pending_endpoints)
            lines.append(
                f"· {group.gid} {group.name}｜{active} 会话"
                f"｜方向 {group.direction}"
                f"｜{'开' if group.enabled else '关'}"
                f"｜待审批 {pending}"
            )
        await event.reply("\n".join(lines))

    async def _cmd_info(self, event: Event, args):
        conv = conversation_of(event)
        if not args:
            gid = self.store.find_by_keys(conv.session_keys)
            group = self.store.get(gid) if gid else None
        else:
            group = self.store.get(str(args[0]))
        if not group:
            await event.reply("未找到组，用法：/unichat info <组号>")
            return
        decision = await self.authority.decide(event, Action.INFO, group)
        if not decision.allowed:
            await event.reply("权限不足：仅组内成员可查看")
            return
        await event.reply(self._format_group(group))

    async def _toggle_group(self, event: Event, args, enabled: bool):
        conv = conversation_of(event)
        gid = str(args[0]) if args else self.store.find_by_keys(conv.session_keys)
        group = self.store.get(gid) if gid else None
        if not group:
            await event.reply("未找到组，用法：/unichat on|off [组号]")
            return
        decision = await self.authority.decide(event, Action.TOGGLE, group)
        if not decision.allowed:
            await event.reply("权限不足：仅创建者、组内管理员或模块管理员可操作")
            return
        outcome = self.store.toggle(gid, enabled)
        if outcome.status != "updated" or outcome.group is None:
            await event.reply(f"操作失败：{outcome.detail or outcome.status}")
            return
        await event.reply(
            f"互通组 {gid} 已{'开启' if outcome.group.enabled else '关闭'}"
        )

    async def _cmd_on(self, event: Event, args):
        await self._toggle_group(event, args, True)

    async def _cmd_off(self, event: Event, args):
        await self._toggle_group(event, args, False)

    async def _cmd_direction(self, event: Event, args):
        if len(args) < 2 or str(args[1]).lower() not in DIRECTIONS:
            await event.reply("用法：/unichat direction <组号> both|in|out")
            return
        gid = str(args[0])
        direction = str(args[1]).lower()
        group = self.store.get(gid)
        if not group:
            await event.reply("组不存在")
            return
        decision = await self.authority.decide(
            event, Action.DIRECTION, group
        )
        if not decision.allowed:
            await event.reply("权限不足：仅创建者、组内管理员或模块管理员可设置方向")
            return
        outcome = self.store.set_direction(gid, direction)
        if outcome.status != "updated" or outcome.group is None:
            await event.reply(f"操作失败：{outcome.detail or outcome.status}")
            return
        tips = {
            "both": "双向转发",
            "in": "只接收（本组消息不外发）",
            "out": "只发送（不接收其他会话消息）",
        }
        await event.reply(
            f"互通组 {gid} 方向已设为 {direction}（{tips[direction]}）"
        )

    async def _cmd_rm(self, event: Event, args):
        if not args:
            await event.reply("用法：/unichat rm <组号>")
            return
        gid = str(args[0])
        group = self.store.get(gid)
        if not group:
            await event.reply("组不存在")
            return
        decision = await self.authority.decide(event, Action.DELETE, group)
        if not decision.allowed:
            await event.reply("权限不足：仅创建者、模块管理员或框架主人可删除")
            return
        outcome = self.store.delete(gid)
        if outcome.status != "deleted":
            await event.reply(f"删除失败：{outcome.detail or outcome.status}")
            return
        self.relay.forget_group(gid)
        await event.reply(f"互通组 {gid} 已删除")

    # ------------------------------------------------------------ 管理命令
    async def _cmd_global(self, event: Event, args):
        decision = await self.authority.decide(event, Action.GLOBAL)
        if not decision.allowed:
            await event.reply("权限不足：仅框架主人可操作全局开关")
            return
        if not args or str(args[0]).lower() not in ("on", "off"):
            await event.reply("用法：/unichat global on|off")
            return
        enabled = str(args[0]).lower() == "on"
        self.store.set_global(enabled)
        await event.reply(f"UniChat 全局开关已{'开启' if enabled else '关闭'}")

    @staticmethod
    def _split_admin_key(raw: str):
        platform, separator, user_id = str(raw).partition(":")
        if separator and platform and user_id:
            return platform, user_id
        return "", ""

    async def _resolve_admin_uid(self, platform: str, user_id: str) -> str:
        if not platform or not user_id:
            return ""
        cfg = self._cfg()
        info = await self.identity.resolve(
            self.sdk,
            platform,
            user_id,
            "",
            bool(config_mod.value(cfg, "use_unibind", True)),
        )
        return info.uid

    async def _cmd_admin(self, event: Event, args):
        decision = await self.authority.decide(event, Action.ADMIN)
        if not decision.allowed:
            await event.reply("权限不足：仅框架主人可管理模块管理员")
            return
        actor = decision.actor
        action = str(args[0]).lower() if args else "list"
        if action == "list":
            admins = self.store.admins()
            await event.reply(
                "模块管理员：\n"
                + ("\n".join(f"· {admin}" for admin in admins) if admins else "（空）")
            )
            return
        if action in ("add", "del", "remove"):
            if len(args) > 1:
                key = str(args[1])
                platform, user_id = self._split_admin_key(key)
                uid = await self._resolve_admin_uid(platform, user_id)
            else:
                key = actor.platform_key
                uid = actor.identity.uid
            if action == "add":
                self.store.add_admin(key, f"uid:{uid}" if uid else "")
                await event.reply(
                    f"已添加模块管理员：{key}"
                    + (f"（统一身份 uid:{uid}）" if uid else "")
                )
            else:
                removed = self.store.remove_admin(key)
                if uid:
                    removed = self.store.remove_admin(f"uid:{uid}") or removed
                await event.reply(
                    f"已移除模块管理员：{key}" if removed else f"未找到管理员：{key}"
                )
            return
        await event.reply("用法：/unichat admin add|del|list [platform:user_id]")

    async def _cmd_status(self, event: Event, args):
        decision = await self.authority.decide(event, Action.STATUS)
        if not decision.allowed:
            await event.reply("权限不足：仅群主/管理员或模块管理员可查看状态")
            return
        cfg = self._cfg()
        stats = self.relay.stats
        uptime = int(time.time() - self.started_at)
        await event.reply(
            "UniChat 运行状态\n"
            f"全局开关：{'开' if self.store.global_enabled() else '关'}"
            f"｜模块开关：{'开' if config_mod.value(cfg, 'enabled', True) else '关'}\n"
            f"互通组：{len(self.store.gids())} 个"
            f"｜限流：{config_mod.value(cfg, 'rate_limit', 30)} 条/分钟\n"
            f"转发：接收 {stats['received']}｜转发 {stats['forwarded']}"
            f"｜失败 {stats['failed']}｜限流丢弃 {stats['dropped']}\n"
            f"同步：撤回 {stats['recall']}｜编辑 {stats['edit']}"
            f"｜消息映射 {self.relay.msgmap.size} 条\n"
            f"运行时长：{uptime // 60} 分钟"
        )

    async def _cmd_help(self, event: Event, args):
        await event.reply(self._help_text())
