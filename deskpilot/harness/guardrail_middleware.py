"""Layer 4 Tool-Level Safety Middleware for DeskPilot v2.0 Computer-Use Harness.

Enforces three deterministic invariants BEFORE any physical or shell tool executes:
1. Human physical takeover interlock (`core.is_human_takeover()`).
2. Compliance hard-stop (`HUMAN_HANDOFF_GATE`: credential Edit, QR login, phone confirm, CAPTCHA, proctored exam -> 0 clicks!).
3. Red-light owner approval (`RED_LIGHT`: send/submit/delete/pay/hotkey submit/destructive shell) with
   red-box screenshot pushed to Feishu & Qt approval bar, SeatLock released during wait, and
   `verify_before_commit_async` anti-drift check after approval.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from deskpilot.core_bridge import DeskCore, UIElement
from deskpilot.devices.base import ObservationFrame, norm_to_pixel
from deskpilot.guardrails import (
    RiskLevel,
    capture_red_box_preview,
    detect_human_handoff_gate,
    evaluate_action,
    verify_before_commit_async,
)

if TYPE_CHECKING:
    from deskpilot.gateway_feishu import FeishuGateway

logger = logging.getLogger(__name__)

_PHYSICAL_TOOLS: frozenset[str] = frozenset(
    {"mouse_click", "mouse_drag", "mouse_scroll", "keyboard_input", "paste_files", "keyboard_hotkey"}
)

_MESSAGING_TITLE_MARKERS: tuple[str, ...] = (
    "微信",
    "wechat",
    "qq",
    "飞书",
    "lark",
    "钉钉",
    "mail",
    "邮件",
    "outlook",
    "chatgpt",
    "claude",
    "telegram",
    "slack",
    "discord",
)


def _is_messaging_or_submit_surface(obs: ObservationFrame | None) -> bool:
    """Return True only when the window title identifies a messaging, mail, or AI-chat surface."""
    if obs is None:
        return False
    title_low = (obs.window_title or "").lower()
    return any(m in title_low for m in _MESSAGING_TITLE_MARKERS)


@dataclass(slots=True)
class MiddlewareVerdict:
    allowed: bool
    status: str  # "green_light" | "approved" | "human_handoff" | "cancelled" | "superseded" | "takeover_paused" | "aborted_drift"
    reason: str = ""
    matched_rule: str = ""
    red_box_jpeg: bytes = b""


def _find_element_at_pixel(elements: list[UIElement], px: int, py: int) -> UIElement | None:
    """Return the smallest enabled UIA element whose bounding rect contains (px, py)."""
    hits: list[UIElement] = []
    for el in elements:
        x1, y1, x2, y2 = el.rect
        if x1 <= px <= x2 and y1 <= py <= y2:
            hits.append(el)
    if not hits:
        return None
    return min(hits, key=lambda e: max(1, e.width * e.height))


def _make_virtual_click_element(px: int, py: int, label: str) -> UIElement:
    """Build a 72x44 red-box target centered on (px, py) when no UIA control bounds the click."""
    return UIElement(
        id=999,
        role="Button",
        name=label or "高危点击",
        value="",
        rect=(max(0, px - 36), max(0, py - 22), px + 36, py + 22),
    )


class GuardrailMiddleware:
    """Deterministic safety gate wrapping all physical and shell tools."""

    def __init__(
        self,
        core: DeskCore,
        gateway: FeishuGateway | None = None,
        *,
        approval_timeout_s: float = 300.0,
        permission_mode: str = "strict",
    ) -> None:
        self.core = core
        self.gateway = gateway
        self.approval_timeout_s = float(approval_timeout_s)
        self.permission_mode = str(permission_mode or "strict").strip().lower()

    async def check_before_tool(
        self,
        run_id: str,
        step_idx: int,
        tool_name: str,
        args: dict[str, Any],
        obs: ObservationFrame | None,
        *,
        owner_id: str = "",
    ) -> MiddlewareVerdict:
        # 1. Human physical takeover interlock (ALWAYS active across ALL 3 permission modes!)
        if tool_name in _PHYSICAL_TOOLS:
            try:
                tk = await asyncio.to_thread(self.core.is_human_takeover)
            except Exception:
                tk = None
            if tk is not None and tk.takeover:
                return await self._handle_takeover_pause(run_id, step_idx, tk.reason, owner_id)

        mode = str(self.permission_mode or "strict").strip().lower()
        if mode == "full_access":
            logger.info("[GuardrailMiddleware] full_access bypass: tool=%s step=%d", tool_name, step_idx)
            return MiddlewareVerdict(
                allowed=True,
                status="full_access_bypass",
                reason="完全访问模式已直接放行（物理真人接管锁仍保持生效）。",
            )

        # 2. Compliance hard-stop check on current observation (0 clicks!)
        if tool_name in _PHYSICAL_TOOLS and obs is not None:
            handoff = detect_human_handoff_gate(
                window_title=obs.window_title,
                elements=obs.uia_elements,
            )
            if handoff is not None:
                await self._push_handoff_alert(handoff.reason, obs, owner_id)
                return MiddlewareVerdict(
                    allowed=False,
                    status="human_handoff",
                    reason=handoff.reason,
                    matched_rule=handoff.matched_rule,
                )

        # 3. Red-light risk evaluation
        action_dict: dict[str, Any] | None = None
        target_el: UIElement | None = None
        in_chat_or_form = False
        action_intent = ""
        virtual_box: UIElement | None = None

        if tool_name == "mouse_click" and obs is not None:
            px, py = norm_to_pixel(float(args.get("x", 0)), float(args.get("y", 0)), obs)
            target_desc = str(args.get("target_desc") or "").strip()
            target_el = _find_element_at_pixel(obs.uia_elements, px, py)
            action_dict = {"type": "click", "target_name": (target_el.name if target_el else target_desc)}
            action_intent = target_desc
            virtual_box = target_el or _make_virtual_click_element(px, py, target_desc)

        elif tool_name == "keyboard_input" and bool(args.get("press_enter", False)):
            action_dict = {"type": "key", "key": "enter"}
            in_chat_or_form = _is_messaging_or_submit_surface(obs)
            action_intent = "输入并按回车提交" if in_chat_or_form else "输入并按回车"
            if obs is not None and args.get("x") is not None and args.get("y") is not None:
                px, py = norm_to_pixel(float(args["x"]), float(args["y"]), obs)
                virtual_box = _make_virtual_click_element(px, py, "回车提交")

        elif tool_name == "keyboard_hotkey":
            keys = [str(k).strip().lower() for k in (args.get("keys") or []) if str(k).strip()]
            action_dict = {"type": "hotkey", "keys": keys}
            in_chat_or_form = _is_messaging_or_submit_surface(obs)
            action_intent = f"触发快捷键 {'+'.join(keys)}"

        elif tool_name == "run_shell":
            cmd = str(args.get("command") or "")
            action_dict = {"type": "shell", "command": cmd}
            action_intent = str(args.get("reason") or cmd[:80])

        if action_dict is None:
            return MiddlewareVerdict(allowed=True, status="green_light")

        verdict = evaluate_action(
            action_dict,
            target_element=target_el,
            window_title=(obs.window_title if obs else ""),
            elements=(obs.uia_elements if obs else ()),
            in_chat_or_form_input=in_chat_or_form,
            action_intent=action_intent,
        )

        if verdict.level == RiskLevel.HUMAN_HANDOFF_GATE:
            await self._push_handoff_alert(verdict.reason, obs, owner_id)
            return MiddlewareVerdict(
                allowed=False,
                status="human_handoff",
                reason=verdict.reason,
                matched_rule=verdict.matched_rule,
            )

        if verdict.level != RiskLevel.RED_LIGHT:
            return MiddlewareVerdict(allowed=True, status="green_light")

        # `auto_approve` bypasses regular UI RED_LIGHT prompts while keeping destructive `run_shell` approval!
        if mode == "auto_approve" and tool_name != "run_shell":
            logger.info("[GuardrailMiddleware] auto_approve UI RED_LIGHT: tool=%s rule=%s", tool_name, verdict.matched_rule)
            return MiddlewareVerdict(
                allowed=True,
                status="auto_approved",
                reason=verdict.reason,
                matched_rule=verdict.matched_rule,
            )

        # 4. RED_LIGHT -> draw red box, push approval card (ZERO DesktopSeatLock held), wait for owner!
        red_box_jpeg = b""
        if obs is not None:
            box_target = virtual_box or _make_virtual_click_element(
                obs.origin_x + obs.width // 2, obs.origin_y + obs.height // 2, action_intent or tool_name
            )
            try:
                red_box_jpeg = await asyncio.to_thread(
                    capture_red_box_preview, self.core, obs.hwnd, box_target
                )
            except Exception:
                red_box_jpeg = obs.jpeg_bytes

        if self.gateway is None:
            return MiddlewareVerdict(
                allowed=False,
                status="cancelled",
                reason=f"红灯动作需主人审批但网关未配置：{verdict.reason}",
                matched_rule=verdict.matched_rule,
                red_box_jpeg=red_box_jpeg,
            )

        approval_id = f"v2-{run_id}-s{step_idx}"
        summary = (
            f"🔴 高危动作审批（`{tool_name}`）\n"
            f"窗口：`{obs.window_title if obs else '桌面'}`\n"
            f"动作说明：{action_intent or str(args)[:120]}\n"
            f"护栏判定：{verdict.reason}"
        )
        await self.gateway.send_approval_card_async(
            task_id=approval_id,
            action_summary=summary,
            red_box_jpeg_bytes=red_box_jpeg or None,
            receive_id=owner_id or None,
        )
        try:
            decision = await self.gateway.wait_for_approval(
                approval_id, timeout_seconds=self.approval_timeout_s
            )
        except asyncio.TimeoutError:
            return MiddlewareVerdict(
                allowed=False,
                status="cancelled",
                reason="红灯审批超时未确认，已拦截执行。",
                matched_rule=verdict.matched_rule,
                red_box_jpeg=red_box_jpeg,
            )

        act = decision.action.lower()
        if act == "superseded":
            return MiddlewareVerdict(
                allowed=False,
                status="superseded",
                reason="主人已发送新修改意见，旧待确认动作已静默撤回。",
                matched_rule=verdict.matched_rule,
            )
        if act not in ("approve", "confirm", "send", "ok"):
            return MiddlewareVerdict(
                allowed=False,
                status="cancelled",
                reason=f"主人已取消高危动作（choice={decision.action}）。",
                matched_rule=verdict.matched_rule,
            )

        # 5. Post-approval anti-drift verification (when operating on a known HWND)
        if obs is not None and obs.hwnd != 0 and tool_name in _PHYSICAL_TOOLS:
            expected_title = (
                obs.window_title
                if obs.window_title and obs.window_title != "桌面全屏"
                else None
            )
            chk = await verify_before_commit_async(
                self.core,
                obs.hwnd,
                expected_title_substr=expected_title,
                original_window_title=obs.window_title,
            )
            if not chk.ok:
                return MiddlewareVerdict(
                    allowed=False,
                    status="aborted_drift",
                    reason=chk.reason,
                    matched_rule="post_approval_drift",
                )

        return MiddlewareVerdict(
            allowed=True,
            status="approved",
            reason=verdict.reason,
            matched_rule=verdict.matched_rule,
            red_box_jpeg=red_box_jpeg,
        )

    async def _push_handoff_alert(
        self, reason: str, obs: ObservationFrame | None, owner_id: str
    ) -> None:
        if self.gateway is None:
            return
        target = owner_id or self.gateway.config.feishu.owner_open_id
        if not target:
            return
        try:
            await self.gateway.send_text_async(target, f"⏸️ {reason}")
            if obs is not None and obs.jpeg_bytes:
                await self.gateway.send_image_bytes_async(target, obs.jpeg_bytes)
        except Exception as exc:
            logger.warning("[GuardrailMiddleware] Failed pushing handoff alert: %s", exc)

    async def _handle_takeover_pause(
        self, run_id: str, step_idx: int, tk_reason: str, owner_id: str
    ) -> MiddlewareVerdict:
        msg = f"检测到真人物理接管（{tk_reason or '键鼠介入'}），已立即暂停自动操作。"
        if self.gateway is None:
            return MiddlewareVerdict(allowed=False, status="takeover_paused", reason=msg)
        card_id = f"takeover-{run_id}-s{step_idx}"
        options = [
            {"action": "resume", "label": "▶️ 恢复自动执行", "type": "primary"},
            {"action": "abort", "label": "⏹️ 终止任务", "type": "danger"},
        ]
        await self.gateway.send_approval_card_async(
            task_id=card_id,
            action_summary=msg,
            options=options,
            title="✋ 真人物理让权暂停",
            header_template="green",
            receive_id=owner_id or None,
        )
        try:
            dec = await self.gateway.wait_for_approval(card_id, timeout_seconds=self.approval_timeout_s)
        except asyncio.TimeoutError:
            return MiddlewareVerdict(allowed=False, status="takeover_paused", reason="真人接管等待超时，任务已停止。")
        if dec.action.lower() in ("resume", "approve", "continue"):
            await asyncio.to_thread(self.core.reset_human_takeover)
            return MiddlewareVerdict(allowed=True, status="green_light", reason="已恢复自动执行。")
        return MiddlewareVerdict(allowed=False, status="cancelled", reason="主人已选择终止任务。")
