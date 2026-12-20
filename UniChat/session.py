"""稳定的会话身份（Conversation）。

这是 UniChat 中唯一把 ErisPulse 事件翻译成「会话」的模块。

设计要点：

- 会话键以 ``platform:target_id`` 为主键，跨 message / notice 稳定。
  许多平台的撤回、编辑通知使用语义型 ``detail_type``（如
  ``group_message_delete``、``message_edit``），直接用
  ``Event.get_session_id()`` 会得到与消息事件不同的键。
- 同时保留旧的 ``platform:detail_type:target_id`` 与
  ``platform:receive_type:target_id`` 作为别名，兼容既有数据。
- UniBind 的 ``unibind_original`` 表示「强制替换前的原始平台身份」。
  路由必须使用原始平台，展示才使用替换后的身份。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Tuple

# 参与互通的接收类型（群组 / 频道类）
SOURCE_KINDS = ("group", "channel", "guild", "thread")

_ID_FIELDS = (
    ("group_id", "group"),
    ("channel_id", "channel"),
    ("guild_id", "guild"),
    ("thread_id", "thread"),
    ("user_id", "private"),
)

_SEND_TYPE_FALLBACK = {"private": "user", "user": "user"}

_RAW_ROOT_KEYS = ("raw_event", "raw", "original_event")


def _event_get(event: Any, key: str, default: Any = None) -> Any:
    try:
        return event.get(key, default)
    except Exception:
        return default


def _raw_roots(event: Any):
    """收集事件携带的平台原始数据（``{platform}_raw`` 等）根节点。"""
    roots = []
    seen_ids = set()

    keys = list(_RAW_ROOT_KEYS)
    try:
        for key in event.keys():
            if isinstance(key, str) and key.endswith("_raw") and key not in keys:
                keys.append(key)
    except Exception:
        pass
    try:
        platform = str(event.get_platform() or "")
    except Exception:
        platform = str(_event_get(event, "platform", "") or "")
    if platform:
        raw_key = f"{platform}_raw"
        if raw_key not in keys:
            keys.append(raw_key)
    elif isinstance(event, dict):
        for key in event:
            if isinstance(key, str) and key.endswith("_raw") and key not in keys:
                keys.append(key)
    for key in keys:
        value = _event_get(event, key)
        if isinstance(value, dict) and value and id(value) not in seen_ids:
            seen_ids.add(id(value))
            roots.append(value)
    return roots


def _iter_raw_dicts(root: Any, max_depth: int = 6):
    """广度优先遍历原始数据中的字典，优先靠近根节点的字段。"""
    queue = [(root, 0)]
    visited = set()
    while queue:
        current, depth = queue.pop(0)
        if not isinstance(current, dict) or id(current) in visited:
            continue
        visited.add(id(current))
        yield current
        if depth >= max_depth:
            continue
        for value in current.values():
            if isinstance(value, dict):
                queue.append((value, depth + 1))
            elif isinstance(value, list):
                for item in value[:20]:
                    if isinstance(item, dict):
                        queue.append((item, depth + 1))


def iter_raw_dicts(event: Any):
    """遍历事件原始载荷中的全部字典（靠近根节点的优先）。"""
    for root in _raw_roots(event):
        yield from _iter_raw_dicts(root)


def find_raw_field(event: Any, keys, default: Any = None) -> Any:
    """在平台原始事件中按字段名优先级查找非空值。

    部分适配器（例如云湖）会把无法映射的通知包装成通用未知事件，
    只在 ``{platform}_raw`` 中保留原始载荷。撤回/编辑同步需要从原始
    载荷恢复目标会话和源消息 ID。
    """
    if isinstance(keys, str):
        keys = (keys,)
    for node in iter_raw_dicts(event):
        for key in keys:
            try:
                value = node.get(key)
            except Exception:
                continue
            if value not in (None, ""):
                return value
    return default


def raw_receive_type(event: Any) -> str:
    """从原始事件的 chatType / chat_type 推断标准会话类型。"""
    value = None
    for key in ("chatType", "chat_type"):
        value = _event_get(event, key)
        if value not in (None, ""):
            break
    if value in (None, ""):
        value = find_raw_field(event, ("chatType", "chat_type"))
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in SOURCE_KINDS:
            return lowered
        if lowered in ("private", "user", "bot", "1", "3"):
            return "private"
        if lowered == "channel":
            return "channel"
        if lowered == "2":
            return "group"
    if isinstance(value, int) and not isinstance(value, bool):
        # 云湖 chat_type：1=用户 2=群聊 3=机器人会话
        if value == 2:
            return "group"
        if value in (1, 3):
            return "private"
    return ""


def _get_method(event: Any, name: str, default: Any = None) -> Any:
    """读取 Event 包装类的无参方法（或普通属性）。"""
    try:
        value = getattr(event, name)
    except Exception:
        return default
    if callable(value):
        try:
            return value()
        except Exception:
            return default
    return value if value is not None else default


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value)
    return text if text else default


def _infer_receive_type(event: Any, platform: str) -> str:
    try:
        from ErisPulse.Core.Event import infer_receive_type

        inferred = str(infer_receive_type(event, platform) or "")
        if inferred in SOURCE_KINDS or inferred in ("private", "user"):
            return inferred
    except Exception:
        pass

    detail = _as_str(_event_get(event, "detail_type", ""))
    if detail in SOURCE_KINDS or detail in ("private", "user"):
        return detail
    raw_type = raw_receive_type(event)
    if raw_type:
        return raw_type
    # 语义型通知（撤回/编辑）常带发送者 user_id，但目标群/频道 ID 可能只
    # 存在于原始载荷或 chatId 等平台字段中；先判断非私聊目标，避免被
    # user_id 误判为 private 导致稳定会话键不匹配。
    for field, receive_type in _ID_FIELDS[:-1]:
        if _event_get(event, field):
            return receive_type
    for key in (
        "group_id",
        "groupId",
        "chatId",
        "chat_id",
        "recvId",
        "recv_id",
        "room_id",
        "matrix_room_id",
        "channel_id",
        "channelId",
    ):
        value = _event_get(event, key)
        if value in (None, ""):
            value = find_raw_field(event, key)
        if value not in (None, ""):
            return "channel" if "channel" in key.lower() else "group"
    for field, receive_type in _ID_FIELDS:
        if _event_get(event, field):
            return receive_type
    return detail


def _send_type_of(receive_type: str, platform: str) -> str:
    try:
        from ErisPulse.Core.Event import convert_to_send_type

        converted = convert_to_send_type(receive_type, platform)
        if converted:
            return str(converted)
    except Exception:
        pass
    return _SEND_TYPE_FALLBACK.get(receive_type, receive_type)


def _target_id(event: Any, receive_type: str, detail_type: str, platform: str) -> str:
    """取目标会话 ID，优先标准 ID 字段，再退回 Event.get_target_id()。

    部分适配器把频道 ID 放在 ``group_id``（如 Discord），所以不能仅依赖
    ``get_id_field``。thread 事件优先 ``thread_id``，避免被 group_id 抢先。
    """
    if detail_type == "thread" or receive_type == "thread":
        value = _event_get(event, "thread_id")
        if value:
            return str(value)

    try:
        from ErisPulse.Core.Event import get_id_field

        field = get_id_field(receive_type, platform)
        value = _event_get(event, field)
        if value:
            return str(value)
    except Exception:
        pass

    # 兼容语义通知（撤回/编辑）与未知事件包装：撤回通知可能带发送者
    # user_id，而真正的群/频道目标只存在于 chatId/chat_id 或平台原始
    # 载荷中；必须在 Event.get_target_id() 之前读取，避免被 user_id
    # 误判为私聊目标。
    if detail_type == "thread" or receive_type == "thread":
        raw_keys = ("thread_id", "threadId", "root_id", "rootId")
    else:
        raw_keys = {
            "group": (
                "group_id",
                "groupId",
                "chatId",
                "chat_id",
                "recvId",
                "recv_id",
                "room_id",
                "matrix_room_id",
                "channel_id",
            ),
            "channel": (
                "channel_id",
                "channelId",
                "chat_id",
                "chatId",
                "recvId",
                "recv_id",
                "room_id",
            ),
            "guild": ("guild_id", "guildId", "chat_id", "chatId"),
            "thread": ("thread_id", "threadId"),
            "private": ("user_id", "userId", "chat_id", "chatId", "recvId", "recv_id"),
            "user": ("user_id", "userId", "chat_id", "chatId", "recvId", "recv_id"),
        }.get(
            receive_type,
            ("group_id", "chatId", "chat_id", "recvId", "recv_id", "room_id"),
        )
    if receive_type in ("private", "user"):
        # 云湖撤回/私聊事件可能在原始载荷里带 chat_id（群聊撤回时即使
        # detail_type 被误标为 private，也必须用 chat_id 而不是发送者 user_id）。
        raw_chat = find_raw_field(
            event, ("chat_id", "chatId", "recv_id", "recvId")
        )
        if raw_chat not in (None, ""):
            return str(raw_chat)
    for key in raw_keys:
        value = _event_get(event, key)
        if value not in (None, ""):
            return str(value)
    value = find_raw_field(event, raw_keys)
    if value:
        return str(value)

    value = _get_method(event, "get_target_id", "")
    if value:
        return str(value)

    for field, _ in _ID_FIELDS:
        value = _event_get(event, field)
        if value:
            return str(value)
    return ""


@dataclass(frozen=True)
class Conversation:
    """一个事件所属的会话，以及转发所需的全部稳定信息。"""

    source_platform: str
    display_platform: str
    receive_type: str
    send_type: str
    target_id: str
    account_id: str
    source_user_id: str
    display_user_id: str
    nickname: str
    detail_type: str

    @property
    def is_group_like(self) -> bool:
        return self.receive_type in SOURCE_KINDS

    @property
    def stable_key(self) -> str:
        return f"{self.source_platform}:{self.target_id}"

    @property
    def legacy_key(self) -> str:
        return f"{self.source_platform}:{self.detail_type}:{self.target_id}"

    @property
    def receive_key(self) -> str:
        return f"{self.source_platform}:{self.receive_type}:{self.target_id}"

    @property
    def session_keys(self) -> Tuple[str, ...]:
        keys = [self.stable_key]
        for key in (self.legacy_key, self.receive_key):
            if key not in keys:
                keys.append(key)
        return tuple(keys)

    @property
    def display_label(self) -> str:
        return f"{self.display_platform}:{self.target_id}"


def conversation_of(event: Any) -> Conversation:
    """把任意 ErisPulse 事件翻译成 ``Conversation``。"""
    display_platform = _as_str(_get_method(event, "get_platform", ""))
    display_user_id = _as_str(_get_method(event, "get_user_id", ""))

    original = _event_get(event, "unibind_original")
    if isinstance(original, dict):
        source_platform = _as_str(original.get("platform"), display_platform)
        source_user_id = _as_str(original.get("user_id"), display_user_id)
    else:
        source_platform = display_platform
        source_user_id = display_user_id

    detail_type = _as_str(
        _get_method(event, "get_detail_type", ""),
        _as_str(_event_get(event, "detail_type", "")),
    )
    receive_type = _infer_receive_type(event, display_platform) or detail_type
    send_type = _send_type_of(receive_type, display_platform)
    target_id = _target_id(event, receive_type, detail_type, display_platform)
    account_id = _as_str(_get_method(event, "get_self_account_id", ""))
    nickname = _as_str(
        _get_method(event, "get_user_nickname", ""),
        display_user_id,
    )

    return Conversation(
        source_platform=source_platform,
        display_platform=display_platform,
        receive_type=receive_type,
        send_type=send_type,
        target_id=target_id,
        account_id=account_id,
        source_user_id=source_user_id,
        display_user_id=display_user_id,
        nickname=nickname,
        detail_type=detail_type,
    )


def endpoint_keys(endpoint: Dict[str, Any]) -> Tuple[str, ...]:
    """兼容新旧存储格式，返回 endpoint 的全部会话键。"""
    keys = []
    for key in endpoint.get("session_keys") or []:
        key = _as_str(key)
        if key and key not in keys:
            keys.append(key)
    platform = _as_str(endpoint.get("platform"))
    target_id = _as_str(endpoint.get("target_id"))
    detail_type = _as_str(endpoint.get("detail_type"))
    for key in (
        _as_str(endpoint.get("session")),
        f"{platform}:{target_id}" if platform and target_id else "",
        f"{platform}:{detail_type}:{target_id}" if platform and detail_type and target_id else "",
    ):
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)
