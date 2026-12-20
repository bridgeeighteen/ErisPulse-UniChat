"""消息发送 transport。

把「目标 + 消息段」翻译成 ErisPulse Send DSL 调用，并统一处理：

- 适配器缺失 / Send 缺失（返回 ``None``，不让 Relay 崩溃）
- 目标账户选择（``Using`` 使用目标 endpoint 记录的账户）
- ``Raw_ob12`` 失败后的纯文本回退
- 标准响应解析、message_id 提取
- ``Edit`` / ``Recall`` 不支持时的降级发送
"""

from __future__ import annotations

import inspect
import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

RECALL_NOTICE = "（对方撤回了一条消息）"
EDIT_MARK = "*（已编辑）*"

# Matrix 的 redaction reason 会随 m.room.redaction 公开给房间成员；
# 只使用脱敏后的固定说明，不携带来源消息内容、用户标识或 URL。
MATRIX_RECALL_REASON = "来源平台消息已撤回"
MATRIX_EDIT_REASON = "来源平台消息已编辑"

MEDIA_SEGMENT_TYPES = frozenset(
    {"image", "audio", "voice", "video", "file"}
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MEDIA_URL_RE = re.compile(r"(?:https?|mxc)://\S+", re.IGNORECASE)
_ENTITY_ID_RE = re.compile(r"(?<!\w)[@!#$][^\s:]+:[^\s]+")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")


def sanitize_reason(reason: Any, default: str = MATRIX_RECALL_REASON) -> str:
    """清理 Matrix redaction reason，避免泄露链接/身份标识等敏感信息。"""
    text = str(reason or "")
    text = _MEDIA_URL_RE.sub("", text)
    text = _ENTITY_ID_RE.sub("", text)
    text = _EMAIL_RE.sub("", text)
    text = _CONTROL_CHARS_RE.sub(" ", text)
    text = " ".join(text.split()).strip()
    if not text:
        text = default
    return text[:200]


def normalize_segment_data(seg_type: str, data: Any) -> Dict[str, Any]:
    """把不同平台的媒体段统一成 OneBot12 跨平台形态。

    云湖等平台的媒体段可能只有 ``file_id`` 或 ``url``，而部分目标适配器
    只读取标准 ``file`` 字段，导致媒体被忽略或退化为链接；这里补齐
    ``file`` / ``url`` / ``filename`` 别名。
    """
    normalized = dict(data or {}) if isinstance(data, dict) else {}
    if seg_type not in MEDIA_SEGMENT_TYPES:
        return normalized

    file_ref = normalized.get("file")
    if file_ref in (None, ""):
        for key in ("url", "file_id", "fileId", "src"):
            value = normalized.get(key)
            if value not in (None, ""):
                file_ref = value
                normalized["file"] = value
                break
    if (
        normalized.get("url") in (None, "")
        and isinstance(file_ref, str)
        and file_ref.startswith(("http://", "https://", "mxc://"))
    ):
        normalized["url"] = file_ref
    if not normalized.get("filename"):
        name = normalized.get("file_name") or normalized.get("name")
        if name:
            normalized["filename"] = name
    if not normalized.get("file_name") and normalized.get("filename"):
        normalized["file_name"] = normalized["filename"]
    return normalized


def normalize_segments(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for segment in segments:
        if isinstance(segment, dict) and segment.get("type"):
            item = dict(segment)
            item["data"] = normalize_segment_data(
                str(item.get("type")), item.get("data") or {}
            )
            result.append(item)
        else:
            result.append(segment)
    return result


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

    @staticmethod
    def _accepts_keyword(func: Any, name: str) -> bool:
        try:
            params = inspect.signature(func).parameters
        except (TypeError, ValueError):
            return False
        param = params.get(name)
        if param is not None and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
        return any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in params.values()
        )

    async def _download_media(
        self, url: str, headers: Dict[str, Any]
    ) -> Optional[bytes]:
        """下载受防盗链保护的媒体资源（仅在有显式请求头时启用）。"""
        try:
            import aiohttp
        except Exception:
            return None
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as response:
                    if response.status != 200:
                        self._debug(
                            f"媒体下载失败 HTTP {response.status}: {url}"
                        )
                        return None
                    data = await response.read()
                    return data or None
        except Exception as exc:
            self._debug(f"媒体下载异常: {exc}")
            return None

    async def _materialize_media(
        self, segments: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """把带请求头的远程媒体段转为字节，避免目标平台无法抓取 URL。"""
        prepared: List[Dict[str, Any]] = []
        for segment in segments:
            if not isinstance(segment, dict):
                prepared.append(segment)
                continue
            seg_type = segment.get("type")
            data = dict(segment.get("data") or {})
            if seg_type in MEDIA_SEGMENT_TYPES:
                file_ref = data.get("file")
                headers = data.get("headers")
                if (
                    isinstance(file_ref, str)
                    and file_ref.startswith(("http://", "https://"))
                    and isinstance(headers, dict)
                    and headers
                ):
                    payload = await self._download_media(file_ref, headers)
                    if payload:
                        data["file"] = payload
                        for key in ("url", "file_id", "fileId", "headers"):
                            data.pop(key, None)
                        data = normalize_segment_data(str(seg_type), data)
            item = dict(segment)
            item["data"] = data
            prepared.append(item)
        return prepared

    # ------------------------------------------------------------ send
    async def send(
        self,
        target: Target,
        segments: List[Dict[str, Any]],
        fallback: str,
    ) -> Optional[Delivery]:
        segments = await self._materialize_media(
            normalize_segments(segments)
        )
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
    async def _matrix_recall(
        self,
        target: Target,
        delivery: Delivery,
        reason: str,
    ) -> bool:
        """通过 Matrix redact API 删除消息，并在请求体中附带脱敏理由。

        Matrix 适配器的 Send DSL 没有 ``Recall``，而 ``m.room.redaction``
        需要 room_id + event_id；这里直接调用 Client-Server redact 端点，
        保证跨平台撤回能真正删除 Matrix 消息。
        """
        adapter = self._adapter(target.platform)
        if adapter is None or not delivery.message_id or not target.target_id:
            return False
        reason = sanitize_reason(reason, MATRIX_RECALL_REASON)
        msg_id = delivery.message_id

        call_api = self._method(adapter, "call_api")
        if callable(call_api):
            endpoint = (
                f"/_matrix/client/v3/rooms/{target.target_id}"
                f"/redact/{msg_id}/{uuid.uuid4().hex}"
            )
            kwargs: Dict[str, Any] = {"method": "PUT", "reason": reason}
            if target.account_id:
                try:
                    params = inspect.signature(call_api).parameters
                except (TypeError, ValueError):
                    params = {}
                # MatrixAdapter.call_api 使用 _account_id，也兼容标准 account_id
                if "_account_id" in params:
                    kwargs["_account_id"] = target.account_id
                elif "account_id" in params:
                    kwargs["account_id"] = target.account_id
            try:
                result = await call_api(endpoint, **kwargs)
                if result is not None and self._ok(result):
                    return True
            except Exception as exc:
                self._debug(
                    f"Matrix redact 失败 {target.target_id}/{msg_id}: {exc}"
                )

        api = self._method(adapter, "Api")
        if api is not None:
            if target.account_id:
                using = self._method(api, "Using")
                if callable(using):
                    try:
                        api = using(target.account_id)
                    except Exception:
                        pass
            delete_message = self._method(api, "delete_message")
            if callable(delete_message):
                try:
                    if self._accepts_keyword(delete_message, "reason"):
                        result = await delete_message(msg_id, reason=reason)
                    else:
                        result = await delete_message(msg_id)
                    if result is not None and self._ok(result):
                        return True
                except Exception as exc:
                    self._debug(
                        f"Matrix Api.delete_message 失败 "
                        f"{target.target_id}/{msg_id}: {exc}"
                    )
        return False

    async def _try_recall(self, delivery: Delivery, reason: str) -> bool:
        if not delivery.message_id:
            return False
        target = delivery.to_target()
        if target.platform.lower() == "matrix":
            if await self._matrix_recall(target, delivery, reason):
                return True

        chain = self._chain(target)
        recall = self._method(chain, "Recall") if chain is not None else None
        if callable(recall):
            try:
                result = await recall(delivery.message_id)
                if result is not None and self._ok(result):
                    return True
            except Exception as exc:
                self._debug(
                    f"撤回失败 {target.platform}:{target.target_id}: {exc}"
                )
        return False

    async def recall(
        self, delivery: Delivery, reason: Optional[str] = None
    ) -> RecallResult:
        target = delivery.to_target()
        if await self._try_recall(
            delivery, reason or MATRIX_RECALL_REASON
        ):
            return RecallResult(True)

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
            await self._try_recall(delivery, MATRIX_EDIT_REASON)

        resent = await self._send_text(target, f"{text}\n\n{EDIT_MARK}")
        return EditResult(False, resent)
