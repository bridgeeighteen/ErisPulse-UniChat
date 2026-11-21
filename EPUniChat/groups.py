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


class GroupStore:
    """互通组 CRUD 与成员关系。"""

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
        """绑定 endpoint 的全部会话键；遇到其它组的键则拒绝覆盖。"""
        keys = endpoint_keys(endpoint)
        data = self.session_index()
        if any(data.get(key) not in (None, gid) for key in keys):
            return False
        changed = False
        for key in keys:
            if data.get(key) != gid:
                data[key] = gid
                changed = True
        if changed:
            self._set(INDEX_SESSION, data)
        return True

    def migrate_indexes(self) -> None:
        """为旧版数据补齐稳定会话键（幂等，可在每次 on_load 调用）。"""
        try:
            for group in self.all():
                gid = str(group.get("gid"))
                for endpoint in group.get("endpoints", []):
                    if endpoint.get("status") == "active":
                        self._bind(endpoint, gid)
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
            with self.storage.transaction():
                self.save(group)
                self._add_gid(gid)
                if not self._bind(group["endpoints"][0], gid):
                    raise RuntimeError("会话索引冲突")
        except Exception as exc:
            self.logger.error(f"创建互通组失败: {exc}")
            return None, "创建失败，请查看日志"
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
        endpoints = list(group.get("endpoints", []))
        endpoints.append(entry)
        group["endpoints"] = endpoints
        try:
            with self.storage.transaction():
                self.save(group)
                if status == "active" and not self._bind(entry, str(gid)):
                    raise RuntimeError("会话索引冲突")
        except Exception as exc:
            self.logger.error(f"加入互通组失败: {exc}")
            return None, "加入失败，请查看日志"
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
            with self.storage.transaction():
                self.save(group)
                if not self._bind(endpoint, str(gid)):
                    raise RuntimeError("会话索引冲突")
        except Exception as exc:
            self.logger.error(f"审批互通组失败: {exc}")
            return None, "审批失败，请查看日志"
        return group, ""

    def deny(self, gid: str, index: int) -> Tuple[Optional[Dict[str, Any]], str]:
        group = self.get(gid)
        if not group:
            return None, "组不存在"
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
            return None, "操作失败，请查看日志"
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
