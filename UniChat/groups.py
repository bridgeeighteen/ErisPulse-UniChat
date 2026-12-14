"""UniChat 互通组数据层。

存储布局（``sdk.storage``）不变：

- ``unichat:groups:<组号>``：单个组（成员端点、方向、开关）
- ``unichat:index:groups``：组号列表
- ``unichat:index:session``：会话键 -> 组号（O(1) 命中）
- ``unichat:global``：全局总开关
- ``unichat:admins``：模块管理员身份键列表

对外接口以 ``Conversation`` / ``Identity`` 和 ``Group`` / ``Endpoint``
记录为中心；JSON 字典只在 storage seam 出现。索引一致性、唯一归属、
审批状态和事务全部收在本模块内。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .identity import Identity, identity_key
from .session import Conversation, endpoint_keys

GROUP_KEY = "unichat:groups:{gid}"
INDEX_GROUPS = "unichat:index:groups"
INDEX_SESSION = "unichat:index:session"
KEY_GLOBAL = "unichat:global"
KEY_ADMINS = "unichat:admins"

DIRECTIONS = ("both", "in", "out")

_UNSET = object()


class IndexConflict(RuntimeError):
    """会话索引被其它互通组占用，携带可展示给用户的冲突明细。"""

    def __init__(self, gid: str, conflicts: Dict[str, str], message: str):
        self.gid = str(gid)
        self.conflicts = dict(conflicts)
        super().__init__(message)


@dataclass(frozen=True)
class Owner:
    """Group 创建者 / Endpoint 申请者的身份快照。"""

    key: str = ""
    uid: str = ""
    platform: str = ""
    user_id: str = ""
    nickname: str = ""

    @classmethod
    def from_dict(cls, data: Any) -> "Owner":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            key=str(data.get("key") or ""),
            uid=str(data.get("uid") or ""),
            platform=str(data.get("platform") or ""),
            user_id=str(data.get("user_id") or ""),
            nickname=str(data.get("nickname") or ""),
        )

    @classmethod
    def from_identity(
        cls, conversation: Conversation, identity: Identity
    ) -> "Owner":
        return cls(
            key=identity_key(
                conversation.source_platform,
                conversation.source_user_id,
                identity.uid,
            ),
            uid=str(identity.uid or ""),
            platform=conversation.source_platform,
            user_id=conversation.source_user_id,
            nickname=str(identity.nickname or conversation.nickname or ""),
        )

    def to_dict(self) -> Dict[str, str]:
        return {
            "key": self.key,
            "uid": self.uid,
            "platform": self.platform,
            "user_id": self.user_id,
            "nickname": self.nickname,
        }


@dataclass(frozen=True)
class Endpoint:
    """互通组中的一个成员会话。"""

    stable_key: str
    session_keys: Tuple[str, ...]
    platform: str
    display_platform: str
    detail_type: str
    receive_type: str
    target_id: str
    account_id: str
    label: str
    direction: str
    status: str
    added_at: int = 0
    by: Owner = field(default_factory=Owner)

    @classmethod
    def from_conversation(
        cls,
        conversation: Conversation,
        identity: Identity,
        status: str,
        direction: str = "",
    ) -> "Endpoint":
        return cls(
            stable_key=conversation.stable_key,
            session_keys=tuple(conversation.session_keys),
            platform=conversation.source_platform,
            display_platform=conversation.display_platform,
            detail_type=conversation.send_type or conversation.receive_type,
            receive_type=conversation.receive_type,
            target_id=conversation.target_id,
            account_id=conversation.account_id,
            label=f"{conversation.source_platform}:{conversation.target_id}",
            direction=direction,
            status=status,
            added_at=int(time.time()),
            by=Owner.from_identity(conversation, identity),
        )

    @classmethod
    def from_dict(cls, data: Any) -> "Endpoint":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            data = {}
        platform = str(data.get("platform") or "")
        target_id = str(data.get("target_id") or "")
        stable = (
            f"{platform}:{target_id}"
            if platform and target_id
            else str(data.get("session") or "")
        )
        return cls(
            stable_key=stable,
            session_keys=tuple(endpoint_keys(data)),
            platform=platform,
            display_platform=str(data.get("display_platform") or platform),
            detail_type=str(data.get("detail_type") or "group"),
            receive_type=str(
                data.get("receive_type") or data.get("detail_type") or ""
            ),
            target_id=target_id,
            account_id=str(data.get("account_id") or ""),
            label=str(
                data.get("label")
                or (f"{platform}:{target_id}" if platform and target_id else "")
            ),
            direction=str(data.get("direction") or ""),
            status=str(data.get("status") or "active"),
            added_at=int(data.get("added_at") or 0),
            by=Owner.from_dict(data.get("by")),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session": self.stable_key,
            "session_keys": list(self.session_keys),
            "platform": self.platform,
            "display_platform": self.display_platform,
            "detail_type": self.detail_type,
            "receive_type": self.receive_type,
            "target_id": self.target_id,
            "account_id": self.account_id,
            "label": self.label,
            "direction": self.direction,
            "status": self.status,
            "added_at": self.added_at,
            "by": self.by.to_dict(),
        }

    def matches(self, keys: Iterable[str]) -> bool:
        wanted = {str(key) for key in keys if key}
        return bool(wanted.intersection(self.session_keys))

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    @property
    def is_pending(self) -> bool:
        return self.status == "pending"


@dataclass(frozen=True)
class Group:
    """一个互通组及其全部 Endpoint。"""

    gid: str
    name: str
    owner: Owner
    created_at: int
    enabled: bool
    direction: str
    endpoints: Tuple[Endpoint, ...]

    @classmethod
    def from_dict(cls, data: Any) -> "Group":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            raise ValueError("group must be a dict")
        endpoints = tuple(
            item if isinstance(item, Endpoint) else Endpoint.from_dict(item)
            for item in (data.get("endpoints") or [])
            if isinstance(item, (dict, Endpoint))
        )
        gid = str(data.get("gid") or "")
        return cls(
            gid=gid,
            name=str(data.get("name") or gid),
            owner=Owner.from_dict(data.get("owner")),
            created_at=int(data.get("created_at") or 0),
            enabled=bool(data.get("enabled", True)),
            direction=str(data.get("direction") or "both"),
            endpoints=endpoints,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gid": self.gid,
            "name": self.name,
            "owner": self.owner.to_dict(),
            "created_at": self.created_at,
            "enabled": self.enabled,
            "direction": self.direction,
            "endpoints": [endpoint.to_dict() for endpoint in self.endpoints],
        }

    @property
    def active_endpoints(self) -> Tuple[Endpoint, ...]:
        return tuple(endpoint for endpoint in self.endpoints if endpoint.is_active)

    @property
    def pending_endpoints(self) -> Tuple[Endpoint, ...]:
        return tuple(endpoint for endpoint in self.endpoints if endpoint.is_pending)

    def endpoint_for(self, keys: Iterable[str]) -> Optional[Endpoint]:
        matches = [
            endpoint for endpoint in self.endpoints if endpoint.matches(keys)
        ]
        for endpoint in matches:
            if endpoint.is_active:
                return endpoint
        return matches[0] if matches else None

    def direction_for(self, endpoint: Optional[Endpoint]) -> str:
        direction = str(
            (endpoint.direction if endpoint else "")
            or self.direction
            or "both"
        ).lower()
        return direction if direction in DIRECTIONS else "both"

    def with_endpoints(self, endpoints: Iterable[Endpoint]) -> "Group":
        return replace(self, endpoints=tuple(endpoints))


@dataclass(frozen=True)
class Membership:
    """某个 Conversation 在当前 Group 中的成员关系。"""

    group: Optional[Group] = None
    endpoint: Optional[Endpoint] = None
    status: str = "none"

    @property
    def gid(self) -> str:
        return self.group.gid if self.group else ""

    @property
    def active(self) -> bool:
        return self.status == "active"

    @property
    def pending(self) -> bool:
        return self.status == "pending"

    @property
    def direction(self) -> str:
        if not self.group:
            return "both"
        return self.group.direction_for(self.endpoint)


@dataclass(frozen=True)
class Outcome:
    """GroupStore 的变更结果；用户可见文案由调用方映射。"""

    status: str
    group: Optional[Group] = None
    conflicts: Mapping[str, str] = field(default_factory=dict)
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status in {
            "created",
            "active",
            "pending",
            "already",
            "denied",
            "left",
            "deleted",
            "updated",
        }


class GroupStore:
    """互通组 CRUD、成员关系与会话索引。"""

    def __init__(self, sdk: Any):
        self.sdk = sdk
        self.storage = sdk.storage
        self.logger = sdk.logger.get_child("UniChat.Groups")

    # ------------------------------------------------------------------ 基础
    @staticmethod
    def _gkey(gid: str) -> str:
        return GROUP_KEY.format(gid=gid)

    def _set(self, key: str, value: Any) -> None:
        result = self.storage.set(key, value)
        if result is False:
            raise RuntimeError(f"storage write failed: {key}")

    def get(self, gid: str) -> Optional[Group]:
        raw = self.storage.get(self._gkey(str(gid)), None)
        if not isinstance(raw, dict):
            return None
        try:
            group = Group.from_dict(raw)
        except Exception as exc:
            self.logger.warning(f"读取互通组 {gid} 失败: {exc}")
            return None
        return group if group.gid else None

    def _save(self, group: Group) -> Group:
        self._set(self._gkey(group.gid), group.to_dict())
        return group

    def _raw_gids(self) -> List[str]:
        gids = self.storage.get(INDEX_GROUPS, [])
        return [str(gid) for gid in gids] if isinstance(gids, list) else []

    def gids(self) -> List[str]:
        return [gid for gid in self._raw_gids() if self.get(gid) is not None]

    def all(self) -> List[Group]:
        groups = []
        for gid in self.gids():
            group = self.get(gid)
            if group is not None:
                groups.append(group)
        return groups

    def _add_gid(self, gid: str) -> None:
        gids = self._raw_gids()
        if gid not in gids:
            gids.append(gid)
            self._set(INDEX_GROUPS, gids)

    def _remove_gid(self, gid: str) -> None:
        self._set(INDEX_GROUPS, [gid_ for gid_ in self._raw_gids() if gid_ != gid])

    # ---------------------------------------------------------- 会话 ↔ 组索引
    def session_index(self) -> Dict[str, str]:
        data = self.storage.get(INDEX_SESSION, {})
        return dict(data) if isinstance(data, dict) else {}

    def find_by_keys(self, keys: Iterable[str]) -> Optional[str]:
        if isinstance(keys, str):
            keys = [keys]
        data = self.session_index()
        for key in keys:
            gid = data.get(str(key))
            if gid:
                return str(gid)
        return None

    def _conflicts(
        self, endpoint: Endpoint, gid: str, data: Dict[str, str]
    ) -> Dict[str, str]:
        return {
            key: str(data[key])
            for key in endpoint.session_keys
            if data.get(key) not in (None, gid)
        }

    def _binding_is_stale(
        self, key: str, gid: str, group: Any = _UNSET
    ) -> bool:
        """索引项 key -> gid 是否已失效。

        失效指组不存在，或组内没有仍处于 active 且包含该键的成员。
        pending 成员按设计不进入索引，因此指向 pending 的索引同样视为失效。
        """
        if group is _UNSET:
            group = self.get(gid)
        if not isinstance(group, Group):
            return True
        return not any(
            endpoint.is_active and endpoint.matches([key])
            for endpoint in group.endpoints
        )

    def _prune_stale(
        self, conflicts: Dict[str, str], data: Dict[str, str]
    ) -> Dict[str, str]:
        """清理 conflicts 中已失效的索引项，原地修改 data。"""
        if not conflicts:
            return {}
        removed: Dict[str, str] = {}
        groups: Dict[str, Any] = {}
        for key, other in conflicts.items():
            if other not in groups:
                groups[other] = self.get(other)
            if self._binding_is_stale(key, other, groups[other]):
                data.pop(key, None)
                removed[key] = other
        if removed:
            detail = "、".join(f"{key}→{gid}" for key, gid in removed.items())
            self.logger.warning(
                f"清理失效会话索引 {len(removed)} 条（{detail}），"
                "对应互通组已删除或成员已失效"
            )
        return removed

    def _conflict_message(self, conflicts: Dict[str, str]) -> str:
        grouped: Dict[str, List[str]] = {}
        for key, other in conflicts.items():
            grouped.setdefault(other, []).append(key)
        parts = []
        for other, keys in grouped.items():
            shown = "、".join(keys[:4])
            if len(keys) > 4:
                shown += f" 等 {len(keys)} 个键"
            group = self.get(other)
            if group is not None:
                parts.append(f"会话键 {shown} 已被互通组 {other}（{group.name}）占用")
            else:
                parts.append(f"会话键 {shown} 仍指向不存在的组 {other}")
        if len(parts) > 5:
            parts = parts[:5] + [f"另有 {len(parts) - 5} 个冲突组"]
        return (
            "；".join(parts)
            + "。请先在该会话执行 /unichat leave，或让管理员清理旧组后重试"
        )

    def _check_bind(
        self, endpoint: Endpoint, gid: str, data: Dict[str, str]
    ) -> Optional[IndexConflict]:
        """在给定索引快照上预检绑定；会清理失效索引。"""
        conflicts = self._conflicts(endpoint, gid, data)
        if not conflicts:
            return None
        removed = self._prune_stale(conflicts, data)
        remaining = {
            key: other for key, other in conflicts.items() if key not in removed
        }
        if not remaining:
            return None
        return IndexConflict(str(gid), remaining, self._conflict_message(remaining))

    @staticmethod
    def _bind(endpoint: Endpoint, gid: str, data: Dict[str, str]) -> bool:
        changed = False
        for key in endpoint.session_keys:
            if data.get(key) != gid:
                data[key] = gid
                changed = True
        return changed

    @staticmethod
    def _unbind(endpoint: Endpoint, gid: str, data: Dict[str, str]) -> bool:
        changed = False
        for key in endpoint.session_keys:
            if data.get(key) == gid:
                data.pop(key, None)
                changed = True
        return changed

    @staticmethod
    def _error_detail(exc: Exception) -> str:
        if isinstance(exc, IndexConflict):
            return str(exc)
        text = str(exc).strip()
        if text.startswith("storage write failed:"):
            key = text.partition(":")[2].strip()
            return f"存储写入失败（{key}），请检查存储后端后重试"
        if not text:
            return type(exc).__name__
        return text[:297] + "..." if len(text) > 300 else text

    def _commit(
        self,
        group: Group,
        *,
        add: Iterable[Endpoint] = (),
        remove: Iterable[Endpoint] = (),
        delete: bool = False,
    ) -> Group:
        """在一个事务内校验并写入 Group 与会话索引。"""
        add = tuple(add)
        remove = tuple(remove)
        with self.storage.transaction():
            data = self.session_index()
            original = dict(data)
            for endpoint in add:
                conflict = self._check_bind(endpoint, group.gid, data)
                if conflict is not None:
                    raise conflict
            for endpoint in remove:
                self._unbind(endpoint, group.gid, data)
            for endpoint in add:
                self._bind(endpoint, group.gid, data)

            if delete:
                self.storage.delete(self._gkey(group.gid))
                self._remove_gid(group.gid)
            else:
                self._save(group)
                self._add_gid(group.gid)
            if data != original:
                self._set(INDEX_SESSION, data)
        return group

    def repair_indexes(self) -> int:
        """清理失效的组索引与会话索引，返回删除的条目数（幂等）。"""
        removed = 0

        raw_gids = self._raw_gids()
        valid = [gid for gid in raw_gids if self.get(gid) is not None]
        if valid != raw_gids:
            removed += len(raw_gids) - len(valid)
            self._set(INDEX_GROUPS, valid)

        data = self.session_index()
        groups: Dict[str, Any] = {}
        stale: Dict[str, str] = {}
        for key, gid in list(data.items()):
            key, gid = str(key), str(gid)
            if gid not in groups:
                groups[gid] = self.get(gid)
            if self._binding_is_stale(key, gid, groups[gid]):
                data.pop(key, None)
                stale[key] = gid
        if stale:
            self._set(INDEX_SESSION, data)
            removed += len(stale)
            detail = "、".join(f"{key}→{gid}" for key, gid in stale.items())
            self.logger.warning(
                f"清理失效会话索引 {len(stale)} 条（{detail}），"
                "对应互通组已删除或成员已失效"
            )
        return removed

    def migrate_indexes(self) -> None:
        """为旧版数据补齐稳定会话键（幂等，可在每次 on_load 调用）。"""
        try:
            self.repair_indexes()
            for group in self.all():
                for endpoint in group.active_endpoints:
                    try:
                        with self.storage.transaction():
                            data = self.session_index()
                            original = dict(data)
                            conflict = self._check_bind(
                                endpoint, group.gid, data
                            )
                            if conflict is not None:
                                raise conflict
                            self._bind(endpoint, group.gid, data)
                            if data != original:
                                self._set(INDEX_SESSION, data)
                    except Exception as exc:
                        self.logger.warning(
                            f"组 {group.gid} 会话索引迁移失败：{exc}"
                        )
        except Exception as exc:
            self.logger.warning(f"迁移会话索引失败: {exc}")

    # ------------------------------------------------------------ 成员关系
    def _membership_for_keys(self, keys: Iterable[str]) -> Membership:
        keys = list(keys)
        gid = self.find_by_keys(keys)
        if gid:
            group = self.get(gid)
            endpoint = group.endpoint_for(keys) if group is not None else None
            if group is not None and endpoint is not None:
                return Membership(group, endpoint, endpoint.status)

        # 待审批 endpoint 不进入 session 索引，只能扫描组。
        for group in self.all():
            endpoint = group.endpoint_for(keys)
            if endpoint is not None and endpoint.is_pending:
                return Membership(group, endpoint, "pending")
        return Membership()

    def membership(self, conversation: Conversation) -> Membership:
        return self._membership_for_keys(conversation.session_keys)

    def is_member(self, group: Group, keys: Iterable[str]) -> bool:
        endpoint = group.endpoint_for(keys)
        return bool(endpoint and endpoint.is_active)

    # ---------------------------------------------------------------- 全局/管理员
    def global_enabled(self) -> bool:
        data = self.storage.get(KEY_GLOBAL, {})
        return bool(data.get("enabled", True)) if isinstance(data, dict) else True

    def set_global(self, enabled: bool) -> bool:
        self._set(KEY_GLOBAL, {"enabled": bool(enabled)})
        return bool(enabled)

    def admins(self) -> List[str]:
        data = self.storage.get(KEY_ADMINS, [])
        return [str(x) for x in data] if isinstance(data, list) else []

    def add_admin(self, *keys: str) -> bool:
        admins = self.admins()
        changed = False
        for key in keys:
            if key and key not in admins:
                admins.append(key)
                changed = True
        if changed:
            self._set(KEY_ADMINS, admins)
        return changed

    def remove_admin(self, key: str) -> bool:
        admins = self.admins()
        if key not in admins:
            return False
        admins.remove(key)
        self._set(KEY_ADMINS, admins)
        return True

    def is_admin(self, key: str, uid: str = "") -> bool:
        admins = self.admins()
        if key and key in admins:
            return True
        return bool(uid) and f"uid:{uid}" in admins

    # ---------------------------------------------------------------- 组操作
    def random_gid(self) -> str:
        for _ in range(50):
            gid = f"{secrets.randbelow(1_000_000):06d}"
            if not self.storage.get(self._gkey(gid), None):
                return gid
        return ""

    def create(
        self,
        name: str,
        conversation: Conversation,
        identity: Identity,
        max_groups: int = 20,
    ) -> Outcome:
        try:
            limit = max(1, int(max_groups or 20))
        except (TypeError, ValueError):
            limit = 20
        try:
            if len(self.gids()) >= limit:
                return Outcome(
                    "limit", detail=f"互通组数量已达上限（{limit}）"
                )
        except Exception as exc:
            return Outcome("error", detail=self._error_detail(exc))

        try:
            gid = self.random_gid()
        except Exception as exc:
            return Outcome("error", detail=self._error_detail(exc))
        if not gid:
            return Outcome("error", detail="组号生成失败，请重试")
        endpoint = Endpoint.from_conversation(conversation, identity, "active")
        group = Group(
            gid=gid,
            name=str(name or gid)[:32],
            owner=Owner.from_identity(conversation, identity),
            created_at=int(time.time()),
            enabled=True,
            direction="both",
            endpoints=(endpoint,),
        )
        try:
            self._commit(group, add=(endpoint,))
        except IndexConflict as exc:
            self.logger.error(f"创建互通组失败：{exc}")
            return Outcome(
                "conflict", conflicts=exc.conflicts, detail=str(exc)
            )
        except Exception as exc:
            self.logger.error(f"创建互通组失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome("created", group=group)

    def join(
        self,
        gid: str,
        conversation: Conversation,
        identity: Identity,
        require_approve: bool = True,
    ) -> Outcome:
        group = self.get(gid)
        if group is None:
            return Outcome("not_found", detail="组不存在")

        current = self.membership(conversation)
        if current.gid and current.gid != str(gid):
            return Outcome(
                "conflict",
                detail=(
                    f"当前会话已在 / 申请互通组 {current.gid}，"
                    "请先退出或等待审批"
                ),
            )
        if current.gid == str(gid):
            return Outcome(
                "already" if current.active else "pending",
                group=current.group,
            )

        status = "pending" if require_approve else "active"
        endpoint = Endpoint.from_conversation(conversation, identity, status)
        new_group = group.with_endpoints(group.endpoints + (endpoint,))
        try:
            self._commit(
                new_group, add=(endpoint,) if status == "active" else ()
            )
        except IndexConflict as exc:
            self.logger.error(f"加入互通组失败：{exc}")
            return Outcome(
                "conflict", conflicts=exc.conflicts, detail=str(exc)
            )
        except Exception as exc:
            self.logger.error(f"加入互通组失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome(status, group=new_group)

    @staticmethod
    def pending(group: Group) -> List[Endpoint]:
        return list(group.pending_endpoints)

    def approve(self, gid: str, index: int) -> Outcome:
        group = self.get(gid)
        if group is None:
            return Outcome("not_found", detail="组不存在")
        pending_positions = [
            position
            for position, endpoint in enumerate(group.endpoints)
            if endpoint.is_pending
        ]
        if index < 1 or index > len(pending_positions):
            return Outcome(
                "invalid",
                detail=f"序号无效（当前待审批 {len(pending_positions)} 个）",
            )
        position = pending_positions[index - 1]
        endpoint = replace(group.endpoints[position], status="active")

        other = self._membership_for_keys(endpoint.session_keys)
        if other.gid and other.gid != str(gid):
            return Outcome(
                "conflict",
                detail=f"该会话已加入互通组 {other.gid}，请先退出",
            )

        endpoints = list(group.endpoints)
        endpoints[position] = endpoint
        new_group = group.with_endpoints(endpoints)
        try:
            self._commit(new_group, add=(endpoint,))
        except IndexConflict as exc:
            self.logger.error(f"审批互通组失败：{exc}")
            return Outcome(
                "conflict", conflicts=exc.conflicts, detail=str(exc)
            )
        except Exception as exc:
            self.logger.error(f"审批互通组失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome("active", group=new_group)

    def deny(self, gid: str, index: int) -> Outcome:
        group = self.get(gid)
        if group is None:
            return Outcome("not_found", detail="组不存在")
        pending_positions = [
            position
            for position, endpoint in enumerate(group.endpoints)
            if endpoint.is_pending
        ]
        if index < 1 or index > len(pending_positions):
            return Outcome(
                "invalid",
                detail=f"序号无效（当前待审批 {len(pending_positions)} 个）",
            )
        position = pending_positions[index - 1]
        endpoint = group.endpoints[position]
        new_group = group.with_endpoints(
            item
            for item_index, item in enumerate(group.endpoints)
            if item_index != position
        )
        try:
            self._commit(new_group, remove=(endpoint,))
        except Exception as exc:
            self.logger.error(f"拒绝审批失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome("denied", group=new_group)

    def leave(self, conversation: Conversation) -> Outcome:
        current = self.membership(conversation)
        if current.group is None:
            return Outcome("not_found", detail="当前会话不在任何互通组中")
        removed = tuple(
            endpoint
            for endpoint in current.group.endpoints
            if endpoint.matches(conversation.session_keys)
        )
        if not removed:
            return Outcome("not_found", detail="当前会话不在任何互通组中")
        new_group = current.group.with_endpoints(
            endpoint
            for endpoint in current.group.endpoints
            if not endpoint.matches(conversation.session_keys)
        )
        try:
            self._commit(new_group, remove=removed)
        except Exception as exc:
            self.logger.error(f"退出互通组失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome("left", group=new_group)

    def toggle(
        self, gid: str, enabled: Optional[bool] = None
    ) -> Outcome:
        group = self.get(gid)
        if group is None:
            return Outcome("not_found", detail="组不存在")
        new_group = replace(
            group,
            enabled=(not group.enabled if enabled is None else bool(enabled)),
        )
        try:
            self._commit(new_group)
        except Exception as exc:
            self.logger.error(f"切换互通组失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome("updated", group=new_group)

    def set_direction(self, gid: str, direction: str) -> Outcome:
        group = self.get(gid)
        if group is None:
            return Outcome("not_found", detail="组不存在")
        if direction not in DIRECTIONS:
            return Outcome("invalid", detail="方向必须是 both / in / out")
        new_group = replace(group, direction=direction)
        try:
            self._commit(new_group)
        except Exception as exc:
            self.logger.error(f"设置互通组方向失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome("updated", group=new_group)

    def delete(self, gid: str) -> Outcome:
        group = self.get(gid)
        if group is None:
            return Outcome("not_found", detail="组不存在")
        try:
            self._commit(group, remove=group.endpoints, delete=True)
        except Exception as exc:
            self.logger.error(f"删除互通组失败: {exc}")
            return Outcome("error", detail=self._error_detail(exc))
        return Outcome("deleted")

    def visible_for(
        self, membership: Membership, see_all: bool = False
    ) -> List[Group]:
        groups = self.all()
        if see_all:
            return groups
        if not membership.active or not membership.gid:
            return []
        return [group for group in groups if group.gid == membership.gid]
