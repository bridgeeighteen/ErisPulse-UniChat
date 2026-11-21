"""Dashboard / HTTP API 鉴权。

一个 interface：``authorize(host, request, require_admin)``。

策略：

- 只接受标准 ``Authorization: Bearer <token>``；
- 配置了 ``dashboard_token`` 时，精确匹配即通过（常数时间比较）；
- 未配置或未命中时，尝试 Dashboard 的令牌解析：
  - 读操作：任意有效 Dashboard 令牌；
  - 写操作：仅 admin 角色；
- 没有 Dashboard 可借力、也没有配置令牌时：
  - 读操作允许任意非空 Bearer；
  - 写操作拒绝（必须显式配置 ``dashboard_token``）。
"""

from __future__ import annotations

import hmac
from typing import Any, Optional


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _cfg_value(host: Any, name: str, default: Any = None) -> Any:
    cfg: Any = None
    getter = getattr(host, "_cfg", None)
    if callable(getter):
        try:
            cfg = getter()
        except Exception:
            cfg = None
    if cfg is None:
        try:
            cfg = host.cfg
        except Exception:
            cfg = None
    if isinstance(cfg, dict):
        return cfg.get(name, default)
    return getattr(cfg, name, default)


def _bearer_token(request: Any) -> str:
    try:
        raw = request.headers.get("Authorization", "") or ""
    except Exception:
        return ""
    scheme, separator, token = str(raw).partition(" ")
    if not separator or scheme.lower() != "bearer":
        return ""
    return token.strip()


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


async def _dashboard_access(
    host: Any, token: str, request: Any, require_admin: bool
) -> Optional[bool]:
    """返回 True/False 表示 Dashboard 明确裁决；None 表示无法判断。"""
    try:
        dashboard = getattr(host.sdk, "Dashboard", None)
    except Exception:
        dashboard = None
    if dashboard is None:
        return None

    resolver = getattr(dashboard, "_resolve_access", None)
    if callable(resolver):
        try:
            result = await _maybe_await(resolver(token))
        except Exception:
            result = None
        if isinstance(result, tuple) and len(result) >= 2 and result[0]:
            role = _as_str(result[1]).lower()
            if require_admin:
                return role == "admin"
            return True
        # Dashboard 在场且给出了解析器：无效令牌就是拒绝，不能回退到
        # “任意非空 Bearer 可读”。
        return False

    verifier = getattr(dashboard, "verify_request", None)
    if callable(verifier):
        try:
            valid = await _maybe_await(verifier(request))
        except Exception:
            valid = False
        # 旧版 Dashboard 没有公开的角色接口：只能证明令牌有效，
        # 不能证明它是 admin，因此只允许读。
        return (not require_admin) if valid else False
    return None


async def authorize(host: Any, request: Any, require_admin: bool = False) -> bool:
    token = _bearer_token(request)
    if not token:
        return False

    expected = _as_str(_cfg_value(host, "dashboard_token", "")).strip()
    if expected and hmac.compare_digest(token, expected):
        return True

    decision = await _dashboard_access(host, token, request, require_admin)
    if decision is not None:
        return decision

    if expected:
        return False
    # 没有配置令牌、也没有 Dashboard 可验证：只允许读。
    return not require_admin
