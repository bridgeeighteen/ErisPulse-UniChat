"""ErisPulse-UniChat：跨平台会话互通模块。"""

from __future__ import annotations

__version__ = "0.9.1.post2"

__all__ = ["Main", "__version__"]


def __getattr__(name: str):
    # 延迟导入入口类：让 session / groups / transport 等纯逻辑模块可以在
    # 未安装 ErisPulse 的环境中单独导入和测试。
    if name == "Main":
        from .Core import Main

        return Main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
