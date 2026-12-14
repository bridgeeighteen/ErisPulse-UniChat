"""消息发送 transport。

把「目标 + 消息段」翻译成 ErisPulse Send DSL 调用，并统一处理：

- 适配器缺失 / Send 缺失（返回 ``None``，不让 Relay 崩溃）
- 目标账户选择（``Using`` 使用目标 endpoint 记录的账户）
- ``Raw_ob12`` 失败后的纯文本回退
- 标准响应解析、message_id 提取
- ``Edit`` / ``Recall`` 不支持时的降级发送
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

RECALL_NOTICE = "（对方撤回了一条消息）"
EDIT_MARK = "*（已编辑）*"


@dataclass(frozen=True)
class Target:
    platform: str
    detail_type: str
    target_id: str
    account_id: str = ""

    @classmethod
    def from_endpoint(cls, endpoint: Any) -> "Target":
        def value(name: str, default: Any = "") -> Any:
            if isinstance(endpoint, dict):
                return endpoint.get(name, default)
            return getattr(endpoint, name, default)

        return cls(
            platform=str(value("platform") or ""),
            detail_type=str(value("detail_type") or "group"),
            target_id=str(value("target_id") or ""),
            account_id=str(value("account_id") or ""),
        )


@dataclass(frozen=True)
class Delivery:
    platform: str
    detail_type: str
    target_id: str
    account_id: str
    message_id: str

    def as_record(self) -> Dict[str, str]:
        return {
            "platform": self.platform,
            "detail_type": self.detail_type,
            "target_id": self.target_id,
            "account_id": self.account_id,
            "message_id": self.message_id,
        }

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "Delivery":
        return cls(
            platform=str(record.get("platform") or ""),
            detail_type=str(record.get("detail_type") or "group"),
            target_id=str(record.get("target_id") or ""),
            account_id=str(record.get("account_id") or ""),
            message_id=str(record.get("message_id") or ""),
        )

    def to_target(self) -> Target:
        return Target(
            platform=self.platform,
            detail_type=self.detail_type,
            target_id=self.target_id,
            account_id=self.account_id,
        )


@dataclass(frozen=True)
class RecallResult:
    recalled: bool
    notice: Optional[Delivery] = None


@dataclass(frozen=True)
class EditResult:
    edited: bool
    resent: Optional[Delivery] = None


class Transport:
    def __init__(self, sdk: Any, logger: Any = None):
        self.sdk = sdk
        self.logger = logger

    # ------------------------------------------------------------ DSL
    def _adapter(self, platform: str) -> Any:
        try:
            return self.sdk.adapter.get(platform)
        except Exception as exc:
            self._warn(f"查找平台适配器 {platform} 失败: {exc}")
            return None

    def _chain(self, target: Target) -> Any:
        if not target.platform or not target.target_id:
            return None
        adapter = self._adapter(target.platform)
        if adapter is None:
            self._warn(
                f"未找到平台适配器 {target.platform}，跳过 {target.target_id}"
            )
            return None
        send = getattr(adapter, "Send", None)
        if send is None:
            self._warn(f"平台 {target.platform} 没有发送（Send）接口，跳过")
            return None
        chain = send.Using(target.account_id) if target.account_id else send
        return chain.To(target.detail_type or "group", target.target_id)

    @staticmethod
    def _method(obj: Any, name: str) -> Any:
        try:
            return getattr(obj, name, None)
        except Exception:
            return None

    @staticmethod
    def _ok(result: Any) -> bool:
        if result is None:
            return False
        if not isinstance(result, dict):
            return bool(result)
        if result.get("retcode") not in (None, 0):
            return False
        if str(result.get("status", "")).lower() in ("failed", "error"):
            return False
        return True

    @staticmethod
    def _extract_message_id(result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        data = result.get("data")
        if isinstance(data, dict):
            for key in ("message_id", "msg_id", "id"):
                if data.get(key):
                    return str(data[key])
        for key in ("message_id", "msg_id", "id"):
            if result.get(key):
                return str(result[key])
        return ""

    def _delivery(self, target: Target, result: Any) -> Delivery:
        return Delivery(
            platform=target.platform,
            detail_type=target.detail_type or "group",
            target_id=target.target_id,
            account_id=target.account_id,
            message_id=self._extract_message_id(result),
        )

    def _warn(self, message: str) -> None:
        logger = self.logger
        if logger is not None:
            logger.warning(message)

    def _debug(self, message: str) -> None:
        logger = self.logger
        if logger is not None:
            logger.debug(message)

    # ------------------------------------------------------------ send
    async def send(
        self,
        target: Target,
        segments: List[Dict[str, Any]],
        fallback: str,
    ) -> Optional[Delivery]:
        chain = self._chain(target)
        if chain is not None:
            try:
                result = await chain.Raw_ob12(segments)
            except Exception as exc:
                self._debug(f"段级发送失败 {target.platform}:{target.target_id}: {exc}")
                result = None
            if result is not None and self._ok(result):
                return self._delivery(target, result)

        chain = self._chain(target)
        if chain is not None:
            try:
                result = await chain.Text(fallback)
            except Exception as exc:
                self._debug(f"文本回退失败 {target.platform}:{target.target_id}: {exc}")
                result = None
            if result is not None and self._ok(result):
                return self._delivery(target, result)

        self._warn(f"转发失败，已跳过 {target.platform}:{target.target_id}")
        return None

    async def _send_text(self, target: Target, text: str) -> Optional[Delivery]:
        chain = self._chain(target)
        if chain is None:
            return None
        try:
            result = await chain.Text(text)
        except Exception as exc:
            self._debug(f"文本发送失败 {target.platform}:{target.target_id}: {exc}")
            return None
        if result is None or not self._ok(result):
            return None
        return self._delivery(target, result)

    # ------------------------------------------------------------ recall
    async def recall(self, delivery: Delivery) -> RecallResult:
        target = delivery.to_target()
        if delivery.message_id:
            chain = self._chain(target)
            recall = self._method(chain, "Recall") if chain is not None else None
            if callable(recall):
                try:
                    result = await recall(delivery.message_id)
                    if result is not None and self._ok(result):
                        return RecallResult(True)
                except Exception as exc:
                    self._debug(
                        f"撤回失败，改用提示 {target.platform}:{target.target_id}: {exc}"
                    )

        notice = await self._send_text(target, RECALL_NOTICE)
        return RecallResult(False, notice)

    # ------------------------------------------------------------ edit
    async def edit(self, delivery: Delivery, text: str) -> EditResult:
        target = delivery.to_target()
        if delivery.message_id:
            chain = self._chain(target)
            edit = self._method(chain, "Edit") if chain is not None else None
            if callable(edit):
                try:
                    result = await edit(delivery.message_id, text)
                    if result is not None and self._ok(result):
                        return EditResult(True)
                except Exception as exc:
                    self._debug(
                        f"编辑失败，改用撤回重发 {target.platform}:{target.target_id}: {exc}"
                    )

            # 不支持 Edit 时：撤回旧消息 + 重发新文本
            chain = self._chain(target)
            recall = self._method(chain, "Recall") if chain is not None else None
            if callable(recall):
                try:
                    await recall(delivery.message_id)
                except Exception:
                    pass

        resent = await self._send_text(target, f"{text}\n\n{EDIT_MARK}")
        return EditResult(False, resent)
