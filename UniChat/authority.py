"""UniChat 权限决策。

一个 interface：``Authority.decide(event, action, group) -> Decision``。
实现负责：

- 解析当前 Actor 的 Identity、平台身份键、框架主人、模块管理员、群内角色
  和当前会话的 Membership；
- 按 Action 计算 master / module admin / Group owner / session admin /
  member 三层规则；
- 返回 reason code，用户可见文案由命令层决定。

``MasterAdapter`` 是框架主人判断的 seam：生产使用 ErisPulse master，测试
使用内存 fake。``IdentityResolver`` 已经是现成的深 module，直接复用。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional, Protocol

from . import config as config_mod
from .groups import Group, GroupStore, Membership
from .identity import (
    Identity,
    IdentityResolver,
    default_resolver,
    identity_key,
)
from .session import Conversation, conversation_of

ADMIN_ROLES = ("owner", "admin", "administrator")


class Action(str, Enum):
    """命令层需要判定的一类动作。"""

    CREATE = "create"
    JOIN = "join"
    APPROVE = "approve"
    DENY = "deny"
    LEAVE = "leave"
    LIST = "list"
    INFO = "info"
    TOGGLE = "toggle"
    DIRECTION = "direction"
    DELETE = "delete"
    GLOBAL = "global"
    ADMIN = "admin"
    STATUS = "status"


class MasterAdapter(Protocol):
    """框架主人判断的 seam。"""

    def is_master(self, platform: str, user_id: str) -> bool:
        ...

    def is_master_event(self, event: Any) -> bool:
        ...


class ErisPulseMasterAdapter:
    """生产 adapter：延迟导入 ErisPulse master，避免纯逻辑测试依赖框架。"""

    def is_master(self, platform: str, user_id: str) -> bool:
        try:
            from ErisPulse.Core import master

            return bool(master.is_master(platform, user_id))
        except Exception:
            return False

    def is_master_event(self, event: Any) -> bool:
        try:
            from ErisPulse.Core import master

            return bool(master.is_master(event))
        except Exception:
            return False


@dataclass(frozen=True)
class Actor:
    """一次权限判断中的行动者。"""

    identity: Identity
    conversation: Conversation
    platform: str
    user_id: str
    owner_key: str
    platform_key: str
    is_master: bool
    is_module_admin: bool
    session_role: str
    membership: Membership

    @property
    def is_session_admin(self) -> bool:
        return self.session_role in ADMIN_ROLES


@dataclass(frozen=True)
class Decision:
    allowed: bool
    actor: Actor
    reason: str = ""


class Authority:
    """master / module admin / Group owner / session admin 的统一决策。"""

    def __init__(
        self,
        sdk: Any,
        store: GroupStore,
        identity: Optional[IdentityResolver] = None,
        config_provider: Optional[Callable[[], Any]] = None,
        master: Optional[MasterAdapter] = None,
    ):
        self.sdk = sdk
        self.store = store
        self.identity = identity or default_resolver
        self.config_provider = config_provider or (lambda: None)
        self.master = master or ErisPulseMasterAdapter()

    # ------------------------------------------------------------ Actor
    def _config(self) -> Any:
        try:
            return self.config_provider()
        except Exception:
            return None

    def _master_of(self, event: Any, conversation: Conversation) -> bool:
        try:
            if self.master.is_master(
                conversation.source_platform, conversation.source_user_id
            ):
                return True
        except Exception:
            pass
        try:
            return bool(self.master.is_master_event(event))
        except Exception:
            return False

    @staticmethod
    def _sender_role(event: Any) -> str:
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
            try:
                role = str(event.get("role") or "")
            except Exception:
                role = ""
        return role.lower()

    async def actor(
        self, event: Any, conversation: Optional[Conversation] = None
    ) -> Actor:
        conversation = conversation or conversation_of(event)
        cfg = self._config()
        use_unibind = bool(config_mod.value(cfg, "use_unibind", True))
        try:
            info = await self.identity.resolve(
                self.sdk,
                conversation.source_platform,
                conversation.source_user_id,
                conversation.nickname,
                use_unibind,
            )
        except Exception:
            info = Identity("", conversation.nickname)
        if not info.nickname:
            info = Identity(info.uid, conversation.nickname)

        is_master = self._master_of(event, conversation)
        platform_key = (
            f"{conversation.source_platform}:{conversation.source_user_id}"
        )
        owner_key = identity_key(
            conversation.source_platform,
            conversation.source_user_id,
            info.uid,
        )
        try:
            membership = self.store.membership(conversation)
        except Exception:
            membership = Membership()
        if is_master:
            is_module_admin = True
        else:
            try:
                is_module_admin = self.store.is_admin(platform_key, info.uid)
            except Exception:
                is_module_admin = False

        return Actor(
            identity=info,
            conversation=conversation,
            platform=conversation.source_platform,
            user_id=conversation.source_user_id,
            owner_key=owner_key,
            platform_key=platform_key,
            is_master=is_master,
            is_module_admin=is_module_admin,
            session_role=self._sender_role(event),
            membership=membership,
        )

    # ------------------------------------------------------------ Decision
    async def decide(
        self,
        event: Any,
        action: Action,
        group: Optional[Group] = None,
    ) -> Decision:
        conversation = conversation_of(event)
        actor = await self.actor(event, conversation)
        allowed, reason = self._evaluate(actor, action, group)
        return Decision(allowed=allowed, actor=actor, reason=reason)

    def _evaluate(
        self, actor: Actor, action: Action, group: Optional[Group]
    ) -> tuple[bool, str]:
        member = self._in_group(group, actor)
        owner = self._owns_group(group, actor)

        if action in (Action.GLOBAL, Action.ADMIN):
            if actor.is_master:
                return True, ""
            return False, "not_master"

        if action in (Action.CREATE, Action.JOIN):
            if actor.is_module_admin or actor.is_session_admin:
                return True, ""
            return False, "not_module_admin_or_session_admin"

        if action in (Action.APPROVE, Action.DENY, Action.DELETE):
            if actor.is_module_admin or owner:
                return True, ""
            return False, "not_owner_or_module_admin"

        if action == Action.LEAVE:
            if actor.is_module_admin or actor.is_session_admin:
                return True, ""
            return False, "not_module_admin_or_session_admin"

        if action == Action.LIST:
            return True, ""

        if action == Action.INFO:
            if actor.is_module_admin or member:
                return True, ""
            return False, "not_member"

        if action in (Action.TOGGLE, Action.DIRECTION):
            if (
                actor.is_module_admin
                or owner
                or (actor.is_session_admin and member)
            ):
                return True, ""
            return False, "not_owner_or_group_admin"

        if action == Action.STATUS:
            if actor.is_module_admin or actor.is_session_admin:
                return True, ""
            return False, "not_module_admin_or_session_admin"

        return False, "unknown_action"

    # ------------------------------------------------------------ Rules
    @staticmethod
    def _owns_group(group: Optional[Group], actor: Actor) -> bool:
        if group is None:
            return False
        owner = group.owner
        if owner.key and owner.key == actor.owner_key:
            return True
        if owner.uid and owner.uid == actor.identity.uid:
            return True
        # 创建时尚无统一身份、之后才绑定 UniBind 的用户：owner 里保留了
        # 平台身份，继续匹配它，避免绑定后失去组所有权。
        return bool(
            owner.platform
            and owner.user_id
            and owner.platform == actor.platform
            and owner.user_id == actor.user_id
        )

    @staticmethod
    def _in_group(group: Optional[Group], actor: Actor) -> bool:
        if group is None:
            return False
        endpoint = group.endpoint_for(actor.conversation.session_keys)
        return bool(endpoint and endpoint.is_active)
