"""Layer 0: Feishu WebSocket Long-Connection Gateway & Interactive Approval Card Bridge.

Key engineering safeguards:
1. Dedicated background thread + isolated asyncio event loop for `lark.ws.Client`:
   Explicitly rebinds `lark_oapi.ws.client.loop` inside the worker thread so it never
   collides with DeskPilot's main asyncio loop (`RuntimeError: This event loop is already running`).
2. Strict owner_open_id whitelist & first-run pairing read-only mode:
   - Empty `owner_open_id`: prints prominent sender `open_id` pairing guide and blocks ALL commands.
   - Configured `owner_open_id`: 100% rejects unauthorized senders on both messages and card clicks.
3. Feishu media resource download contract:
   Always downloads inbound audio/image/file binaries via `im.v1.message_resource.get`
   (passing `message_id`, `file_key`/`image_key`, and `type="image"|"file"`).
4. Sub-100ms `P2CardActionTrigger` callback:
   Validates operator `open_id`, wakes the pending main-loop `asyncio.Future` via
   `call_soon_threadsafe`, and immediately returns Toast + updated resolved status card
   well under Feishu's 2.5s `200340` timeout ceiling.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Sequence

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
    P2ImMessageReceiveV1,
    PatchMessageRequest,
    PatchMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackCard,
    CallBackToast,
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from deskpilot.config import DeskPilotConfig, format_pairing_mode_notice

logger = logging.getLogger(__name__)


class FeishuGatewayError(RuntimeError):
    """Raised when a Feishu Open API request fails."""


@dataclass(slots=True)
class IncomingMessage:
    message_id: str
    chat_id: str
    sender_open_id: str
    msg_type: str  # "text" | "audio" | "image" | "file" | ...
    text: str = ""
    file_key: str = ""
    image_key: str = ""
    file_name: str = ""
    duration_ms: int = 0
    raw_content: dict[str, Any] = field(default_factory=dict)
    binary_bytes: bytes | None = None


@dataclass(slots=True)
class ApprovalDecision:
    task_id: str
    action: str
    label: str
    operator_open_id: str
    value: dict[str, Any] = field(default_factory=dict)
    timestamp_ms: int = 0


@dataclass(slots=True)
class _PendingApproval:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[ApprovalDecision]
    action_summary: str
    img_key: str | None = None
    handled: bool = False


DEFAULT_APPROVAL_OPTIONS: tuple[dict[str, str], ...] = (
    {"action": "approve", "label": "✅ 确认执行", "type": "danger"},
    {"action": "cancel", "label": "❌ 取消", "type": "default"},
)


def extract_post_text_and_image(raw_content: dict[str, Any]) -> tuple[str, str]:
    """Parse Feishu mobile rich-text `post` JSON (both direct and locale-wrapped schemas).

    Returns (merged_text, first_image_key).
    """
    body: dict[str, Any] = raw_content
    if "content" not in body or not isinstance(body.get("content"), list):
        # Handle locale-wrapped format: {"zh_cn": {"title": ..., "content": [...]}}
        for key in ("zh_cn", "en_us", "ja_jp"):
            candidate = body.get(key)
            if isinstance(candidate, dict) and isinstance(candidate.get("content"), list):
                body = candidate
                break
        else:
            for val in body.values():
                if isinstance(val, dict) and isinstance(val.get("content"), list):
                    body = val
                    break

    title = str(body.get("title", "") or "").strip()
    paragraphs = body.get("content", [])
    lines: list[str] = []
    if title:
        lines.append(title)

    first_image_key = ""
    if isinstance(paragraphs, list):
        for para in paragraphs:
            if not isinstance(para, list):
                continue
            buf: list[str] = []
            for elem in para:
                if not isinstance(elem, dict):
                    continue
                tag = str(elem.get("tag", "") or "").strip().lower()
                if tag == "text":
                    txt = str(elem.get("text", "") or "")
                    if txt:
                        buf.append(txt)
                elif tag == "a":
                    txt = str(elem.get("text", "") or elem.get("href", "") or "")
                    if txt:
                        buf.append(txt)
                elif tag == "at":
                    uname = str(elem.get("user_name", "") or "")
                    if uname:
                        buf.append(f"@{uname}")
                elif tag == "img" and not first_image_key:
                    ikey = str(elem.get("image_key", "") or "").strip()
                    if ikey:
                        first_image_key = ikey
            para_text = "".join(buf).strip()
            if para_text:
                lines.append(para_text)

    return ("\n".join(lines).strip(), first_image_key)


def _infer_feishu_file_type(file_path: Path) -> str:
    ext = file_path.suffix.lower().lstrip(".")
    mapping = {
        "opus": "opus",
        "ogg": "opus",
        "mp4": "mp4",
        "pdf": "pdf",
        "doc": "doc",
        "docx": "doc",
        "xls": "xls",
        "xlsx": "xls",
        "ppt": "ppt",
        "pptx": "ppt",
    }
    return mapping.get(ext, "stream")


def _resolve_future_if_pending(
    fut: asyncio.Future[ApprovalDecision],
    decision: ApprovalDecision,
) -> None:
    if not fut.done():
        fut.set_result(decision)


def build_approval_card_payload(
    task_id: str,
    action_summary: str,
    *,
    img_key: str | None = None,
    options: Sequence[dict[str, str]] | None = None,
    title: str = "🔴 高风险动作红灯确认",
    header_template: str = "red",
) -> dict[str, Any]:
    """Build Feishu Interactive Card JSON (Schema 1.0 compatible with ws callback)."""
    opts = list(options) if options else list(DEFAULT_APPROVAL_OPTIONS)

    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**任务 ID**：`{task_id}`\n**待确认操作**：{action_summary}",
            },
        }
    ]
    if img_key:
        elements.append(
            {
                "tag": "img",
                "img_key": img_key,
                "alt": {"tag": "plain_text", "content": "红框标注确认预览图"},
                "mode": "fit_horizontal",
                "preview": True,
            }
        )

    actions: list[dict[str, Any]] = []
    for opt in opts:
        act_id = str(opt.get("action", "approve"))
        label = str(opt.get("label", act_id))
        btn_type = str(opt.get("type", "default"))
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": label},
                "type": btn_type,
                "value": {
                    "task_id": task_id,
                    "action": act_id,
                    "label": label,
                },
            }
        )

    elements.append({"tag": "action", "actions": actions})
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": "DeskPilot 已释放桌面焦点锁等待确认；确认后将重核窗口标题再执行。",
                }
            ],
        }
    )

    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": header_template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }


def build_resolved_card_payload(
    task_id: str,
    action_summary: str,
    decision_label: str,
    *,
    approved: bool,
    img_key: str | None = None,
) -> dict[str, Any]:
    """Build updated static card returned synchronously in P2CardActionTriggerResponse."""
    status_icon = "✅" if approved else "⏹️"
    template = "green" if approved else "grey"
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**任务 ID**：`{task_id}`\n"
                    f"**操作摘要**：{action_summary}\n"
                    f"**审批结果**：{status_icon} 已选择「{decision_label}」"
                ),
            },
        }
    ]
    if img_key:
        elements.append(
            {
                "tag": "img",
                "img_key": img_key,
                "alt": {"tag": "plain_text", "content": "确认截图留档"},
                "mode": "fit_horizontal",
                "preview": True,
            }
        )
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": f"{status_icon} 审批已处理"},
        },
        "elements": elements,
    }


def build_progress_card_payload(
    title: str,
    tasks: Sequence[dict[str, str]],
    *,
    header_template: str = "blue",
) -> dict[str, Any]:
    """Build live multi-task progress summary card (for Phase 3/4 concurrent scheduler)."""
    lines: list[str] = []
    for t in tasks:
        icon = t.get("icon", "⏳")
        name = t.get("name", "未命名任务")
        status = t.get("status", "进行中")
        detail = t.get("detail", "")
        line = f"{icon} **{name}** — {status}"
        if detail:
            line += f"（{detail}）"
        lines.append(line)
    body = "\n".join(lines) if lines else "暂无运行中的任务。"
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": header_template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": body}},
        ],
    }


class FeishuGateway:
    """Feishu WebSocket long-connection & bidirectional media/card gateway."""

    def __init__(
        self,
        config: DeskPilotConfig,
        *,
        main_loop: asyncio.AbstractEventLoop | None = None,
        on_message: Callable[[IncomingMessage], Awaitable[None]] | None = None,
        api_client: Any | None = None,
        auto_download_media: bool = True,
        pairing_printer: Callable[[str], None] | None = None,
        event_bus: Any | None = None,
    ) -> None:
        self.config = config
        self._main_loop = main_loop
        self._on_message = on_message
        self._auto_download_media = auto_download_media
        self._pairing_printer = pairing_printer or (lambda s: print(s, flush=True))
        self._event_bus = event_bus

        self._api_client = api_client
        self._ws_client: Any = None
        self._ws_thread: threading.Thread | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._started = threading.Event()
        self._stop_requested = threading.Event()

        self._pending_lock = threading.Lock()
        self._pending_approvals: dict[str, _PendingApproval] = {}

        self._dedup_lock = threading.Lock()
        self._seen_message_ids: set[str] = set()
        self._seen_queue: deque[str] = deque()
        self._max_seen = 512

        # Telemetry counters (useful for observability & automated verification)
        self.rejected_messages: int = 0
        self.pairing_intercepts: int = 0
        self.rejected_card_clicks: int = 0
        self.last_pairing_open_id: str = ""

    def _emit(self, kind: str, **payload: Any) -> None:
        if self._event_bus is not None:
            try:
                self._event_bus.emit(kind, **payload)
            except Exception:
                pass

    @property
    def is_ws_running(self) -> bool:
        return bool(
            self._ws_thread is not None
            and self._ws_thread.is_alive()
            and not self._stop_requested.is_set()
        )

    def _get_api_client(self) -> Any:
        if self._api_client is not None:
            return self._api_client
        self.config.validate_feishu_credentials()
        log_level = getattr(lark.LogLevel, self.config.feishu.log_level, lark.LogLevel.INFO)
        self._api_client = (
            lark.Client.builder()
            .app_id(self.config.feishu.app_id)
            .app_secret(self.config.feishu.app_secret)
            .domain(self.config.feishu.domain)
            .log_level(log_level)
            .build()
        )
        return self._api_client

    def set_main_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._main_loop = loop

    def set_message_handler(self, handler: Callable[[IncomingMessage], Awaitable[None]]) -> None:
        self._on_message = handler

    # --- Whitelist & Pairing Guard ---

    def check_sender_authorized(self, sender_open_id: str, *, context: str = "message") -> bool:
        """Strictly verify owner_open_id; enters read-only pairing notice if unbound."""
        open_id = (sender_open_id or "").strip()
        if self.config.is_pairing_mode:
            self.pairing_intercepts += 1
            self.last_pairing_open_id = open_id
            banner = format_pairing_mode_notice(open_id or "<unknown>")
            self._pairing_printer(banner)
            logger.warning("[Feishu] Pairing mode blocked %s from open_id=%s", context, open_id)
            return False

        if not open_id or open_id != self.config.feishu.owner_open_id:
            if context == "card":
                self.rejected_card_clicks += 1
            else:
                self.rejected_messages += 1
            logger.warning("[Feishu] Unauthorized %s rejected: open_id=%s", context, open_id)
            return False

        return True

    def _mark_seen_message(self, message_id: str) -> bool:
        """Returns True if message_id is new, False if already processed."""
        if not message_id:
            return True
        with self._dedup_lock:
            if message_id in self._seen_message_ids:
                return False
            self._seen_message_ids.add(message_id)
            self._seen_queue.append(message_id)
            while len(self._seen_queue) > self._max_seen:
                oldest = self._seen_queue.popleft()
                self._seen_message_ids.discard(oldest)
            return True

    # --- Inbound Message & Card Event Handlers (Invoked on WS Thread) ---

    def handle_message_event(self, data: P2ImMessageReceiveV1) -> None:
        """Synchronous callback from lark.ws.Client for `im.message.receive_v1`."""
        event = getattr(data, "event", None)
        if event is None:
            return

        sender = getattr(event, "sender", None)
        sender_id = getattr(sender, "sender_id", None) if sender else None
        sender_open_id = str(getattr(sender_id, "open_id", "") or "").strip()

        message = getattr(event, "message", None)
        if message is None:
            return

        message_id = str(getattr(message, "message_id", "") or "").strip()
        chat_id = str(getattr(message, "chat_id", "") or "").strip()
        msg_type = str(getattr(message, "message_type", "") or "").strip().lower()
        content_str = str(getattr(message, "content", "") or "")

        if not self._mark_seen_message(message_id):
            logger.debug("[Feishu] Duplicate message_id=%s skipped", message_id)
            return

        if not self.check_sender_authorized(sender_open_id, context="message"):
            return

        try:
            raw_content = json.loads(content_str) if content_str else {}
            if not isinstance(raw_content, dict):
                raw_content = {"raw": raw_content}
        except json.JSONDecodeError:
            raw_content = {"raw": content_str}

        text_val = ""
        image_key_val = str(raw_content.get("image_key", "") or "").strip()
        if msg_type == "text":
            text_val = str(raw_content.get("text", "") or "").strip()
        elif msg_type == "post":
            post_text, post_img_key = extract_post_text_and_image(raw_content)
            text_val = post_text
            if post_img_key:
                image_key_val = post_img_key

        incoming = IncomingMessage(
            message_id=message_id,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            msg_type=msg_type,
            text=text_val,
            file_key=str(raw_content.get("file_key", "") or "").strip(),
            image_key=image_key_val,
            file_name=str(raw_content.get("file_name", "") or "").strip(),
            duration_ms=int(raw_content.get("duration", 0) or 0),
            raw_content=raw_content,
        )
        self._emit(
            "feishu_in",
            source="feishu",
            msg_type=msg_type,
            text=text_val,
            file_name=incoming.file_name,
            duration_ms=incoming.duration_ms,
            message_id=message_id,
        )

        loop = self._main_loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._schedule_inbound_dispatch, incoming)
        else:
            logger.warning("[Feishu] Main asyncio loop unavailable; dropped message_id=%s", message_id)

    def _schedule_inbound_dispatch(self, msg: IncomingMessage) -> None:
        if self._main_loop is None:
            return
        self._main_loop.create_task(self._dispatch_inbound_async(msg))

    async def _dispatch_inbound_async(self, msg: IncomingMessage) -> None:
        try:
            if self._auto_download_media:
                if msg.msg_type in ("image", "post") and msg.image_key:
                    msg.binary_bytes = await asyncio.to_thread(
                        self.download_message_resource, msg.message_id, msg.image_key, "image"
                    )
                elif msg.msg_type in ("audio", "file") and msg.file_key:
                    msg.binary_bytes = await asyncio.to_thread(
                        self.download_message_resource, msg.message_id, msg.file_key, "file"
                    )
            if self._on_message is not None:
                await self._on_message(msg)
        except Exception as exc:
            logger.exception("[Feishu] Failed handling inbound message_id=%s: %s", msg.message_id, exc)

    def handle_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        """Synchronous `< 100 ms` card click callback waking main-loop `asyncio.Future`."""
        event = getattr(data, "event", None)
        operator = getattr(event, "operator", None) if event else None
        operator_open_id = str(getattr(operator, "open_id", "") or "").strip()

        if not self.check_sender_authorized(operator_open_id, context="card"):
            resp = P2CardActionTriggerResponse()
            toast = CallBackToast()
            toast.type = "error"
            toast.content = "无权限操作：非绑定的主人账号"
            resp.toast = toast
            return resp

        action_obj = getattr(event, "action", None)
        raw_val = getattr(action_obj, "value", None) if action_obj else None
        val: dict[str, Any] = raw_val if isinstance(raw_val, dict) else {}

        task_id = str(val.get("task_id", "") or "").strip()
        action = str(val.get("action", "") or "").strip()
        label = str(val.get("label", action) or action).strip()

        with self._pending_lock:
            pending = self._pending_approvals.get(task_id)
            already_handled = (pending is None) or pending.handled
            if not already_handled and pending is not None:
                # Mark handled atomically without popping yet so an instant click that beats
                # `await wait_for_approval(task_id)` still lets the main loop retrieve the Future.
                pending.handled = True

        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()

        if already_handled or pending is None:
            toast.type = "info"
            toast.content = "该审批已处理或已超时失效"
            resp.toast = toast
            return resp

        decision = ApprovalDecision(
            task_id=task_id,
            action=action,
            label=label,
            operator_open_id=operator_open_id,
            value=dict(val),
            timestamp_ms=int(time.time() * 1000),
        )

        # Wake pending Future on DeskPilot's main asyncio loop without blocking WS thread
        if not pending.loop.is_closed():
            pending.loop.call_soon_threadsafe(_resolve_future_if_pending, pending.future, decision)

        approved = action.lower() in (
            "approve",
            "confirm",
            "ok",
            "yes",
            "submit",
            "send",
            "resume",
            "continue",
            "prefill",
        )
        toast.type = "success" if approved else "info"
        toast.content = f"已收到指令：{label}"
        resp.toast = toast

        card = CallBackCard()
        card.type = "raw"
        card.data = build_resolved_card_payload(
            task_id=task_id,
            action_summary=pending.action_summary,
            decision_label=label,
            approved=approved,
            img_key=pending.img_key,
        )
        resp.card = card
        self._emit(
            "feishu_in",
            source="feishu_card",
            msg_type="card_action",
            task_id=task_id,
            action=action,
            label=label,
            approved=approved,
        )
        return resp

    def resolve_approval_local(self, task_id: str, action: str, label: str = "") -> bool:
        """Resolve a pending approval card directly from the local desktop control center."""
        from types import SimpleNamespace

        owner_id = self.config.feishu.owner_open_id or "local_desktop_owner"
        act_label = label or action
        with self._pending_lock:
            pending = self._pending_approvals.get(task_id)
            if pending is None or pending.handled:
                return False
        if not self.config.is_pairing_mode:
            fake_event = SimpleNamespace(
                event=SimpleNamespace(
                    operator=SimpleNamespace(open_id=owner_id),
                    action=SimpleNamespace(
                        value={"task_id": task_id, "action": action, "label": act_label}
                    ),
                )
            )
            self.handle_card_action(fake_event)
            return True
        with self._pending_lock:
            pending = self._pending_approvals.get(task_id)
            if pending is None or pending.handled:
                return False
            pending.handled = True
        decision = ApprovalDecision(
            task_id=task_id,
            action=action,
            label=act_label,
            operator_open_id=owner_id,
            value={"task_id": task_id, "action": action, "label": act_label},
            timestamp_ms=int(time.time() * 1000),
        )
        if not pending.loop.is_closed():
            pending.loop.call_soon_threadsafe(_resolve_future_if_pending, pending.future, decision)
        self._emit(
            "feishu_in",
            source="desktop_card",
            msg_type="card_action",
            task_id=task_id,
            action=action,
            label=act_label,
            approved=action.lower() in ("approve", "confirm", "ok", "yes", "submit", "send", "resume", "continue", "prefill"),
        )
        return True

    # --- Approval Future Lifecycle ---

    def register_approval_waiter(
        self,
        task_id: str,
        *,
        action_summary: str = "",
        img_key: str | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> asyncio.Future[ApprovalDecision]:
        target_loop = loop or self._main_loop or asyncio.get_running_loop()
        fut: asyncio.Future[ApprovalDecision] = target_loop.create_future()
        with self._pending_lock:
            old = self._pending_approvals.get(task_id)
            if old is not None and not old.future.done():
                old.loop.call_soon_threadsafe(old.future.cancel)
            self._pending_approvals[task_id] = _PendingApproval(
                loop=target_loop,
                future=fut,
                action_summary=action_summary,
                img_key=img_key,
            )
        return fut

    def cancel_approval_waiter(self, task_id: str) -> None:
        with self._pending_lock:
            pending = self._pending_approvals.pop(task_id, None)
        if pending is not None and not pending.future.done() and not pending.loop.is_closed():
            pending.loop.call_soon_threadsafe(pending.future.cancel)
        self._emit("approval_cleared", task_id=task_id, reason="cancelled")

    def cancel_pending_approvals(self, reason: str = "superseded") -> list[dict[str, str]]:
        """Immediately wake and clear all pending approvals with action=reason, returning summaries."""
        cleared: list[dict[str, str]] = []
        to_wake: list[tuple[str, _PendingApproval]] = []
        with self._pending_lock:
            for tid, pending in list(self._pending_approvals.items()):
                if pending.handled:
                    continue
                pending.handled = True
                cleared.append({"task_id": tid, "summary": pending.action_summary})
                to_wake.append((tid, pending))

        now_ms = int(time.time() * 1000)
        for tid, pending in to_wake:
            dec = ApprovalDecision(
                task_id=tid,
                action=reason,
                label=reason,
                operator_open_id=self.config.feishu.owner_open_id or "system",
                value={"task_id": tid, "action": reason, "label": reason},
                timestamp_ms=now_ms,
            )
            if not pending.loop.is_closed():
                pending.loop.call_soon_threadsafe(_resolve_future_if_pending, pending.future, dec)
            self._emit("approval_cleared", task_id=tid, reason=reason)
        return cleared

    @property
    def pending_approval_count(self) -> int:
        with self._pending_lock:
            return sum(1 for p in self._pending_approvals.values() if not p.handled)

    async def wait_for_approval(
        self,
        task_id: str,
        timeout_seconds: float = 300.0,
    ) -> ApprovalDecision:
        with self._pending_lock:
            pending = self._pending_approvals.get(task_id)
        if pending is None:
            raise KeyError(f"No pending approval registered for task_id='{task_id}'")
        try:
            return await asyncio.wait_for(pending.future, timeout=timeout_seconds)
        finally:
            with self._pending_lock:
                cur = self._pending_approvals.get(task_id)
                if cur is pending:
                    self._pending_approvals.pop(task_id, None)
            self._emit("approval_cleared", task_id=task_id, reason="finished")

    # --- Media Resource Download & Outbound API ---

    def download_message_resource(
        self,
        message_id: str,
        file_key: str,
        resource_type: Literal["image", "file"],
    ) -> bytes:
        """Download inbound user audio/image/file via `im.v1.message_resource.get`."""
        client = self._get_api_client()
        req = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(file_key)
            .type(resource_type)
            .build()
        )
        resp = client.im.v1.message_resource.get(req)
        if not resp.success():
            raise FeishuGatewayError(
                f"message_resource.get failed (code={getattr(resp, 'code', None)}, "
                f"msg={getattr(resp, 'msg', '')})"
            )
        file_obj = getattr(resp, "file", None)
        if file_obj is None:
            raise FeishuGatewayError("message_resource.get returned empty file stream")
        return file_obj.read() if hasattr(file_obj, "read") else bytes(file_obj)

    def upload_image_bytes(self, image_bytes: bytes, image_type: str = "message") -> str:
        client = self._get_api_client()
        req = (
            CreateImageRequest.builder()
            .request_body(
                CreateImageRequestBody.builder()
                .image_type(image_type)
                .image(io.BytesIO(image_bytes))
                .build()
            )
            .build()
        )
        resp = client.im.v1.image.create(req)
        if not resp.success() or not getattr(resp, "data", None):
            raise FeishuGatewayError(
                f"im.v1.image.create failed (code={getattr(resp, 'code', None)}, "
                f"msg={getattr(resp, 'msg', '')})"
            )
        return str(resp.data.image_key)

    def upload_file_path(self, file_path: str | Path, file_type: str | None = None) -> str:
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Upload file not found: {path}")
        ftype = file_type or _infer_feishu_file_type(path)
        client = self._get_api_client()
        with path.open("rb") as f:
            req = (
                CreateFileRequest.builder()
                .request_body(
                    CreateFileRequestBody.builder()
                    .file_type(ftype)
                    .file_name(path.name)
                    .file(f)
                    .build()
                )
                .build()
            )
            resp = client.im.v1.file.create(req)
        if not resp.success() or not getattr(resp, "data", None):
            raise FeishuGatewayError(
                f"im.v1.file.create failed (code={getattr(resp, 'code', None)}, "
                f"msg={getattr(resp, 'msg', '')})"
            )
        return str(resp.data.file_key)

    def _send_raw_message(
        self,
        receive_id: str,
        msg_type: str,
        content_dict: dict[str, Any],
        receive_id_type: str = "open_id",
    ) -> str:
        client = self._get_api_client()
        req = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(receive_id)
                .msg_type(msg_type)
                .content(json.dumps(content_dict, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.create(req)
        if not resp.success():
            raise FeishuGatewayError(
                f"im.v1.message.create failed (code={getattr(resp, 'code', None)}, "
                f"msg={getattr(resp, 'msg', '')})"
            )
        data = getattr(resp, "data", None)
        return str(getattr(data, "message_id", "") or "")

    def send_text(
        self,
        receive_id: str,
        text: str,
        *,
        receive_id_type: str = "open_id",
    ) -> str:
        msg_id = self._send_raw_message(receive_id, "text", {"text": text}, receive_id_type)
        self._emit("feishu_out", msg_type="text", text=text, message_id=msg_id)
        return msg_id

    def send_image_bytes(
        self,
        receive_id: str,
        image_bytes: bytes,
        *,
        receive_id_type: str = "open_id",
    ) -> str:
        image_key = self.upload_image_bytes(image_bytes)
        msg_id = self._send_raw_message(
            receive_id, "image", {"image_key": image_key}, receive_id_type
        )
        self._emit("feishu_out", msg_type="image", size_bytes=len(image_bytes), message_id=msg_id)
        return msg_id

    def send_file_path(
        self,
        receive_id: str,
        file_path: str | Path,
        *,
        receive_id_type: str = "open_id",
    ) -> str:
        p = Path(file_path)
        file_key = self.upload_file_path(p)
        msg_id = self._send_raw_message(
            receive_id, "file", {"file_key": file_key}, receive_id_type
        )
        self._emit("feishu_out", msg_type="file", file_name=p.name, file_path=str(p), message_id=msg_id)
        return msg_id

    def send_approval_card(
        self,
        task_id: str,
        action_summary: str,
        red_box_jpeg_bytes: bytes | None = None,
        options: Sequence[dict[str, str]] | None = None,
        *,
        receive_id: str | None = None,
        receive_id_type: str = "open_id",
        title: str = "🔴 高风险动作红灯确认",
        header_template: str = "red",
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> tuple[str, asyncio.Future[ApprovalDecision]]:
        target_id = receive_id or self.config.feishu.owner_open_id
        if not target_id:
            raise FeishuGatewayError("Cannot send approval card: receive_id / owner_open_id is empty")

        img_key = self.upload_image_bytes(red_box_jpeg_bytes) if red_box_jpeg_bytes else None
        # Register Future BEFORE sending card so instant user clicks never race
        fut = self.register_approval_waiter(
            task_id,
            action_summary=action_summary,
            img_key=img_key,
            loop=loop,
        )
        card = build_approval_card_payload(
            task_id=task_id,
            action_summary=action_summary,
            img_key=img_key,
            options=options,
            title=title,
            header_template=header_template,
        )
        try:
            msg_id = self._send_raw_message(target_id, "interactive", card, receive_id_type)
        except Exception:
            self.cancel_approval_waiter(task_id)
            raise
        opts_list = [dict(o) for o in (options or DEFAULT_APPROVAL_OPTIONS)]
        self._emit(
            "feishu_out",
            msg_type="approval_card",
            task_id=task_id,
            title=title,
            summary=action_summary,
            message_id=msg_id,
        )
        self._emit(
            "approval_pending",
            task_id=task_id,
            title=title,
            summary=action_summary,
            options=opts_list,
        )
        return msg_id, fut

    def send_progress_card(
        self,
        title: str,
        tasks: Sequence[dict[str, str]],
        *,
        receive_id: str | None = None,
        receive_id_type: str = "open_id",
        header_template: str = "blue",
    ) -> str:
        target_id = receive_id or self.config.feishu.owner_open_id
        if not target_id:
            raise FeishuGatewayError("Cannot send progress card: receive_id / owner_open_id is empty")
        card = build_progress_card_payload(title, tasks, header_template=header_template)
        msg_id = self._send_raw_message(target_id, "interactive", card, receive_id_type)
        self._emit(
            "feishu_out",
            msg_type="progress_card",
            title=title,
            tasks=[dict(t) for t in tasks],
            message_id=msg_id,
        )
        return msg_id

    def update_progress_card(
        self,
        message_id: str,
        title: str,
        tasks: Sequence[dict[str, str]],
        *,
        header_template: str = "blue",
    ) -> None:
        client = self._get_api_client()
        card = build_progress_card_payload(title, tasks, header_template=header_template)
        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.patch(req)
        if not resp.success():
            raise FeishuGatewayError(
                f"im.v1.message.patch failed (code={getattr(resp, 'code', None)}, "
                f"msg={getattr(resp, 'msg', '')})"
            )

    # --- Async Offload Convenience Wrappers ---

    async def send_text_async(
        self, receive_id: str, text: str, *, receive_id_type: str = "open_id"
    ) -> str:
        return await asyncio.to_thread(self.send_text, receive_id, text, receive_id_type=receive_id_type)

    async def send_image_bytes_async(
        self, receive_id: str, image_bytes: bytes, *, receive_id_type: str = "open_id"
    ) -> str:
        return await asyncio.to_thread(
            self.send_image_bytes, receive_id, image_bytes, receive_id_type=receive_id_type
        )

    async def send_file_path_async(
        self, receive_id: str, file_path: str | Path, *, receive_id_type: str = "open_id"
    ) -> str:
        return await asyncio.to_thread(
            self.send_file_path, receive_id, file_path, receive_id_type=receive_id_type
        )

    async def send_approval_card_async(
        self,
        task_id: str,
        action_summary: str,
        red_box_jpeg_bytes: bytes | None = None,
        options: Sequence[dict[str, str]] | None = None,
        *,
        receive_id: str | None = None,
        receive_id_type: str = "open_id",
        title: str = "🔴 高风险动作红灯确认",
        header_template: str = "red",
    ) -> tuple[str, asyncio.Future[ApprovalDecision]]:
        loop = asyncio.get_running_loop()
        return await asyncio.to_thread(
            self.send_approval_card,
            task_id,
            action_summary,
            red_box_jpeg_bytes,
            options,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            title=title,
            header_template=header_template,
            loop=loop,
        )

    async def update_progress_card_async(
        self,
        message_id: str,
        title: str,
        tasks: Sequence[dict[str, str]],
        *,
        header_template: str = "blue",
    ) -> None:
        await asyncio.to_thread(
            self.update_progress_card, message_id, title, tasks, header_template=header_template
        )

    # --- WebSocket Long-Connection Background Thread ---

    def build_event_dispatcher(self) -> lark.EventDispatcherHandler:
        return (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.handle_message_event)
            .register_p2_card_action_trigger(self.handle_card_action)
            .build()
        )

    def start_background(self, main_loop: asyncio.AbstractEventLoop | None = None) -> threading.Thread:
        """Start `lark.ws.Client` in an isolated daemon thread with its own asyncio event loop."""
        self.config.validate_feishu_credentials()
        if main_loop is not None:
            self._main_loop = main_loop
        elif self._main_loop is None:
            try:
                self._main_loop = asyncio.get_running_loop()
            except RuntimeError:
                pass

        if self._ws_thread is not None and self._ws_thread.is_alive():
            return self._ws_thread

        self._stop_requested.clear()
        self._started.clear()
        self._ws_thread = threading.Thread(
            target=self._run_ws_thread,
            name="deskpilot-feishu-ws",
            daemon=True,
        )
        self._ws_thread.start()
        self._started.wait(timeout=5.0)
        return self._ws_thread

    def _run_ws_thread(self) -> None:
        # CRITICAL: lark_oapi.ws.client stores a module-level `loop` created on import.
        # Creating a dedicated loop in this worker thread AND rebinding ws_client_mod.loop
        # prevents `RuntimeError: This event loop is already running` with DeskPilot's main loop.
        import lark_oapi.ws.client as ws_client_mod

        ws_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ws_loop)
        ws_client_mod.loop = ws_loop
        self._ws_loop = ws_loop

        log_level = getattr(lark.LogLevel, self.config.feishu.log_level, lark.LogLevel.INFO)
        dispatcher = self.build_event_dispatcher()
        self._ws_client = ws_client_mod.Client(
            app_id=self.config.feishu.app_id,
            app_secret=self.config.feishu.app_secret,
            event_handler=dispatcher,
            log_level=log_level,
            domain=self.config.feishu.domain,
            auto_reconnect=True,
        )
        self._started.set()

        if self.config.is_pairing_mode:
            logger.warning(
                "[Feishu] Gateway started in FIRST-RUN PAIRING MODE (owner_open_id is empty)."
            )
        else:
            logger.info("[Feishu] Starting WebSocket long connection (owner whitelist active).")

        try:
            self._emit("service_state", component="feishu_ws", state="running", detail="飞书 WebSocket 长连接已启动")
            self._ws_client.start()
        except Exception as exc:
            if not self._stop_requested.is_set():
                logger.exception("[Feishu] WebSocket loop exited unexpectedly: %s", exc)
                self._emit("service_state", component="feishu_ws", state="error", detail=str(exc))
        finally:
            self._emit("service_state", component="feishu_ws", state="stopped", detail="飞书 WebSocket 长连接已停止")
            try:
                ws_loop.close()
            except Exception:
                pass

    def stop(self) -> None:
        """Request shutdown of WebSocket loop and cancel any pending approvals."""
        self._stop_requested.set()
        if self._ws_loop is not None and not self._ws_loop.is_closed():
            try:
                self._ws_loop.call_soon_threadsafe(self._ws_loop.stop)
            except Exception:
                pass
        with self._pending_lock:
            pending_ids = list(self._pending_approvals.keys())
        for tid in pending_ids:
            self.cancel_approval_waiter(tid)
