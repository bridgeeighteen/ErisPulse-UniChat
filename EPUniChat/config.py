"""UniChat 配置。

使用 ErisPulse 声明式配置（``BaseConfig`` + ``ConfigClass``），同时保留
``live()`` / ``load()`` 兼容入口。所有读取都会做安全类型转换，避免用户在
config.toml 中写错类型后在每条消息上抛异常。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

try:  # 允许在未安装 ErisPulse 的纯单元测试环境中导入本模块
    from ErisPulse.Core.Bases import BaseConfig
except Exception:  # pragma: no cover - 由运行时保证
    BaseConfig = object  # type: ignore[assignment,misc]

DEFAULT_SEGMENTS = ["text", "image", "audio", "video", "file"]

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "rate_limit": 30,
    "max_groups": 20,
    "prefix_template": "[{platform}|{nickname}] ",
    "forward_segments": list(DEFAULT_SEGMENTS),
    "drop_mentions": True,
    "max_text_len": 2000,
    "use_unibind": True,
    "require_approve": True,
    "msgmap_size": 200,
    "dashboard_token": "",
}


def _description(text: str) -> Dict[str, str]:
    return {"description": text}


@dataclass
class UniChatConfig(BaseConfig):
    enabled: bool = field(
        default=True,
        metadata=_description("模块级开关"),
    )
    rate_limit: int = field(
        default=30,
        metadata=_description("每组每分钟最多转发条数（0 不限制）"),
    )
    max_groups: int = field(
        default=20,
        metadata=_description("最多可创建的互通组数量"),
    )
    prefix_template: str = field(
        default="[{platform}|{nickname}] ",
        metadata=_description("来源前缀，可用 {platform} / {nickname} / {user_id}"),
    )
    forward_segments: List[str] = field(
        default_factory=lambda: list(DEFAULT_SEGMENTS),
        metadata=_description("允许转发的消息段类型"),
    )
    drop_mentions: bool = field(
        default=True,
        metadata=_description("剥离 mention / reply 段"),
    )
    max_text_len: int = field(
        default=2000,
        metadata=_description("单条文本段最大长度（0 不截断）"),
    )
    use_unibind: bool = field(
        default=True,
        metadata=_description("尝试经 ErisPulse-UniBind 解析统一身份"),
    )
    require_approve: bool = field(
        default=True,
        metadata=_description("加入组是否需要创建者审批"),
    )
    msgmap_size: int = field(
        default=200,
        metadata=_description("每组消息映射容量（编辑/撤回同步用）"),
    )
    dashboard_token: str = field(
        default="",
        metadata={
            "description": "Dashboard API 令牌；为空时借用 Dashboard 登录令牌",
            "secret": True,
        },
    )


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
    return default


def _as_int(value: Any, default: int, minimum: int = 0) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, parsed)


def _as_text(value: Any, default: str) -> str:
    if value is None:
        return default
    if isinstance(value, (dict, list, tuple, set)):
        return default
    return str(value)


def _as_segments(value: Any) -> List[str]:
    if not isinstance(value, (list, tuple, set)):
        return list(DEFAULT_SEGMENTS)
    result = [str(item) for item in value if isinstance(item, str) and item]
    return result or list(DEFAULT_SEGMENTS)


def _merge(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    return {
        "enabled": _as_bool(raw.get("enabled"), True),
        "rate_limit": _as_int(raw.get("rate_limit"), 30, 0),
        "max_groups": _as_int(raw.get("max_groups"), 20, 0),
        "prefix_template": _as_text(
            raw.get("prefix_template"), "[{platform}|{nickname}] "
        ),
        "forward_segments": _as_segments(raw.get("forward_segments")),
        "drop_mentions": _as_bool(raw.get("drop_mentions"), True),
        "max_text_len": _as_int(raw.get("max_text_len"), 2000, 0),
        "use_unibind": _as_bool(raw.get("use_unibind"), True),
        "require_approve": _as_bool(raw.get("require_approve"), True),
        "msgmap_size": _as_int(raw.get("msgmap_size"), 200, 10),
        "dashboard_token": _as_text(raw.get("dashboard_token"), ""),
    }


def _read(sdk: Any) -> Any:
    try:
        return sdk.config.getConfig("UniChat") or {}
    except Exception:
        return {}


def live(sdk: Any) -> UniChatConfig:
    """实时读取配置；缺省/非法项使用安全默认值。"""
    return UniChatConfig(**_merge(_read(sdk)))


def load(sdk: Any) -> UniChatConfig:
    """读取配置；缺失的键写回配置文件。"""
    raw = _read(sdk)
    if not isinstance(raw, dict):
        raw = {}
    missing = {key: value for key, value in DEFAULTS.items() if key not in raw}
    if missing:
        try:
            sdk.config.setConfig("UniChat", {**raw, **missing})
        except Exception:
            pass
    return live(sdk)


def value(cfg: Any, name: str, default: Any = None) -> Any:
    """同时支持 dataclass 与 dict 的读取，供过渡期使用。"""
    if isinstance(cfg, dict):
        return cfg.get(name, default)
    return getattr(cfg, name, default)
