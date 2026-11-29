"""旧版 ErisPulse 兼容修补。

ErisPulse 2.10.0 - 2.10.2 的初始化器虽然把 ``ModuleLoader`` 注入到了
``sdk._module_loader``，却没有把 SDK 实例回绑到 ``ModuleManager``。
因此 ``sdk.module.reload("UniChat")`` 会在入口处直接判定
“SDK 尚未初始化模块加载器”并返回 ``False``，只能重启进程才能加载新代码。

本模块只做一件事：检测到该状态时调用框架公开的
``ModuleManager.set_sdk_ref()`` 补上引用，让热重载恢复可用。
新版框架已经自行完成绑定，此函数是幂等 no-op。
"""

from __future__ import annotations

from typing import Any, Optional

# 已知受影响版本的上界说明（仅用于日志，不做严格版本比较）
_LEGACY_RANGE = "2.10.0 - 2.10.2"


def _log(logger: Any, level: str, message: str) -> None:
    if logger is None:
        return
    try:
        getattr(logger, level)(message)
    except Exception:
        pass


def ensure_module_reload(sdk: Any, logger: Optional[Any] = None) -> bool:
    """修复旧版框架的模块热重载引用。

    :param sdk: ErisPulse SDK 实例
    :param logger: 可选日志对象
    :return: 是否执行了修复（``True`` 表示本次补绑成功）
    """
    try:
        manager = getattr(sdk, "module", None)
    except Exception as exc:
        _log(logger, "debug", f"检查模块热重载支持失败: {exc}")
        return False
    if manager is None:
        return False

    try:
        if getattr(manager, "_sdk", None) is not None:
            return False
    except Exception:
        return False

    setter = getattr(manager, "set_sdk_ref", None)
    if not callable(setter):
        return False

    try:
        repaired = bool(setter(sdk))
    except Exception as exc:
        _log(logger, "debug", f"补绑模块管理器 SDK 引用失败: {exc}")
        return False
    if not repaired:
        return False

    _log(
        logger,
        "warning",
        "检测到 ErisPulse "
        f"{_LEGACY_RANGE} 的已知问题：模块管理器未绑定 SDK，"
        "导致 sdk.module.reload() 恒返回 False。已自动补绑，"
        "热重载现已可用；建议升级到 ErisPulse>=2.10.3。",
    )
    return True
