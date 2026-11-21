"""UniChat 转发核心。

职责边界：

- ``session.Conversation``：事件 → 稳定会话身份；
- ``identity.IdentityResolver``：统一身份；
- ``transport.Transport``：适配器发送、回退、编辑/撤回；
- 本模块只负责策略：开关、方向、限流、段过滤、消息映射、防回环。
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import config as config_mod
from .identity import (
    IdentityResolver,
    default_resolver,
    identity_key,
    identity_of as _identity_of,
    register_identity_resolver,
)
from .session import (
    SOURCE_KINDS,
    Conversation,
    conversation_of,
    endpoint_keys,
    endpoint_matches,
)
from .transport import Delivery, Target, Transport

RECALL_TYPES = {
    "group_message_delete",
    "private_message_delete",
    "channel_message_delete",
    "message_delete",
    "message_recall",
    "matrix_redaction",
}
EDIT_TYPES = {"message_edit", "message_update", "channel_message_edit"}

DEFAULT_SEGMENTS = ("text", "image", "audio", "video", "file")
SEGMENT_LABELS = {"image": "图片", "audio": "语音", "video": "视频", "file": "文件"}

__all__ = [
    "Relay",
    "SOURCE_KINDS",
    "identity_key",
    "identity_of",
    "register_identity_resolver",
]


class LoopGuard:
    """记录本模块发出的目标消息 ID，TTL 内再次收到即视为回环。"""

    def __init__(self, ttl: int = 600):
        self.ttl = ttl
        self._seen: Dict[str, float] = {}

    @staticmethod
    def _key(platform: str, target_id: str, message_id: str) -> str:
        return f"{platform}:{target_id}:{message_id}"

    def mark(self, platform: str, target_id: str, message_id: str) -> None:
        if not message_id:
            return
        self._seen[self._key(platform, target_id, message_id)] = time.time()
        if len(self._seen) > 4000:
            self._purge()

    def seen(self, platform: str, target_id: str, message_id: str) -> bool:
        if not message_id:
            return False
        key = self._key(platform, target_id, message_id)
        timestamp = self._seen.get(key)
        if timestamp is None:
            return False
        if time.time() - timestamp > self.ttl:
            self._seen.pop(key, None)
            return False
        return True

    def _purge(self) -> None:
        now = time.time()
        self._seen = {k: v for k, v in self._seen.items() if now - v <= self.ttl}

    def clear(self) -> None:
        self._seen.clear()


class MsgMap:
    """组内「源消息 → 已转发目标消息」映射（进程内内存，FIFO 淘汰）。"""

    def __init__(self, limit: int = 200):
        self.limit = max(10, int(limit or 200))
        self._data: Dict[str, "OrderedDict[str, List[Dict[str, Any]]]"] = {}

    def remember(self, gid: str, src_id: str, record: Dict[str, Any]) -> None:
        if not src_id or not record.get("message_id"):
            return
        bucket = self._data.setdefault(gid, OrderedDict())
        bucket.setdefault(str(src_id), []).append(record)
        while len(bucket) > self.limit:
            bucket.popitem(last=False)

    def targets(self, gid: str, src_id: str) -> List[Dict[str, Any]]:
        return list(self._data.get(gid, {}).get(str(src_id), []))

    def replace_record(
        self,
        gid: str,
        src_id: str,
        old_record: Dict[str, Any],
        new_record: Dict[str, Any],
    ) -> None:
        """编辑降级重发后，把旧目标消息替换为新目标消息。"""
        bucket = self._data.get(gid)
        if not bucket:
            return
        records = bucket.get(str(src_id))
        if not records:
            return
        for index, record in enumerate(records):
            if record == old_record:
                if new_record.get("message_id"):
                    records[index] = new_record
                else:
                    records.pop(index)
                return

    def forget(self, gid: str, src_id: str) -> None:
        bucket = self._data.get(gid)
        if bucket:
            bucket.pop(str(src_id), None)

    def forget_group(self, gid: str) -> None:
        self._data.pop(str(gid), None)

    def clear(self) -> None:
        self._data.clear()

    @property
    def size(self) -> int:
        return sum(len(bucket) for bucket in self._data.values())


class RateLimiter:
    """组级滑动窗口限流（每分钟 N 条，超限静默丢弃）。"""

    def __init__(self):
        self._hits: Dict[str, deque] = {}

    def allow(self, key: str, limit: int) -> bool:
        try:
            limit = int(limit or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return True
        now = time.time()
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True

    def forget(self, key: str) -> None:
        self._hits.pop(str(key), None)

    def clear(self) -> None:
        self._hits.clear()


class Relay:
    """消息转发与编辑/撤回同步策略。"""

    def __init__(
        self,
        sdk: Any,
        logger: Any = None,
        config_provider: Optional[Callable[[], Any]] = None,
        identity: Optional[IdentityResolver] = None,
        transport: Optional[Transport] = None,
    ):
        self.sdk = sdk
        self.logger = logger or sdk.logger.get_child("UniChat.Relay")
        self.config_provider = config_provider or (lambda: config_mod.live(sdk))
        self.identity = identity or default_resolver
        self.transport = transport or Transport(sdk, self.logger)
        self.msgmap = MsgMap()
        self.loop_guard = LoopGuard()
        self.limiter = RateLimiter()
        self.stats = self._new_stats()

    @staticmethod
    def _new_stats() -> Dict[str, int]:
        return {
            "received": 0,
            "forwarded": 0,
            "failed": 0,
            "dropped": 0,
            "recall": 0,
            "edit": 0,
        }

    def reset_msgmap(self, limit: int) -> None:
        self.msgmap.limit = max(10, int(limit or 200))

    def reset_state(self) -> None:
        self.msgmap.clear()
        self.loop_guard.clear()
        self.limiter.clear()
        self.stats = self._new_stats()

    def forget_group(self, gid: str) -> None:
        self.msgmap.forget_group(gid)
        self.limiter.forget(gid)

    # ------------------------------------------------------------- 主流程
    async def process(self, event: Any, store: Any) -> bool:
        cfg = self.config_provider()
        if not config_mod.value(cfg, "enabled", True) or not store.global_enabled():
            return False
        try:
            if event.is_command():
                return False
        except Exception:
            pass

        conv = conversation_of(event)
        if self._is_edit_event(event):
            await self.sync_edit(event, store, cfg, conv)
            return False

        if not conv.is_group_like or not conv.target_id:
            return False

        gid = store.find_by_keys(conv.session_keys)
        if not gid:
            return False
        group = store.get(gid)
        if not group or not group.get("enabled", True):
            return False

        self_id = str(event.get_self_user_id() or "")
        if self_id and self_id in (conv.source_user_id, conv.display_user_id):
            return False

        message_id = str(event.get("message_id") or "")
        if self.loop_guard.seen(
            conv.source_platform, conv.target_id, message_id
        ):
            return False
        if not self._allows(group, conv.session_keys, as_source=True):
            return False
        if not self.limiter.allow(gid, config_mod.value(cfg, "rate_limit", 30)):
            self.stats["dropped"] += 1
            return False

        segments = await self._build_segments(event, cfg, conv)
        if not segments:
            return False

        targets = [
            endpoint
            for endpoint in group.get("endpoints", [])
            if endpoint.get("status") == "active"
            and not store.same_session(endpoint, conv.session_keys)
            and self._allows(group, endpoint_keys(endpoint), as_source=False)
        ]
        if not targets:
            return False

        fallback = self._fallback_text(segments)
        self.stats["received"] += 1
        sent = 0
        for endpoint in targets:
            delivery = await self.transport.send(
                Target.from_endpoint(endpoint), segments, fallback
            )
            if delivery is None:
                self.stats["failed"] += 1
                continue
            sent += 1
            source_id = message_id or str(event.get_id() or "")
            self.msgmap.remember(gid, source_id, delivery.as_record())
            self.loop_guard.mark(
                delivery.platform, delivery.target_id, delivery.message_id
            )
        if sent:
            self.stats["forwarded"] += 1
        return sent > 0

    # --------------------------------------------------------- 方向与过滤
    @staticmethod
    def _direction_of(
        group: Dict[str, Any], endpoint: Optional[Dict[str, Any]]
    ) -> str:
        endpoint = endpoint or {}
        direction = str(
            endpoint.get("direction") or group.get("direction") or "both"
        ).lower()
        return direction if direction in ("both", "in", "out") else "both"

    def _allows(
        self, group: Dict[str, Any], keys: Iterable[str], as_source: bool
    ) -> bool:
        endpoint = None
        for candidate in group.get("endpoints", []):
            if endpoint_matches(candidate, keys):
                endpoint = candidate
                break
        direction = self._direction_of(group, endpoint)
        return direction in (("both", "out") if as_source else ("both", "in"))

    @staticmethod
    def _clip(text: str, max_len: int) -> str:
        if max_len > 0 and len(text) > max_len:
            if max_len <= 1:
                return text[:max_len]
            return text[: max_len - 1] + "…"
        return text

    async def _prefix(
        self, event: Any, cfg: Any, conv: Conversation
    ) -> str:
        template = str(config_mod.value(cfg, "prefix_template", "") or "")
        if not template:
            return ""
        use_unibind = bool(config_mod.value(cfg, "use_unibind", True))
        nickname = conv.nickname
        if use_unibind:
            info = await self.identity.resolve(
                self.sdk,
                conv.source_platform,
                conv.source_user_id,
                conv.nickname,
                True,
            )
            nickname = info.nickname or nickname
        try:
            return template.format(
                platform=conv.display_platform or conv.source_platform,
                nickname=nickname,
                user_id=conv.display_user_id,
            )
        except Exception:
            return f"[{conv.display_platform}|{nickname}] "

    async def _build_segments(
        self, event: Any, cfg: Any, conv: Conversation
    ) -> List[Dict[str, Any]]:
        try:
            max_len = int(config_mod.value(cfg, "max_text_len", 2000) or 0)
        except (TypeError, ValueError):
            max_len = 0
        raw_whitelist = config_mod.value(cfg, "forward_segments", DEFAULT_SEGMENTS)
        if isinstance(raw_whitelist, str):
            whitelist = {raw_whitelist}
        elif isinstance(raw_whitelist, (list, tuple, set)):
            whitelist = {str(item) for item in raw_whitelist if item}
        else:
            whitelist = set(DEFAULT_SEGMENTS)
        if not whitelist:
            whitelist = set(DEFAULT_SEGMENTS)
        drop_mentions = bool(config_mod.value(cfg, "drop_mentions", True))
        segments: List[Dict[str, Any]] = []
        filtered = False

        raw = event.get_message() or []
        if isinstance(raw, dict):
            raw = [raw]
        elif not isinstance(raw, (list, tuple)):
            raw = []
        for segment in raw:
            if not isinstance(segment, dict):
                filtered = True
                continue
            seg_type = segment.get("type")
            if not seg_type:
                filtered = True
                continue
            if drop_mentions and seg_type in ("mention", "reply"):
                filtered = True
                continue
            if seg_type not in whitelist:
                filtered = True
                continue
            data = dict(segment.get("data") or {})
            if seg_type == "text":
                data["text"] = self._clip(str(data.get("text", "")), max_len)
            segments.append({"type": seg_type, "data": data})

        if not segments:
            # 关键：如果内容是被白名单/mention 过滤掉的，不能用 alt_message
            # 绕过配置；只有原始消息完全无法解析时才回退。
            if filtered:
                return []
            alt = str(event.get_alt_message() or "").strip()
            if not alt:
                return []
            segments = [{"type": "text", "data": {"text": self._clip(alt, max_len)}}]

        prefix = await self._prefix(event, cfg, conv)
        if prefix:
            segments.insert(0, {"type": "text", "data": {"text": prefix}})
        return segments

    @staticmethod
    def _fallback_text(segments: List[Dict[str, Any]]) -> str:
        parts: List[str] = []
        for segment in segments:
            seg_type = segment.get("type")
            data = segment.get("data") or {}
            if seg_type == "text":
                parts.append(str(data.get("text", "")))
            elif seg_type in SEGMENT_LABELS:
                value = (
                    data.get("url")
                    or data.get("file")
                    or data.get("name")
                    or data.get("file_name")
                    or ""
                )
                parts.append(f"[{SEGMENT_LABELS[seg_type]}]{value}")
            else:
                parts.append(f"[{seg_type}]")
        return "".join(parts)

    # ------------------------------------------------------- 编辑 / 撤回
    @staticmethod
    def _is_edit_event(event: Any) -> bool:
        detail = str(event.get_detail_type() or "").lower()
        if detail in EDIT_TYPES:
            return True
        if event.get("matrix_edit") or event.get("edited") is True:
            return True
        if str(event.get_id() or "").startswith("MESSAGE_UPDATE:"):
            return True
        # 平台专有判断（Telegram / Matrix 等），有则用。
        for name in ("is_edited_message", "is_edited"):
            try:
                checker = getattr(event, name, None)
            except Exception:
                checker = None
            if callable(checker):
                try:
                    if checker():
                        return True
                except Exception:
                    pass
        return False

    @staticmethod
    def is_recall_event(event: Any) -> bool:
        detail = str(event.get_detail_type() or "").lower()
        raw_type = str(event.get_raw_type() or "").lower()
        sub_type = str(event.get("sub_type") or "").lower()
        if detail in RECALL_TYPES:
            return True
        text = f"{detail} {raw_type} {sub_type}"
        return any(
            word in text
            for word in ("recall", "retract", "delete", "redaction")
        )

    @staticmethod
    def message_id_of(event: Any) -> str:
        for key in (
            "message_id",
            "target_message_id",
            "recall_message_id",
            "msg_id",
            "matrix_original_event_id",
            "matrix_redacted_event_id",
        ):
            if event.get(key):
                return str(event[key])
        raw_id = str(event.get_id() or "")
        for prefix in ("MESSAGE_UPDATE:", "MESSAGE_DELETE:", "MESSAGE_RECALL:"):
            if raw_id.startswith(prefix):
                return raw_id[len(prefix):]
        return ""

    def _sync_context(
        self, event: Any, store: Any, cfg: Any, conv: Optional[Conversation]
    ) -> Optional[tuple]:
        if not config_mod.value(cfg, "enabled", True):
            return None
        if not store.global_enabled():
            return None
        conv = conv or conversation_of(event)
        gid = store.find_by_keys(conv.session_keys)
        if not gid:
            return None
        group = store.get(gid)
        if not group or not group.get("enabled", True):
            return None
        if not self._allows(group, conv.session_keys, as_source=True):
            return None
        return conv, gid, group

    async def sync_recall(
        self,
        event: Any,
        store: Any,
        cfg: Optional[Any] = None,
        conv: Optional[Conversation] = None,
    ) -> None:
        cfg = cfg or self.config_provider()
        context = self._sync_context(event, store, cfg, conv)
        if context is None:
            return
        conv, gid, _ = context
        src_id = self.message_id_of(event)
        if not src_id:
            return
        records = self.msgmap.targets(gid, src_id)
        if not records:
            return

        for record in records:
            result = await self.transport.recall(Delivery.from_record(record))
            if result.notice is not None:
                self.loop_guard.mark(
                    result.notice.platform,
                    result.notice.target_id,
                    result.notice.message_id,
                )
        self.msgmap.forget(gid, src_id)
        self.stats["recall"] += 1

    async def sync_edit(
        self,
        event: Any,
        store: Any,
        cfg: Optional[Any] = None,
        conv: Optional[Conversation] = None,
    ) -> None:
        cfg = cfg or self.config_provider()
        context = self._sync_context(event, store, cfg, conv)
        if context is None:
            return
        _, gid, _ = context
        src_id = self.message_id_of(event)
        if not src_id:
            return
        records = self.msgmap.targets(gid, src_id)
        if not records:
            return
        text = self._edited_text(event, cfg)
        if not text:
            return

        for record in records:
            result = await self.transport.edit(Delivery.from_record(record), text)
            if result.resent is not None:
                self.loop_guard.mark(
                    result.resent.platform,
                    result.resent.target_id,
                    result.resent.message_id,
                )
                self.msgmap.replace_record(
                    gid, src_id, record, result.resent.as_record()
                )
        self.stats["edit"] += 1

    def _edited_text(self, event: Any, cfg: Any) -> str:
        try:
            max_len = int(config_mod.value(cfg, "max_text_len", 2000) or 0)
        except (TypeError, ValueError):
            max_len = 0
        text = str(
            event.get_alt_message()
            or event.get_text()
            or event.get("ideaura_new_content")
            or ""
        ).strip()
        if not text:
            raw = event.get_message() or []
            if isinstance(raw, list):
                text = self._fallback_text(
                    [segment for segment in raw if isinstance(segment, dict)]
                ).strip()
        if not text:
            return ""
        return self._clip(text, max_len)


async def identity_of(
    sdk: Any,
    platform: str,
    user_id: str,
    use_unibind: bool = True,
    nickname: str = "",
) -> Dict[str, str]:
    """兼容旧接口：返回 ``{"uid", "nickname"}``。"""
    info = await _identity_of(sdk, platform, user_id, use_unibind, nickname)
    return {"uid": info.uid, "nickname": info.nickname}
