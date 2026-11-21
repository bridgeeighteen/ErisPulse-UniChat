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
from typing import Any, Dict, Iterable, Tuple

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


def _event_get(event: Any, key: str, default: Any = None) -> Any:
    try:
        return event.get(key, default)
    except Exception:
        return default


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

        inferred = infer_receive_type(event, platform)
        if inferred:
            return str(inferred)
    except Exception:
        pass

    detail = _as_str(_event_get(event, "detail_type", ""))
    if detail in SOURCE_KINDS or detail in ("private", "user"):
        return detail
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


def session_keys_of(event: Any) -> Tuple[str, ...]:
    return conversation_of(event).session_keys


def endpoint_matches(endpoint: Dict[str, Any], keys: Iterable[str]) -> bool:
    """判断组内 endpoint 是否属于给定会话键集合。"""
    wanted = {str(key) for key in keys if key}
    if not wanted:
        return False
    candidates = endpoint_keys(endpoint)
    return bool(wanted.intersection(candidates))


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
