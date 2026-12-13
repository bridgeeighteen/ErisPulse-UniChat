"""UniChat 模块入口：生命周期、命令、事件、权限与路由注册。"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from ErisPulse.Core.Bases import BaseModule
from ErisPulse.Core.Event import Event, command, message, notice

from . import config as config_mod
from . import dashboard
from .compat import ensure_module_reload
from .config import UniChatConfig
from .groups import DIRECTIONS, GroupStore
from .identity import default_resolver, identity_key
from .relay import Relay
from .session import SOURCE_KINDS, conversation_of
from .transport import Transport

MODULE_NAME = "UniChat"
API_NS = "UniChat"
VERSION = "0.9.0"


class Main(BaseModule):
    """跨平台会话互通（UniChat）。"""

    ConfigClass = UniChatConfig

    def __init__(self, sdk=None):
        from ErisPulse import sdk as _sdk

        self.sdk = sdk or _sdk
        self.logger = self.sdk.logger.get_child(MODULE_NAME)
        self.store = GroupStore(self.sdk)
        self.identity = default_resolver
        self.transport = Transport(self.sdk, self.logger)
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
            "description": "通用的 ErisPulse 适配器消息互联模块",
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
        @command(["unichat", "uc"], help="跨平台会话互通（/unichat help 查看用法）")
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

    async def _handle_notice(self, event: Event):
        if Relay.is_recall_event(event):
            await self.relay.sync_recall(event, self.store)
            return
        detail = str(event.get_detail_type() or "").lower()
        raw_type = str(event.get_raw_type() or "").lower()
        sub_type = str(event.get("sub_type") or "").lower()
        text = f"{detail} {raw_type} {sub_type}"
        if any(word in text for word in ("edit", "update", "edited")):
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

    # ------------------------------------------------------------ 权限
    def _is_master(self, event: Event) -> bool:
        from ErisPulse.Core import master

        conv = conversation_of(event)
        try:
            if master.is_master(conv.source_platform, conv.source_user_id):
                return True
        except Exception:
            pass
        try:
            return bool(master.is_master(event))
        except Exception:
            return False

    async def _identity(self, event: Event) -> Dict[str, str]:
        conv = conversation_of(event)
        cfg = self._cfg()
        info = await self.identity.resolve(
            self.sdk,
            conv.source_platform,
            conv.source_user_id,
            conv.nickname,
            bool(config_mod.value(cfg, "use_unibind", True)),
        )
        return {
            "platform": conv.source_platform,
            "user_id": conv.source_user_id,
            "uid": info.uid,
            "nickname": info.nickname or conv.nickname,
            "key": identity_key(conv.source_platform, conv.source_user_id, info.uid),
        }

    def _is_module_admin(
        self, event: Event, identity: Optional[Dict[str, str]] = None
    ) -> bool:
        if self._is_master(event):
            return True
        if identity:
            key = f"{identity.get('platform')}:{identity.get('user_id')}"
            uid = identity.get("uid", "")
        else:
            conv = conversation_of(event)
            key = f"{conv.source_platform}:{conv.source_user_id}"
            uid = ""
        return self.store.is_admin(key, uid)

    @staticmethod
    def _sender_role(event: Event) -> str:
        role = ""
        try:
            role = str(event.get_sender_role() or "")
        except Exception:
            role = ""
        if not role:
            try:
                sender = event.get("sender") or {}
                if isinstance(sender, dict):
                    role = str(sender.get("role") or "")
            except Exception:
                role = ""
        if not role:
            role = str(event.get("role") or "")
        return role.lower()

    def _is_session_admin(self, event: Event) -> bool:
        return self._sender_role(event) in ("owner", "admin", "administrator")

    @staticmethod
    def _owns_group(group: Dict[str, Any], identity: Dict[str, str]) -> bool:
        owner = group.get("owner") or {}
        if not isinstance(owner, dict):
            return False
        if owner.get("key") and owner["key"] == identity.get("key"):
            return True
        if owner.get("uid") and owner.get("uid") == identity.get("uid"):
            return True
        # 创建时尚无统一身份、之后才绑定 UniBind 的用户：owner 里保留了
        # 平台身份，继续匹配它，避免绑定后失去组所有权。
        return bool(
            owner.get("platform")
            and owner.get("user_id")
            and owner.get("platform") == identity.get("platform")
            and owner.get("user_id") == identity.get("user_id")
        )

    def _in_group(self, group: Dict[str, Any], keys) -> bool:
        return self.store.is_member(group, keys)

    @staticmethod
    def _endpoint_of(event: Event) -> Dict[str, Any]:
        conv = conversation_of(event)
        return {
            "session": conv.stable_key,
            "session_keys": list(conv.session_keys),
            "platform": conv.source_platform,
            "display_platform": conv.display_platform,
            "detail_type": conv.send_type or conv.receive_type,
            "receive_type": conv.receive_type,
            "target_id": conv.target_id,
            "account_id": conv.account_id,
            "label": f"{conv.source_platform}:{conv.target_id}",
            "direction": "",
        }

    def _session_group(self, event: Event) -> Optional[Dict[str, Any]]:
        conv = conversation_of(event)
        gid = self.store.find_by_keys(conv.session_keys)
        return self.store.get(gid) if gid else None

    def _membership(self, event: Event):
        conv = conversation_of(event)
        return self.store.membership(conv.session_keys)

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
            "UniChat 跨平台会话互通\n"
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

    def _format_group(self, group: Dict[str, Any]) -> str:
        endpoints = group.get("endpoints", [])
        active = [ep for ep in endpoints if ep.get("status") == "active"]
        pending = [ep for ep in endpoints if ep.get("status") == "pending"]
        lines = [
            f"组号：{group.get('gid')}（{group.get('name')}）",
            f"开关：{'开' if group.get('enabled', True) else '关'}"
            f"｜方向：{group.get('direction', 'both')}",
            f"成员会话（{len(active)}）：",
        ]
        for endpoint in active:
            lines.append(f"  · {endpoint.get('label')}")
        if pending:
            lines.append(f"待审批（{len(pending)}）：")
            for index, endpoint in enumerate(pending, 1):
                lines.append(f"  {index}. {endpoint.get('label')}")
        return "\n".join(lines)

    # ------------------------------------------------------------ 组命令
    async def _cmd_create(self, event: Event, args):
        conv = conversation_of(event)
        identity = await self._identity(event)
        if not (
            self._is_module_admin(event, identity) or self._is_session_admin(event)
        ):
            await event.reply("权限不足：仅群主/管理员或模块管理员可创建互通组")
            return
        if not conv.is_group_like or not conv.target_id:
            await event.reply("仅支持群组/频道类会话创建互通组")
            return
        existing_gid, _, _, status = self._membership(event)
        if existing_gid:
            if status == "pending":
                await event.reply(
                    f"当前会话已有待审批申请（组 {existing_gid}），请先等待审批或退出"
                )
            else:
                await event.reply(
                    f"当前会话已在组 {existing_gid} 中，请先 /unichat leave"
                )
            return
        if not args:
            await event.reply("用法：/unichat create <名称>")
            return
        name = " ".join(args)[:32]
        cfg = self._cfg()
        group, error = self.store.create(
            name,
            self._endpoint_of(event),
            identity,
            config_mod.value(cfg, "max_groups", 20),
        )
        if not group:
            await event.reply(f"创建失败：{error}")
            return
        await event.reply(
            f"互通组已创建：{group['gid']}（{name}）\n"
            f"其他会话可发送 /unichat join {group['gid']} 申请加入"
        )

    async def _cmd_join(self, event: Event, args):
        if not args:
            await event.reply("用法：/unichat join <组号>")
            return
        conv = conversation_of(event)
        identity = await self._identity(event)
        if not (
            self._is_module_admin(event, identity) or self._is_session_admin(event)
        ):
            await event.reply("权限不足：仅群主/管理员或模块管理员可申请加入")
            return
        if not conv.is_group_like or not conv.target_id:
            await event.reply("仅支持群组/频道类会话加入互通组")
            return

        gid = str(args[0])
        group = self.store.get(gid)
        if not group:
            await event.reply("加入失败：组不存在")
            return
        existing_gid, _, _, status = self._membership(event)
        if existing_gid and existing_gid != gid:
            await event.reply(
                f"当前会话已在/申请互通组 {existing_gid}，请先退出或等待审批"
            )
            return
        if existing_gid == gid:
            if status == "active":
                await event.reply(f"当前会话已在互通组 {gid} 中")
            else:
                await event.reply(
                    f"已提交申请，等待创建者审批：/unichat approve {gid} <序号>"
                )
            return

        require_approve = bool(
            config_mod.value(self._cfg(), "require_approve", True)
        )
        group, status = self.store.join(
            gid, self._endpoint_of(event), identity, require_approve
        )
        if group is None:
            await event.reply(f"加入失败：{status}")
            return
        if status == "active":
            await event.reply(f"已加入互通组 {group['gid']}（{group['name']}）")
        elif status == "pending":
            await event.reply(
                f"已提交申请，等待创建者审批：/unichat approve {group['gid']} <序号>"
            )
        else:
            await event.reply(f"当前会话已在互通组 {group['gid']} 中")

    async def _cmd_approve(self, event: Event, args):
        if len(args) < 2:
            await event.reply("用法：/unichat approve <组号> <序号>")
            return
        gid = str(args[0])
        group = self.store.get(gid)
        if not group:
            await event.reply("组不存在")
            return
        identity = await self._identity(event)
        if not (
            self._is_module_admin(event, identity)
            or self._owns_group(group, identity)
        ):
            await event.reply("权限不足：仅创建者或模块管理员可审批")
            return
        group, error = self.store.approve(gid, self._to_int(args[1]))
        if not group:
            await event.reply(f"审批失败：{error}")
            return
        active = len(
            [
                endpoint
                for endpoint in group.get("endpoints", [])
                if endpoint.get("status") == "active"
            ]
        )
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
        identity = await self._identity(event)
        if not (
            self._is_module_admin(event, identity)
            or self._owns_group(group, identity)
        ):
            await event.reply("权限不足：仅创建者或模块管理员可审批")
            return
        group, error = self.store.deny(gid, self._to_int(args[1]))
        if not group:
            await event.reply(f"操作失败：{error}")
            return
        await event.reply(f"已拒绝该申请（组 {gid}）")

    async def _cmd_leave(self, event: Event, args):
        identity = await self._identity(event)
        if not (
            self._is_session_admin(event)
            or self._is_module_admin(event, identity)
        ):
            await event.reply("权限不足：仅群主/管理员或模块管理员可退出")
            return
        conv = conversation_of(event)
        gid = self.store.leave(conv.session_keys)
        if not gid:
            await event.reply("当前会话不在任何互通组中")
            return
        await event.reply(f"已退出互通组 {gid}")

    async def _cmd_list(self, event: Event, args):
        groups = self.store.all()
        if not groups:
            await event.reply("暂无互通组，可用 /unichat create <名称> 创建")
            return
        conv = conversation_of(event)
        identity = await self._identity(event)
        if not self._is_module_admin(event, identity):
            groups = [
                group
                for group in groups
                if self.store.is_member(group, conv.session_keys)
            ]
            if not groups:
                await event.reply("当前会话未加入任何互通组")
                return
        lines = [f"互通组（{len(groups)}）："]
        for group in groups:
            endpoints = group.get("endpoints", [])
            active = len(
                [ep for ep in endpoints if ep.get("status") == "active"]
            )
            pending = len(
                [ep for ep in endpoints if ep.get("status") == "pending"]
            )
            lines.append(
                f"· {group.get('gid')} {group.get('name')}｜{active} 会话"
                f"｜方向 {group.get('direction', 'both')}"
                f"｜{'开' if group.get('enabled', True) else '关'}"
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
        identity = await self._identity(event)
        if not (
            self._is_module_admin(event, identity)
            or self._in_group(group, conv.session_keys)
        ):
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
        identity = await self._identity(event)
        allowed = (
            self._is_module_admin(event, identity)
            or self._owns_group(group, identity)
            or (
                self._is_session_admin(event)
                and self._in_group(group, conv.session_keys)
            )
        )
        if not allowed:
            await event.reply("权限不足：仅创建者、组内管理员或模块管理员可操作")
            return
        group = self.store.toggle(gid, enabled)
        await event.reply(
            f"互通组 {gid} 已{'开启' if group.get('enabled') else '关闭'}"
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
        conv = conversation_of(event)
        identity = await self._identity(event)
        allowed = (
            self._is_module_admin(event, identity)
            or self._owns_group(group, identity)
            or (
                self._is_session_admin(event)
                and self._in_group(group, conv.session_keys)
            )
        )
        if not allowed:
            await event.reply("权限不足：仅创建者、组内管理员或模块管理员可设置方向")
            return
        group = self.store.set_direction(gid, direction)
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
        identity = await self._identity(event)
        if not (
            self._is_master(event)
            or self._is_module_admin(event, identity)
            or self._owns_group(group, identity)
        ):
            await event.reply("权限不足：仅创建者、模块管理员或框架主人可删除")
            return
        if not self.store.delete(gid):
            await event.reply("删除失败，请查看日志")
            return
        self.relay.forget_group(gid)
        await event.reply(f"互通组 {gid} 已删除")

    # ------------------------------------------------------------ 管理命令
    async def _cmd_global(self, event: Event, args):
        if not self._is_master(event):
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
        if not self._is_master(event):
            await event.reply("权限不足：仅框架主人可管理模块管理员")
            return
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
                identity = await self._identity(event)
                key = f"{identity['platform']}:{identity['user_id']}"
                uid = identity.get("uid", "")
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
        identity = await self._identity(event)
        if not (
            self._is_module_admin(event, identity)
            or self._is_session_admin(event)
        ):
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
