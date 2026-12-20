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
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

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
    find_raw_field,
    iter_raw_dicts,
)
from .transport import (
    Delivery,
    Target,
    Transport,
    normalize_segment_data,
)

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


class EventKind(Enum):
    """事件进入 Relay 后的三条处理路径。"""

    MESSAGE = "message"
    RECALL = "recall"
    EDIT = "edit"


__all__ = [
    "EventKind",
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
    """组内「源会话 + 源消息 → 已转发目标消息」映射。

    ``source_key`` 是来源 Conversation 的稳定键（``platform:target_id``）。
    消息 ID 只在平台内唯一，同一个 Group 可以包含多个来源平台，因此不能
    只用 ``gid + message_id`` 做键。
    """

    def __init__(self, limit: int = 200):
        self.limit = max(10, int(limit or 200))
        self._data: Dict[
            str, "OrderedDict[tuple[str, str], List[Dict[str, Any]]]"
        ] = {}
        self._sources: Dict[tuple[str, str, str], Dict[str, Any]] = {}

    @staticmethod
    def _key(source_key: str, src_id: str) -> tuple[str, str]:
        return str(source_key), str(src_id)

    @staticmethod
    def _source_key(
        gid: str, source_key: str, src_id: str
    ) -> tuple[str, str, str]:
        return str(gid), str(source_key), str(src_id)

    def remember(
        self,
        gid: str,
        source_key: str,
        src_id: str,
        record: Dict[str, Any],
        source: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not src_id or not record.get("message_id"):
            return
        bucket = self._data.setdefault(gid, OrderedDict())
        key = self._key(source_key, src_id)
        bucket.setdefault(key, []).append(record)
        if source and source.get("message_id"):
            self._sources[self._source_key(gid, source_key, src_id)] = dict(source)
        while len(bucket) > self.limit:
            old_key, _ = bucket.popitem(last=False)
            self._sources.pop(
                self._source_key(gid, old_key[0], old_key[1]), None
            )

    def targets(
        self, gid: str, source_key: str, src_id: str
    ) -> List[Dict[str, Any]]:
        return list(
            self._data.get(gid, {}).get(self._key(source_key, src_id), [])
        )

    def source_record(
        self, gid: str, source_key: str, src_id: str
    ) -> Dict[str, Any]:
        return dict(
            self._sources.get(self._source_key(gid, source_key, src_id)) or {}
        )

    def update_source(
        self,
        gid: str,
        source_key: str,
        src_id: str,
        new_record: Dict[str, Any],
    ) -> None:
        key = self._source_key(gid, source_key, src_id)
        if key in self._sources and new_record.get("message_id"):
            self._sources[key] = dict(new_record)

    def origins_for_target(
        self,
        gid: str,
        target_platform: str,
        target_id: str,
        message_id: str,
    ) -> List[tuple[str, str]]:
        """反向查找：某个已转发目标消息对应的来源消息键。"""
        if not message_id:
            return []
        bucket = self._data.get(str(gid)) or {}
        result: List[tuple[str, str]] = []
        for (source_key, src_id), records in bucket.items():
            for record in records:
                if (
                    str(record.get("platform") or "") == str(target_platform)
                    and str(record.get("target_id") or "") == str(target_id)
                    and str(record.get("message_id") or "") == str(message_id)
                ):
                    result.append((source_key, src_id))
                    break
        return result

    def replace_record(
        self,
        gid: str,
        source_key: str,
        src_id: str,
        old_record: Dict[str, Any],
        new_record: Dict[str, Any],
    ) -> None:
        """编辑降级重发后，把旧目标消息替换为新目标消息。"""
        bucket = self._data.get(gid)
        if not bucket:
            return
        records = bucket.get(self._key(source_key, src_id))
        if not records:
            return
        for index, record in enumerate(records):
            if record == old_record:
                if new_record.get("message_id"):
                    records[index] = new_record
                else:
                    records.pop(index)
                return

    def forget(self, gid: str, source_key: str, src_id: str) -> None:
        bucket = self._data.get(gid)
        if bucket:
            bucket.pop(self._key(source_key, src_id), None)
        self._sources.pop(self._source_key(gid, source_key, src_id), None)

    def forget_group(self, gid: str) -> None:
        gid = str(gid)
        self._data.pop(gid, None)
        for key in [k for k in self._sources if k[0] == gid]:
            self._sources.pop(key, None)

    def clear(self) -> None:
        self._data.clear()
        self._sources.clear()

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
    @staticmethod
    def classify(event: Any) -> Optional[EventKind]:
        """把事件归入 message / recall / edit；命令事件返回 ``None``。"""
        try:
            if event.is_command():
                return None
        except Exception:
            pass
        if Relay.is_recall_event(event):
            return EventKind.RECALL
        if Relay._is_edit_event(event):
            return EventKind.EDIT
        return EventKind.MESSAGE

    async def process(self, event: Any, store: Any) -> bool:
        cfg = self.config_provider()
        if not config_mod.value(cfg, "enabled", True) or not store.global_enabled():
            return False

        kind = self.classify(event)
        if kind is None:
            return False

        conv = conversation_of(event)
        if kind is EventKind.EDIT:
            await self.sync_edit(event, store, cfg, conv)
            return False
        if kind is EventKind.RECALL:
            await self.sync_recall(event, store, cfg, conv)
            return False

        if not conv.is_group_like or not conv.target_id:
            return False

        membership = store.membership(conv)
        group = membership.group
        if not membership.active or group is None or not group.enabled:
            return False

        self_id = str(event.get_self_user_id() or "")
        if self_id and self_id in (conv.source_user_id, conv.display_user_id):
            return False

        message_id = str(event.get("message_id") or "")
        if self.loop_guard.seen(
            conv.source_platform, conv.target_id, message_id
        ):
            return False
        if membership.direction not in ("both", "out"):
            return False
        if not self.limiter.allow(
            group.gid, config_mod.value(cfg, "rate_limit", 30)
        ):
            self.stats["dropped"] += 1
            return False

        segments = await self._build_segments(event, cfg, conv)
        if not segments:
            return False

        targets = [
            endpoint
            for endpoint in group.endpoints
            if endpoint.is_active
            and not endpoint.matches(conv.session_keys)
            and group.direction_for(endpoint) in ("both", "in")
        ]
        if not targets:
            return False

        fallback = self._fallback_text(segments)
        self.stats["received"] += 1
        sent = 0
        source_id = message_id or str(event.get_id() or "")
        source_record = {
            "platform": conv.source_platform,
            "detail_type": conv.send_type or conv.receive_type,
            "target_id": conv.target_id,
            "account_id": conv.account_id,
            "message_id": source_id,
        }
        for endpoint in targets:
            delivery = await self.transport.send(
                Target.from_endpoint(endpoint), segments, fallback
            )
            if delivery is None:
                self.stats["failed"] += 1
                continue
            sent += 1
            self.msgmap.remember(
                group.gid,
                conv.stable_key,
                source_id,
                delivery.as_record(),
                source=source_record,
            )
            self.loop_guard.mark(
                delivery.platform, delivery.target_id, delivery.message_id
            )
        if sent:
            self.stats["forwarded"] += 1
        return sent > 0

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
            else:
                data = normalize_segment_data(seg_type, data)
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
                # 降级占位只保留类型/文件名，不带媒体 URL，避免被平台
                # 自动识别为可点击链接。
                name = str(
                    data.get("file_name")
                    or data.get("filename")
                    or data.get("name")
                    or ""
                ).strip()
                if "://" in name:
                    name = ""
                parts.append(
                    f"[{SEGMENT_LABELS[seg_type]}]{name}"
                    if name
                    else f"[{SEGMENT_LABELS[seg_type]}]"
                )
            else:
                parts.append(f"[{seg_type}]")
        return "".join(parts)

    # ------------------------------------------------------- 编辑 / 撤回
    @staticmethod
    def _semantic_types(event: Any) -> str:
        """汇总事件各层的类型文本（含平台原始类型/原始载荷）。"""
        parts = [
            str(event.get_detail_type() or ""),
            str(event.get_raw_type() or ""),
            str(event.get("sub_type") or ""),
        ]
        for key in (
            "raw_type",
            "yunhu_raw_type",
            "yunhu_user_raw_type",
            "matrix_raw_type",
            "eventType",
            "cmd",
        ):
            try:
                value = event.get(key)
            except Exception:
                value = None
            if value:
                parts.append(str(value))
        try:
            platform = str(event.get_platform() or "")
        except Exception:
            platform = ""
        if platform:
            value = event.get(f"{platform}_raw_type")
            if value:
                parts.append(str(value))
        for key in ("eventType", "raw_type", "cmd"):
            value = find_raw_field(event, key)
            if value and isinstance(value, (str, int)):
                parts.append(str(value))
        return " ".join(parts).lower()

    @staticmethod
    def _is_edit_event(event: Any) -> bool:
        detail = str(event.get_detail_type() or "").lower()
        if detail in EDIT_TYPES:
            return True
        if event.get("matrix_edit") or event.get("edited") is True:
            return True
        if str(event.get_id() or "").startswith("MESSAGE_UPDATE:"):
            return True
        for key in (
            "edit_time",
            "editTime",
            "update_time",
            "updateTime",
            "msg_update_time",
            "msgUpdateTime",
            "modify_time",
            "modifyTime",
        ):
            try:
                if int(find_raw_field(event, key) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        # 语义型 detail_type（如 group_message_edit / channel_message_edited）
        # 没有固定的 EDIT_TYPES 名，继续按关键词识别，保持通知路径兼容。
        text = Relay._semantic_types(event)
        if any(word in text for word in ("edit", "update")):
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
        if detail in RECALL_TYPES:
            return True
        for key in (
            "is_recall",
            "isRecall",
            "delete_time",
            "deleteTime",
            "msg_delete_time",
            "msgDeleteTime",
        ):
            try:
                if int(find_raw_field(event, key) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        text = Relay._semantic_types(event)
        return any(
            word in text
            for word in (
                "recall",
                "retract",
                "delete",
                "redaction",
                "revoke",
                "withdraw",
                "removed",
            )
        )

    @staticmethod
    def message_id_of(event: Any) -> str:
        keys = (
            "recall_message_id",
            "target_message_id",
            "matrix_redacted_event_id",
            "matrix_original_event_id",
            "redacts",
            "msg_id",
            "msgId",
            "messageId",
            "recallMsgId",
            "targetMsgId",
            "targetMessageId",
            "message_id",
        )
        for key in keys:
            if event.get(key):
                return str(event[key])
        raw_value = find_raw_field(event, keys)
        if raw_value:
            return str(raw_value)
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
        membership = store.membership(conv)
        group = membership.group
        if not membership.active or group is None or not group.enabled:
            return None
        if membership.direction not in ("both", "out"):
            return None
        return conv, membership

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
        conv, membership = context
        src_id = self.message_id_of(event)
        if not src_id:
            return
        records = self.msgmap.targets(
            membership.gid, conv.stable_key, src_id
        )
        if not records:
            # 目标平台上撤回的是本模块转发过去的消息（例如转发到云湖的
            # 机器人消息被撤回）：反向找到原始消息与其它目标一并撤回。
            origins = self.msgmap.origins_for_target(
                membership.gid,
                conv.source_platform,
                conv.target_id,
                src_id,
            )
            if not origins:
                return
            recalled_any = False
            for origin_key, origin_id in origins:
                source = self.msgmap.source_record(
                    membership.gid, origin_key, origin_id
                )
                if source.get("message_id"):
                    result = await self.transport.recall(
                        Delivery.from_record(source)
                    )
                    if result.notice is not None:
                        self.loop_guard.mark(
                            result.notice.platform,
                            result.notice.target_id,
                            result.notice.message_id,
                        )
                    recalled_any = True
                for record in self.msgmap.targets(
                    membership.gid, origin_key, origin_id
                ):
                    if (
                        str(record.get("platform") or "")
                        == conv.source_platform
                        and str(record.get("target_id") or "")
                        == conv.target_id
                        and str(record.get("message_id") or "") == src_id
                    ):
                        continue
                    result = await self.transport.recall(
                        Delivery.from_record(record)
                    )
                    if result.notice is not None:
                        self.loop_guard.mark(
                            result.notice.platform,
                            result.notice.target_id,
                            result.notice.message_id,
                        )
                    recalled_any = True
                self.msgmap.forget(
                    membership.gid, origin_key, origin_id
                )
            if recalled_any:
                self.stats["recall"] += 1
            return

        for record in records:
            result = await self.transport.recall(Delivery.from_record(record))
            if result.notice is not None:
                self.loop_guard.mark(
                    result.notice.platform,
                    result.notice.target_id,
                    result.notice.message_id,
                )
        self.msgmap.forget(membership.gid, conv.stable_key, src_id)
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
        conv, membership = context
        src_id = self.message_id_of(event)
        if not src_id:
            return
        records = self.msgmap.targets(
            membership.gid, conv.stable_key, src_id
        )
        origins = []
        if not records:
            # 目标平台上编辑的是本模块转发过去的消息：反向定位原始消息
            # 与其它转发目标并同步编辑。
            origins = self.msgmap.origins_for_target(
                membership.gid,
                conv.source_platform,
                conv.target_id,
                src_id,
            )
            if not origins:
                return
        text = self._edited_text(event, cfg)
        if not text:
            return

        if origins:
            changed = False
            for origin_key, origin_id in origins:
                source = self.msgmap.source_record(
                    membership.gid, origin_key, origin_id
                )
                if source.get("message_id"):
                    result = await self.transport.edit(
                        Delivery.from_record(source), text
                    )
                    if result.resent is not None:
                        self.loop_guard.mark(
                            result.resent.platform,
                            result.resent.target_id,
                            result.resent.message_id,
                        )
                        self.msgmap.update_source(
                            membership.gid,
                            origin_key,
                            origin_id,
                            result.resent.as_record(),
                        )
                    changed = True
                for record in self.msgmap.targets(
                    membership.gid, origin_key, origin_id
                ):
                    if (
                        str(record.get("platform") or "")
                        == conv.source_platform
                        and str(record.get("target_id") or "")
                        == conv.target_id
                        and str(record.get("message_id") or "") == src_id
                    ):
                        continue
                    result = await self.transport.edit(
                        Delivery.from_record(record), text
                    )
                    if result.resent is not None:
                        self.loop_guard.mark(
                            result.resent.platform,
                            result.resent.target_id,
                            result.resent.message_id,
                        )
                        self.msgmap.replace_record(
                            membership.gid,
                            origin_key,
                            origin_id,
                            record,
                            result.resent.as_record(),
                        )
                    changed = True
            if changed:
                self.stats["edit"] += 1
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
                    membership.gid,
                    conv.stable_key,
                    src_id,
                    record,
                    result.resent.as_record(),
                )
        self.stats["edit"] += 1

    @classmethod
    def _raw_value_text(cls, value: Any) -> str:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, dict):
            for key in ("text", "body", "markdown", "html", "content"):
                if key in value:
                    text = cls._raw_value_text(value.get(key))
                    if text:
                        return text
        return ""

    @classmethod
    def _raw_edited_text(cls, event: Any) -> str:
        nodes = list(iter_raw_dicts(event))
        for keys in (
            (
                "new_text",
                "edited_text",
                "new_content",
                "newContent",
                "m.new_content",
                "new_message",
                "newMessage",
                "updated_content",
                "updatedContent",
            ),
            ("content", "text"),
        ):
            for node in nodes:
                for key in keys:
                    if key in node:
                        text = cls._raw_value_text(node.get(key))
                        if text:
                            return text
        return ""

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
            text = self._raw_edited_text(event)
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
