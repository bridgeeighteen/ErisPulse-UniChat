"""统一身份解析（UniBind + 自定义 resolver）。

对外只有 ``IdentityResolver`` 一个 interface：
``resolve(platform, user_id, nickname, use_unibind) -> Identity``。

实现负责：

- 先询问显式注册的自定义 resolver；
- 再调用 ErisPulse-UniBind 的真实公开接口：
  ``resolve(platform, user_id) -> aid``，再 ``get_user(aid)`` 取昵称；
- 失败自动降级为平台昵称；
- 使用有界 TTL 缓存；
- 通过 ``on_cleanup`` 释放已卸载模块注册的 resolver，避免持有失效实例。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_TTL = 300
DEFAULT_CACHE_SIZE = 2048


@dataclass(frozen=True)
class Identity:
    uid: str = ""
    nickname: str = ""


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _pick_uid(data: Dict[str, Any]) -> str:
    # ``aid`` 是 ErisPulse-UniBind 的字段名；其余键用于自定义 resolver 兼容。
    for key in ("uid", "aid", "unified_id", "identity_id", "bind_id", "bind_uid"):
        value = data.get(key)
        if value:
            return _as_str(value)
    return ""


def _pick_nickname(data: Dict[str, Any]) -> str:
    for key in ("nickname", "unified_nickname", "display_name", "name"):
        value = data.get(key)
        if value:
            return _as_str(value)
    return ""


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


class _IdentityCache:
    def __init__(self, ttl: int = DEFAULT_TTL, limit: int = DEFAULT_CACHE_SIZE):
        self.ttl = max(1, int(ttl))
        self.limit = max(1, int(limit))
        self._data: "OrderedDict[str, Tuple[float, Identity]]" = OrderedDict()

    def get(self, key: str) -> Optional[Identity]:
        item = self._data.get(key)
        if item is None:
            return None
        created_at, value = item
        if time.time() - created_at > self.ttl:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def set(self, key: str, value: Identity) -> None:
        self._data[key] = (time.time(), value)
        self._data.move_to_end(key)
        while len(self._data) > self.limit:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()


class IdentityResolver:
    """统一身份解析，一个 interface 服务前缀、权限和归属。"""

    def __init__(
        self,
        ttl: int = DEFAULT_TTL,
        limit: int = DEFAULT_CACHE_SIZE,
        manage_cleanup: bool = True,
    ):
        self._cache = _IdentityCache(ttl, limit)
        self._resolvers: Dict[str, List[Callable[..., Any]]] = {}
        self._manage_cleanup = manage_cleanup

    # ------------------------------------------------------------ 注册/清理
    def register(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        if not callable(fn):
            raise TypeError("identity resolver must be callable")
        owner = ""
        if self._manage_cleanup:
            try:
                from ErisPulse.runtime import on_cleanup

                owner = on_cleanup(self._drop_owner)
            except Exception:
                owner = ""
        bucket = self._resolvers.setdefault(owner, [])
        if fn not in bucket:
            bucket.append(fn)
        return fn

    def _drop_owner(self, owner: str) -> None:
        self._resolvers.pop(owner, None)

    def clear_resolvers(self) -> None:
        self._resolvers.clear()
        if self._manage_cleanup:
            try:
                from ErisPulse.runtime import off_cleanup

                off_cleanup(self._drop_owner)
            except Exception:
                pass

    def clear_cache(self) -> None:
        self._cache.clear()

    def clear(self) -> None:
        self.clear_resolvers()
        self.clear_cache()

    # ------------------------------------------------------------ 解析
    def _all_resolvers(self) -> List[Callable[..., Any]]:
        resolvers: List[Callable[..., Any]] = []
        for bucket in list(self._resolvers.values()):
            resolvers.extend(bucket)
        return resolvers

    @staticmethod
    async def _from_unibind(sdk: Any, platform: str, user_id: str) -> Optional[Identity]:
        try:
            module = getattr(sdk, "UniBind", None)
        except Exception:
            return None
        if module is None:
            return None

        resolve = getattr(module, "resolve", None)
        if callable(resolve):
            try:
                aid = await _maybe_await(resolve(platform, user_id))
            except Exception:
                aid = None
            if isinstance(aid, dict):
                return Identity(_pick_uid(aid), _pick_nickname(aid))
            if aid:
                uid = _as_str(aid)
                nickname = ""
                get_user = getattr(module, "get_user", None)
                if callable(get_user):
                    try:
                        user = await _maybe_await(get_user(uid))
                        if isinstance(user, dict):
                            nickname = _pick_nickname(user)
                    except Exception:
                        pass
                return Identity(uid, nickname)

        # 兼容旧版 / 其它实现的 dict 返回接口。真实 UniBind 1.0.0 走上面的
        # resolve + get_user 分支。
        for name in (
            "get_unified_identity",
            "get_identity",
            "resolve_identity",
            "get_binding",
        ):
            fn = getattr(module, name, None)
            if not callable(fn):
                continue
            try:
                data = await _maybe_await(fn(platform, user_id))
            except TypeError:
                try:
                    data = await _maybe_await(fn(user_id, platform=platform))
                except Exception:
                    continue
            except Exception:
                continue
            if isinstance(data, dict) and data:
                return Identity(_pick_uid(data), _pick_nickname(data))
        return None

    async def resolve(
        self,
        sdk: Any,
        platform: str,
        user_id: str,
        nickname: str = "",
        use_unibind: bool = True,
    ) -> Identity:
        cache_key = f"{int(bool(use_unibind))}:{platform}:{user_id}"
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        info = Identity("", nickname or "")
        if use_unibind:
            for resolver in self._all_resolvers():
                try:
                    candidate = await _maybe_await(resolver(platform, user_id))
                except Exception:
                    continue
                if isinstance(candidate, dict) and candidate:
                    info = Identity(
                        _pick_uid(candidate),
                        _pick_nickname(candidate) or info.nickname,
                    )
                    break
            else:
                unibind = await self._from_unibind(sdk, platform, user_id)
                if unibind is not None:
                    info = Identity(
                        unibind.uid,
                        unibind.nickname or info.nickname,
                    )

        self._cache.set(cache_key, info)
        return info


# ---------------------------------------------------------------- 模块级接口
default_resolver = IdentityResolver()


def register_identity_resolver(fn: Callable[..., Any]) -> Callable[..., Any]:
    """注册统一身份解析器；注册方卸载时自动移除。"""
    return default_resolver.register(fn)


async def identity_of(
    sdk: Any,
    platform: str,
    user_id: str,
    use_unibind: bool = True,
    nickname: str = "",
) -> Identity:
    """模块级便捷入口，供 Relay / Core 使用。"""
    return await default_resolver.resolve(
        sdk, platform, user_id, nickname, use_unibind
    )


def identity_key(platform: str, user_id: str, uid: str = "") -> str:
    """身份键：优先统一 ID，回退 ``platform:user_id``。"""
    return f"uid:{uid}" if uid else f"{platform}:{user_id}"
