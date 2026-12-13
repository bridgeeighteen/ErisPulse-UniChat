"""UniChat 互通组数据层。

存储布局（``sdk.storage``）不变：

- ``unichat:groups:<组号>``：单个组（成员端点、方向、开关）
- ``unichat:index:groups``：组号列表
- ``unichat:index:session``：会话键 -> 组号（O(1) 命中）
- ``unichat:global``：全局总开关
- ``unichat:admins``：模块管理员身份键列表

会话键使用 ``session.Conversation`` 生成的稳定键，并保留旧键别名。
索引一致性、唯一归属、审批状态和事务全部收在本模块内。
"""

from __future__ import annotations

import secrets
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .session import endpoint_keys, endpoint_matches

GROUP_KEY = "unichat:groups:{gid}"
INDEX_GROUPS = "unichat:index:groups"
INDEX_SESSION = "unichat:index:session"
KEY_GLOBAL = "unichat:global"
KEY_ADMINS = "unichat:admins"

DIRECTIONS = ("both", "in", "out")

Membership = Tuple[Optional[str], Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]

_UNSET = object()


class IndexConflict(RuntimeError):
    """会话索引被其它互通组占用，携带可展示给用户的冲突明细。"""

    def __init__(self, gid: str, conflicts: Dict[str, str], message: str):
        self.gid = str(gid)
        self.conflicts = dict(conflicts)
        super().__init__(message)


class GroupStore:
    """互通组 CRUD 与成员关系。"""

    def __init__(self, sdk: Any):
        self.sdk = sdk
        self.storage = sdk.storage
        self.logger = sdk.logger.get_child("UniChat.Groups")
        self._last_conflict: Optional[IndexConflict] = None

    # ------------------------------------------------------------------ 基础
    @staticmethod
    def _gkey(gid: str) -> str:
        return GROUP_KEY.format(gid=gid)

    def _set(self, key: str, value: Any) -> None:
        result = self.storage.set(key, value)
        if result is False:
            raise RuntimeError(f"storage write failed: {key}")

    def get(self, gid: str) -> Optional[Dict[str, Any]]:
        group = self.storage.get(self._gkey(str(gid)), None)
        return group if isinstance(group, dict) else None

    def save(self, group: Dict[str, Any]) -> Dict[str, Any]:
        self._set(self._gkey(group["gid"]), group)
        return group

    def gids(self) -> List[str]:
        gids = self.storage.get(INDEX_GROUPS, [])
        return [str(g) for g in gids] if isinstance(gids, list) else []

    def all(self) -> List[Dict[str, Any]]:
        groups = []
        for gid in self.gids():
            group = self.get(gid)
            if group:
                groups.append(group)
        return groups

    def _add_gid(self, gid: str) -> None:
        gids = self.gids()
        if gid not in gids:
            gids.append(gid)
            self._set(INDEX_GROUPS, gids)

    def _remove_gid(self, gid: str) -> None:
        self._set(INDEX_GROUPS, [g for g in self.gids() if g != gid])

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

    def find_by_session(self, session: str) -> Optional[str]:
        return self.find_by_keys([session])

    def _bind(self, endpoint: Dict[str, Any], gid: str) -> bool:
        """绑定 endpoint 的全部会话键；遇到其它组的键则拒绝覆盖。

        冲突键若指向已删除/已无对应成员的组，会先按失效索引清理再重试；
        仍被有效组占用时返回 False，并把明细放进 ``_last_conflict``。
        """
        self._last_conflict = None
        conflict = self._check_bind(endpoint, gid)
        if conflict is not None:
            self._last_conflict = conflict
            return False
        keys = endpoint_keys(endpoint)
        data = self.session_index()
        changed = False
        for key in keys:
            if data.get(key) != gid:
                data[key] = gid
                changed = True
        if changed:
            self._set(INDEX_SESSION, data)
        return True

    def _conflicts(
        self, endpoint: Dict[str, Any], gid: str
    ) -> Dict[str, str]:
        """返回 endpoint 的会话键中已被其它组占用的部分：key -> gid。"""
        keys = endpoint_keys(endpoint)
        data = self.session_index()
        return {
            key: str(data[key])
            for key in keys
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
        if not isinstance(group, dict):
            return True
        for endpoint in group.get("endpoints", []):
            if endpoint.get("status") == "active" and key in endpoint_keys(endpoint):
                return False
        return True

    def _prune_stale(self, conflicts: Dict[str, str]) -> Dict[str, str]:
        """清理 conflicts 中已失效的索引项，返回实际删除的 key -> gid。"""
        if not conflicts:
            return {}
        data = self.session_index()
        removed: Dict[str, str] = {}
        groups: Dict[str, Any] = {}
        for key, other in conflicts.items():
            if other not in groups:
                groups[other] = self.get(other)
            if self._binding_is_stale(key, other, groups[other]):
                data.pop(key, None)
                removed[key] = other
        if removed:
            self._set(INDEX_SESSION, data)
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
            if isinstance(group, dict):
                name = str(group.get("name") or other)
                parts.append(f"会话键 {shown} 已被互通组 {other}（{name}）占用")
            else:
                parts.append(f"会话键 {shown} 仍指向不存在的组 {other}")
        if len(parts) > 5:
            parts = parts[:5] + [f"另有 {len(parts) - 5} 个冲突组"]
        return (
            "；".join(parts)
            + "。请先在该会话执行 /unichat leave，或让管理员清理旧组后重试"
        )

    def _check_bind(
        self, endpoint: Dict[str, Any], gid: str
    ) -> Optional[IndexConflict]:
        """预检绑定：先清理失效索引，再返回仍无法覆盖的冲突。"""
        conflicts = self._conflicts(endpoint, gid)
        if not conflicts:
            return None
        removed = self._prune_stale(conflicts)
        remaining = {
            key: other for key, other in conflicts.items() if key not in removed
        }
        if not remaining:
            return None
        return IndexConflict(str(gid), remaining, self._conflict_message(remaining))

    @staticmethod
    def _failure_reason(exc: Exception) -> str:
        """把内部异常翻译成可回复给用户的简短原因。"""
        if isinstance(exc, IndexConflict):
            return str(exc)
        text = str(exc).strip()
        if text.startswith("storage write failed:"):
            key = text.partition(":")[2].strip()
            return f"存储写入失败（{key}），请检查存储后端后重试"
        if not text:
            return type(exc).__name__
        if len(text) > 300:
            text = text[:297] + "..."
        return f"{type(exc).__name__}：{text}"

    def repair_indexes(self) -> int:
        """清理失效的组索引与会话索引，返回删除的条目数（幂等）。"""
        removed = 0

        gids = self.gids()
        valid = [gid for gid in gids if self.get(gid)]
        if valid != gids:
            removed += len(gids) - len(valid)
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
                gid = str(group.get("gid"))
                for endpoint in group.get("endpoints", []):
                    if endpoint.get("status") == "active":
                        if not self._bind(endpoint, gid):
                            self.logger.warning(
                                f"组 {gid} 会话索引迁移失败：{self._last_conflict}"
                            )
        except Exception as exc:
            self.logger.warning(f"迁移会话索引失败: {exc}")

    def _unbind(self, endpoint: Dict[str, Any], gid: str) -> None:
        """只删除仍指向该 gid 的键，避免误删其它组的索引。"""
        keys = endpoint_keys(endpoint)
        data = self.session_index()
        changed = False
        for key in keys:
            if data.get(key) == gid:
                data.pop(key, None)
                changed = True
        if changed:
            self._set(INDEX_SESSION, data)

    # ------------------------------------------------------------ 成员关系
    @staticmethod
    def endpoint_for(
        group: Dict[str, Any], keys: Iterable[str]
    ) -> Optional[Dict[str, Any]]:
        matches = [
            endpoint
            for endpoint in group.get("endpoints", [])
            if endpoint_matches(endpoint, keys)
        ]
        for endpoint in matches:
            if endpoint.get("status") == "active":
                return endpoint
        return matches[0] if matches else None

    def is_member(self, group: Dict[str, Any], keys: Iterable[str]) -> bool:
        endpoint = self.endpoint_for(group, keys)
        return bool(endpoint and endpoint.get("status") == "active")

    def membership(self, keys: Iterable[str]) -> Membership:
        """返回当前会话的 (gid, group, endpoint, status)，包含待审批。"""
        keys = list(keys)
        gid = self.find_by_keys(keys)
        if gid:
            group = self.get(gid)
            endpoint = self.endpoint_for(group, keys) if group else None
            if group and endpoint:
                return gid, group, endpoint, str(endpoint.get("status") or "")

        # 待审批 endpoint 不进入 session 索引，只能扫描组。
        for group in self.all():
            endpoint = self.endpoint_for(group, keys)
            if endpoint and endpoint.get("status") == "pending":
                return str(group.get("gid")), group, endpoint, "pending"
        return None, None, None, ""

    def same_session(self, endpoint: Dict[str, Any], keys: Iterable[str]) -> bool:
        return endpoint_matches(endpoint, keys)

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

    @staticmethod
    def _endpoint(
        endpoint: Dict[str, Any], by: Dict[str, Any], status: str
    ) -> Dict[str, Any]:
        target_id = str(endpoint.get("target_id", ""))
        platform = str(endpoint.get("platform", ""))
        return {
            "session": str(endpoint.get("session") or f"{platform}:{target_id}"),
            "session_keys": list(endpoint.get("session_keys") or []),
            "platform": platform,
            "display_platform": str(endpoint.get("display_platform", "")),
            "detail_type": str(endpoint.get("detail_type", "group")),
            "receive_type": str(endpoint.get("receive_type", "")),
            "target_id": target_id,
            "account_id": str(endpoint.get("account_id", "")),
            "label": str(endpoint.get("label") or f"{platform}:{target_id}"),
            "direction": str(endpoint.get("direction", "")),
            "status": status,
            "added_at": int(time.time()),
            "by": by,
        }

    def create(
        self,
        name: str,
        endpoint: Dict[str, Any],
        owner: Dict[str, Any],
        max_groups: int = 20,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        try:
            # 先清理历史遗留的失效索引，避免它们占用组数上限。
            self.repair_indexes()
        except Exception as exc:
            self.logger.warning(f"创建前清理索引失败: {exc}")
        limit = max(1, int(max_groups or 20))
        if len(self.gids()) >= limit:
            return None, f"互通组数量已达上限（{limit}）"
        gid = self.random_gid()
        if not gid:
            return None, "组号生成失败，请重试"
        group = {
            "gid": gid,
            "name": name or gid,
            "owner": owner,
            "created_at": int(time.time()),
            "enabled": True,
            "direction": "both",
            "endpoints": [self._endpoint(endpoint, owner, "active")],
        }
        try:
            conflict = self._check_bind(group["endpoints"][0], gid)
            if conflict is not None:
                self.logger.error(f"创建互通组失败：{conflict}")
                return None, str(conflict)
            with self.storage.transaction():
                self.save(group)
                self._add_gid(gid)
                if not self._bind(group["endpoints"][0], gid):
                    raise self._last_conflict or RuntimeError("会话索引冲突")
        except Exception as exc:
            self.logger.error(f"创建互通组失败: {exc}")
            return None, self._failure_reason(exc)
        return group, ""

    def join(
        self,
        gid: str,
        endpoint: Dict[str, Any],
        by: Dict[str, Any],
        require_approve: bool = True,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        group = self.get(gid)
        if not group:
            return None, "组不存在"

        keys = endpoint_keys(endpoint)
        other_gid, _, _, other_status = self.membership(keys)
        if other_gid and other_gid != str(gid):
            return None, f"当前会话已在/申请互通组 {other_gid}，请先退出或等待审批"
        if other_gid == str(gid):
            return group, "already" if other_status == "active" else "pending"

        status = "pending" if require_approve else "active"
        entry = self._endpoint(endpoint, by, status)
        group = dict(group)
        group["endpoints"] = list(group.get("endpoints", [])) + [entry]
        try:
            if status == "active":
                conflict = self._check_bind(entry, str(gid))
                if conflict is not None:
                    self.logger.error(f"加入互通组失败：{conflict}")
                    return None, str(conflict)
            with self.storage.transaction():
                self.save(group)
                if status == "active" and not self._bind(entry, str(gid)):
                    raise self._last_conflict or RuntimeError("会话索引冲突")
        except Exception as exc:
            self.logger.error(f"加入互通组失败: {exc}")
            return None, self._failure_reason(exc)
        return group, status

    @staticmethod
    def pending(group: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            ep
            for ep in group.get("endpoints", [])
            if ep.get("status") == "pending"
        ]

    def approve(self, gid: str, index: int) -> Tuple[Optional[Dict[str, Any]], str]:
        group = self.get(gid)
        if not group:
            return None, "组不存在"
        group = dict(group)
        group["endpoints"] = [
            dict(ep) for ep in group.get("endpoints", [])
        ]
        pending = self.pending(group)
        if index < 1 or index > len(pending):
            return None, f"序号无效（当前待审批 {len(pending)} 个）"
        endpoint = pending[index - 1]
        keys = endpoint_keys(endpoint)

        other_gid, _, _, _ = self.membership(keys)
        if other_gid and other_gid != str(gid):
            return None, f"该会话已加入互通组 {other_gid}，请先退出"

        endpoint["status"] = "active"
        try:
            conflict = self._check_bind(endpoint, str(gid))
            if conflict is not None:
                self.logger.error(f"审批互通组失败：{conflict}")
                return None, str(conflict)
            with self.storage.transaction():
                self.save(group)
                if not self._bind(endpoint, str(gid)):
                    raise self._last_conflict or RuntimeError("会话索引冲突")
        except Exception as exc:
            self.logger.error(f"审批互通组失败: {exc}")
            return None, self._failure_reason(exc)
        return group, ""

    def deny(self, gid: str, index: int) -> Tuple[Optional[Dict[str, Any]], str]:
        group = self.get(gid)
        if not group:
            return None, "组不存在"
        group = dict(group)
        group["endpoints"] = [
            dict(ep) for ep in group.get("endpoints", [])
        ]
        pending = self.pending(group)
        if index < 1 or index > len(pending):
            return None, f"序号无效（当前待审批 {len(pending)} 个）"
        endpoint = pending[index - 1]
        group["endpoints"] = [
            ep for ep in group.get("endpoints", []) if ep is not endpoint
        ]
        try:
            with self.storage.transaction():
                self.save(group)
                self._unbind(endpoint, str(gid))
        except Exception as exc:
            self.logger.error(f"拒绝审批失败: {exc}")
            return None, self._failure_reason(exc)
        return group, ""

    def leave(self, keys: Iterable[str]) -> Optional[str]:
        keys = list(keys)
        gid, group, _, _ = self.membership(keys)
        if not gid or not group:
            return None
        removed = [
            ep for ep in group.get("endpoints", []) if endpoint_matches(ep, keys)
        ]
        if not removed:
            return None
        group["endpoints"] = [
            ep
            for ep in group.get("endpoints", [])
            if not endpoint_matches(ep, keys)
        ]
        try:
            with self.storage.transaction():
                self.save(group)
                for endpoint in removed:
                    self._unbind(endpoint, str(gid))
        except Exception as exc:
            self.logger.error(f"退出互通组失败: {exc}")
            return None
        return gid

    def toggle(self, gid: str, enabled: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        group = self.get(gid)
        if not group:
            return None
        group["enabled"] = (
            (not group.get("enabled", True)) if enabled is None else bool(enabled)
        )
        return self.save(group)

    def set_direction(self, gid: str, direction: str) -> Optional[Dict[str, Any]]:
        group = self.get(gid)
        if not group or direction not in DIRECTIONS:
            return None
        group["direction"] = direction
        return self.save(group)

    def delete(self, gid: str) -> bool:
        group = self.get(gid)
        if not group:
            return False
        try:
            with self.storage.transaction():
                for endpoint in group.get("endpoints", []):
                    self._unbind(endpoint, str(gid))
                self.storage.delete(self._gkey(str(gid)))
                self._remove_gid(str(gid))
        except Exception as exc:
            self.logger.error(f"删除互通组失败: {exc}")
            return False
        return True
