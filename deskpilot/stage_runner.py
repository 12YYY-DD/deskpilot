"""Layers 2 & 4: Short-Context Single-Stage ReAct Runner (`deepseek-chat`, max 10 steps).

Strict Invariants:
1. Context Isolation: Each stage creates a fresh local step history (max 10 steps) and discards
   all UIA process messages immediately upon stage exit — only clean blackboard files pass forward.
2. Zero Lock During LLM Calls: Acquires `DesktopSeatLock` ONLY for brief UIA observe / input act
   slices; releases `DesktopSeatLock` BEFORE every DeepSeek network call or Feishu approval wait.
3. Zero-Tolerance Compliance Handoff Gate: On EVERY step immediately after UIA snapshot, invokes
   `detect_human_handoff_gate()`. If login/QR/CAPTCHA/Turnstile/proctored closed-book exam is
   detected, executes ZERO clicks, pushes full-window screenshot to Feishu, and suspends/stops.
4. Stage 4 Draft Boundary: When `stop_on_red_light=True`, any RED_LIGHT commit/submit action is
   NEVER clicked; instead captures red-box preview and exits cleanly for Stage 5 owner review.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import subprocess
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence
from uuid import uuid4

from PIL import Image, ImageChops, ImageDraw, ImageStat
import psutil

from deskpilot.core_bridge import DeskCore, UIElement, WindowEntry
from deskpilot.gateway_feishu import FeishuGateway
from deskpilot.guardrails import (
    GuardrailVerdict,
    RiskLevel,
    capture_red_box_preview,
    detect_human_handoff_gate,
    detect_transition_loading,
    evaluate_action,
    find_passwordless_entry_button,
    verify_before_commit_async,
)
from deskpilot.llm_deepseek import DeepSeekClient
from deskpilot.scheduler import ResourceLockScheduler

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ShellApprovalRequest:
    command: str
    goal: str
    intent: str
    hwnd: int = 0
    title: str = ""


def _foreground_shell_identity(core: DeskCore, hwnd: int) -> tuple[int, str] | None:
    return next(
        ((win.pid, win.title) for win in core.list_windows() if win.hwnd == hwnd and win.foreground and win.pid),
        None,
    )


async def run_approved_shell(
    core: DeskCore,
    scheduler: ResourceLockScheduler,
    gateway: FeishuGateway | None,
    approval_prefix: str,
    current_request: Callable[[], ShellApprovalRequest],
    verdict: GuardrailVerdict,
    runner: Callable[[str, float], tuple[int, str, str]],
    *,
    receive_id: str | None,
    approval_timeout_s: float,
) -> tuple[tuple[int, str, str] | None, str]:
    if gateway is None:
        return None, "无飞书审批通道，已中止执行。"
    approved = current_request()
    if not approved.command:
        return None, "高危 Shell 缺少命令，已中止执行。"
    identity = await asyncio.to_thread(_foreground_shell_identity, core, approved.hwnd) if approved.hwnd else None
    if approved.hwnd and (identity is None or identity[1] != approved.title):
        return None, "审批前目标窗口身份已变化，已中止执行。"

    # Encode user/model text so it cannot change the card markup or spoof adjacent fields.
    fields = {"命令": approved.command, "任务": approved.goal, "动作说明": approved.intent, "护栏判定": verdict.reason}
    if identity is not None:
        fields.update({"窗口标题": approved.title, "HWND": approved.hwnd, "PID": identity[0]})
    content = json.dumps(fields, ensure_ascii=False, indent=2).replace("`", r"\u0060").replace("<", r"\u003c")
    approval_id = f"{approval_prefix}-{uuid4().hex}"
    await gateway.send_approval_card_async(
        task_id=approval_id,
        action_summary=f"```json\n{content}\n```",
        title="🔴 高危系统命令红灯确认",
        receive_id=receive_id,
    )
    try:
        decision = await gateway.wait_for_approval(approval_id, timeout_seconds=approval_timeout_s)
    except asyncio.TimeoutError:
        return None, "高危 Shell 审批超时，已中止执行。"
    if decision.task_id == approval_id and decision.action.lower() == "superseded":
        return None, "__SUPERSEDED__"
    if decision.task_id != approval_id or decision.action.lower() not in ("approve", "confirm", "submit", "ok"):
        return None, "未收到本次高危 Shell 的有效批准，已中止执行。"

    async with scheduler.acquire_bg_slot(f"{approval_id}-exec"):
        seat = scheduler.acquire_desktop_seat(f"{approval_id}-verify") if identity is not None else nullcontext()
        async with seat:
            if identity is not None:
                try:
                    fresh = await asyncio.to_thread(core.uia_snapshot, approved.hwnd, 200)
                    current_identity = await asyncio.to_thread(_foreground_shell_identity, core, approved.hwnd)
                except Exception:
                    return None, "审批后无法复核目标窗口，已中止执行。"
                if (
                    fresh.hwnd != approved.hwnd or fresh.window_title != approved.title
                    or detect_human_handoff_gate(window_title=fresh.window_title, elements=fresh.elements) is not None
                    or current_identity != identity
                ):
                    return None, "审批后目标窗口身份或合规状态已变化，已中止执行。"
            if current_request() != approved:
                return None, "审批后命令或任务上下文已变化，已中止执行。"
            return await asyncio.to_thread(runner, approved.command, 10.0), ""

# Common app/site title keywords used when resolving target_hwnd == 0 from a task hint
_HINT_WINDOW_ALIASES: dict[str, tuple[str, ...]] = {
    "学习通": ("学习通", "超星", "chaoxing", "作业", "edge", "chrome", "firefox"),
    "作业": ("作业", "学习通", "超星", "edge", "chrome", "firefox"),
    "信号与系统": ("信号与系统", "学习通", "超星", "edge", "chrome"),
    "浏览器": ("edge", "chrome", "firefox", "浏览器"),
    "edge": ("edge",),
    "chrome": ("chrome",),
    "网易云": ("网易云音乐", "cloudmusic", "网易云"),
    "音乐": ("网易云音乐", "cloudmusic", "qq音乐", "qqmusic"),
    "微信": ("微信", "wechat", "weixin"),
    "qq": ("qq", "腾讯qq"),
    "记事本": ("记事本", "notepad"),
    "计算器": ("计算器", "calculator"),
    "word": ("word", ".docx"),
    "excel": ("excel", ".xlsx"),
    "飞书": ("飞书", "lark", "feishu"),
    "deskpilot": ("deskpilot",),
}

_HINT_PROCESS_ALIASES: dict[str, tuple[str, ...]] = {
    "网易云": ("cloudmusic.exe",),
    "网易云音乐": ("cloudmusic.exe",),
    "音乐": ("cloudmusic.exe", "qqmusic.exe"),
    "qq音乐": ("qqmusic.exe",),
    "记事本": ("notepad.exe",),
    "计算器": ("calculatorapp.exe", "calc.exe"),
    "edge": ("msedge.exe",),
    "chrome": ("chrome.exe",),
    "学习通": ("msedge.exe", "chrome.exe", "firefox.exe"),
    "作业": ("msedge.exe", "chrome.exe", "firefox.exe"),
    "信号与系统": ("msedge.exe", "chrome.exe", "firefox.exe"),
    "浏览器": ("msedge.exe", "chrome.exe", "firefox.exe"),
    "微信": ("weixin.exe", "wechat.exe"),
    "qq": ("qq.exe",),
    "飞书": ("feishu.exe", "lark.exe"),
    "deskpilot": ("deskpilot.exe",),
}

_FORBIDDEN_START_MENU_KEYS: frozenset[str] = frozenset({"win", "lwin", "rwin", "meta", "super"})


def run_powershell_utf8(command: str, timeout_s: float = 10.0) -> tuple[int, str, str]:
    """Run non-interactive PowerShell 5.1 command with forced UTF-8 stdout/stderr encoding."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    wrapped = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        f"{command}"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", wrapped],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        creationflags=flags,
    )
    return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _annotate_coordinate_grid(jpeg_bytes: bytes) -> bytes:
    """Overlay a lightweight 10x10 (0.1..0.9) proportional coordinate grid with edge tick labels."""
    if not jpeg_bytes:
        return jpeg_bytes
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            base = img.convert("RGBA")
            w, h = base.size
            if w < 80 or h < 80:
                return jpeg_bytes
            overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            line_color = (0, 220, 255, 90)
            pill_bg = (0, 0, 0, 175)
            text_color = (255, 240, 80, 255)

            for idx in range(1, 10):
                frac = idx / 10.0
                label = f".{idx}"
                gx = int(round(w * frac))
                gy = int(round(h * frac))
                draw.line([(gx, 0), (gx, h)], fill=line_color, width=1)
                draw.line([(0, gy), (w, gy)], fill=line_color, width=1)

                # Top edge X tick label
                tx = max(2, min(w - 22, gx - 8))
                draw.rectangle([(tx - 1, 2), (tx + 18, 15)], fill=pill_bg)
                draw.text((tx + 1, 3), label, fill=text_color)

                # Left edge Y tick label
                ty = max(18, min(h - 16, gy - 6))
                draw.rectangle([(2, ty - 1), (21, ty + 12)], fill=pill_bg)
                draw.text((4, ty), label, fill=text_color)

            merged = Image.alpha_composite(base, overlay).convert("RGB")
            out = io.BytesIO()
            merged.save(out, format="JPEG", quality=85, optimize=True)
            return out.getvalue()
    except Exception as exc:
        logger.debug("[StageRunner] _annotate_coordinate_grid fallback to raw: %s", exc)
        return jpeg_bytes


def _compute_frame_mad(prev_jpeg: bytes, cur_jpeg: bytes) -> float:
    """Compute mean absolute grayscale difference (0..255) on 160x100 thumbnails."""
    if not prev_jpeg or not cur_jpeg:
        return 255.0
    try:
        with Image.open(io.BytesIO(prev_jpeg)) as im1, Image.open(io.BytesIO(cur_jpeg)) as im2:
            g1 = im1.convert("L").resize((160, 100), Image.Resampling.BILINEAR)
            g2 = im2.convert("L").resize((160, 100), Image.Resampling.BILINEAR)
            diff = ImageChops.difference(g1, g2)
            return float(ImageStat.Stat(diff).mean[0])
    except Exception:
        return 255.0


def _resolve_ratio_xy(
    rx_val: Any,
    ry_val: Any,
    rect: tuple[int, int, int, int],
) -> tuple[int, int] | None:
    try:
        rx = max(0.0, min(1.0, float(rx_val)))
        ry = max(0.0, min(1.0, float(ry_val)))
    except (TypeError, ValueError):
        return None
    x1, y1, x2, y2 = rect
    cx = x1 + int(round(rx * max(1, x2 - x1)))
    cy = y1 + int(round(ry * max(1, y2 - y1)))
    return (cx, cy)


def _resolve_action_xy(
    action: dict[str, Any],
    target_el: UIElement | None,
    snap_rect: tuple[int, int, int, int],
) -> tuple[int, int] | None:
    """Orthogonal coordinate resolver supporting element_id, relative (rx, ry), or absolute (x, y)."""
    has_el_id = isinstance(action.get("element_id"), int)
    has_ratio = action.get("rx") is not None and action.get("ry") is not None
    if has_el_id and target_el is not None:
        return target_el.center
    if has_ratio:
        pt = _resolve_ratio_xy(action.get("rx"), action.get("ry"), snap_rect)
        if pt is not None:
            return pt
    if target_el is not None:
        return target_el.center
    if action.get("x") is not None and action.get("y") is not None:
        try:
            return (int(round(float(action["x"]))), int(round(float(action["y"]))))
        except (TypeError, ValueError):
            return None
    return None


def _resolve_hwnd_proc_name(core: DeskCore, hwnd: int) -> str:
    if hwnd <= 0:
        return ""
    try:
        for w in core.list_windows():
            if w.hwnd == hwnd:
                return _get_proc_name_lower(w.pid)
    except Exception:
        pass
    return ""


def _get_proc_name_lower(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return (psutil.Process(pid).name() or "").strip().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return ""


_GENERIC_TASK_HINT_WORDS: frozenset[str] = frozenset({"作业", "信号与系统"})


def _extract_explicit_app_hint(hint_text: str) -> str:
    """Extract an explicitly named application token from hint_text (excluding generic homework terms)."""
    low = (hint_text or "").strip().lower()
    if not low:
        return ""
    keys: set[str] = set(_HINT_PROCESS_ALIASES.keys()) | set(_HINT_WINDOW_ALIASES.keys())
    for k in sorted(keys, key=len, reverse=True):
        if k in _GENERIC_TASK_HINT_WORDS:
            continue
        if k in low:
            return k
    return ""


def _resolve_target_window(
    core: DeskCore,
    hint_text: str = "",
    *,
    exclude_titles: Sequence[str] = ("Antigravity",),
    exclude_processes: Sequence[str] = ("antigravity.exe",),
    allowed_processes: Sequence[str] = (),
    strict_hint_only: bool = False,
) -> WindowEntry | None:
    """Resolve best target WindowEntry when caller passes target_hwnd == 0.

    Selection order:
    1. Exclude windows matching `exclude_titles` or `exclude_processes` (e.g. antigravity.exe),
       and when `allowed_processes` is non-empty strictly restrict to that process whitelist.
    2. If hint_text is provided:
       a) Non-minimized window matching hint title keywords/aliases.
       b) Non-minimized window matching hint process aliases (e.g. cloudmusic.exe when title is a song name).
       c) Eligible (incl. minimized taskbar) window matching hint title keywords/aliases.
       d) Eligible (incl. minimized taskbar) window matching hint process aliases.
    3. Foreground window in `non_min` (or `eligible` / `windows`).
    4. First visible window in `non_min` (or `eligible` / `windows`).
    """
    windows: list[WindowEntry] = core.list_windows()
    if not windows:
        return None

    excl_low = tuple(e.lower() for e in exclude_titles if e)
    excl_procs = frozenset(p.lower() for p in exclude_processes if p)
    allow_procs = frozenset(p.lower() for p in allowed_processes if p)

    proc_cache: dict[int, str] = {}

    def _proc_of(w: WindowEntry) -> str:
        if w.pid not in proc_cache:
            proc_cache[w.pid] = _get_proc_name_lower(w.pid)
        return proc_cache[w.pid]

    def _is_excluded(w: WindowEntry) -> bool:
        tlow = w.title.lower()
        if any(ex in tlow for ex in excl_low):
            return True
        if excl_procs and _proc_of(w) in excl_procs:
            return True
        return False

    eligible = [w for w in windows if not _is_excluded(w)]
    if allow_procs:
        eligible = [w for w in eligible if _proc_of(w) in allow_procs]
        if not eligible:
            return None
    non_min = [w for w in eligible if not w.minimized]

    hint_low = (hint_text or "").strip().lower()
    if hint_low:
        keywords: list[str] = []
        for k, mapped in _HINT_WINDOW_ALIASES.items():
            if k in hint_low:
                keywords.extend(mapped)
        for tok in re.findall(r"[\u4e00-\u9fff]{2,6}|[a-z0-9]{3,16}", hint_low):
            if tok not in keywords:
                keywords.append(tok)

        proc_targets: list[str] = []
        for k, pnames in _HINT_PROCESS_ALIASES.items():
            if k in hint_low:
                for pn in pnames:
                    if pn not in proc_targets:
                        proc_targets.append(pn)

        # Tier 1: non-minimized title keyword match
        for kw in keywords:
            for w in non_min:
                if kw in w.title.lower():
                    return w
        # Tier 2: non-minimized process alias match
        if proc_targets:
            for pn in proc_targets:
                for w in non_min:
                    if _proc_of(w) == pn:
                        return w
        # Tier 3: eligible (including minimized taskbar) title keyword match
        for kw in keywords:
            for w in eligible:
                if kw in w.title.lower():
                    return w
        # Tier 4: eligible (including minimized taskbar) process alias match
        if proc_targets:
            for pn in proc_targets:
                for w in eligible:
                    if _proc_of(w) == pn:
                        return w
        if strict_hint_only:
            return None

    if strict_hint_only:
        return None

    pool = non_min or eligible or windows
    for w in pool:
        if w.foreground:
            return w

    return pool[0]


def resolve_target_hwnd(
    core: DeskCore,
    hint_text: str = "",
    *,
    exclude_titles: Sequence[str] = ("Antigravity",),
    exclude_processes: Sequence[str] = ("antigravity.exe",),
    allowed_processes: Sequence[str] = (),
) -> int:
    """Resolve a concrete non-zero HWND when caller passes target_hwnd == 0."""
    win = _resolve_target_window(
        core,
        hint_text,
        exclude_titles=exclude_titles,
        exclude_processes=exclude_processes,
        allowed_processes=allowed_processes,
    )
    return win.hwnd if win is not None else 0


@dataclass(slots=True)
class StageResult:
    ok: bool
    status: str  # "completed" | "ready_for_red_light_review" | "human_handoff" | "max_steps" | "cancelled" | "error"
    steps_taken: int = 0
    clicks_executed: int = 0
    window_title: str = ""
    resolved_hwnd: int = 0
    reason: str = ""
    extracted_texts: list[str] = field(default_factory=list)
    deferred_red_light_element: UIElement | None = None
    preview_jpeg: bytes = b""
    handoff_verdict: GuardrailVerdict | None = None


class StageRunner:
    """Executes one isolated blackboard stage with short-context ReAct and strict guardrails."""

    def __init__(
        self,
        core: DeskCore,
        scheduler: ResourceLockScheduler,
        llm: DeepSeekClient | None,
        *,
        gateway: FeishuGateway | None = None,
        app_launcher: Any | None = None,
        captures_dir: Path | None = None,
        ps_runner_fn: Callable[[str, float], tuple[int, str, str]] | None = None,
        max_steps: int = 10,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self.llm = llm
        self.gateway = gateway
        self.app_launcher = app_launcher
        self.captures_dir = Path(captures_dir) if captures_dir is not None else None
        self._ps_runner_fn = ps_runner_fn or run_powershell_utf8
        self.max_steps = max(1, min(int(max_steps), 20))

    async def _notify_human_handoff(
        self,
        task_id: str,
        target_hwnd: int,
        verdict: GuardrailVerdict,
        *,
        receive_id: str | None = None,
        allow_human_resume: bool = False,
        approval_timeout_s: float = 600.0,
    ) -> tuple[bool, bytes]:
        """Capture full window screenshot and push Feishu human-handoff alert (0 clicks executed!)."""
        preview = b""
        try:
            cap = await asyncio.to_thread(self.core.capture_screen, target_hwnd, None, "jpeg", 82)
            preview = cap.data
        except Exception as exc:
            logger.warning("[StageRunner] Handoff screenshot failed: %s", exc)

        if self.gateway is None:
            return (False, preview)

        owner_id = receive_id or self.gateway.config.feishu.owner_open_id
        if not allow_human_resume:
            if owner_id:
                await self.gateway.send_text_async(owner_id, f"⏸️ {verdict.reason}")
                if preview:
                    await self.gateway.send_image_bytes_async(owner_id, preview)
            return (False, preview)

        handoff_id = f"handoff-{task_id}"
        options = [
            {"action": "continue", "label": "▶️ 我已人工处理，继续执行", "type": "primary"},
            {"action": "abort", "label": "⏹️ 终止任务", "type": "danger"},
        ]
        await self.gateway.send_approval_card_async(
            task_id=handoff_id,
            action_summary=verdict.reason,
            red_box_jpeg_bytes=preview or None,
            options=options,
            title="⏸️ 合规/风控人工接管停机（严禁绕过）",
            header_template="orange",
            receive_id=owner_id,
        )
        try:
            dec = await self.gateway.wait_for_approval(handoff_id, timeout_seconds=approval_timeout_s)
            return (dec.action.lower() in ("continue", "resume", "approve"), preview)
        except asyncio.TimeoutError:
            return (False, preview)

    async def run_stage(
        self,
        task_id: str,
        *,
        stage_goal: str,
        target_hwnd: int,
        extra_context: str = "",
        allowed_processes: Sequence[str] = (),
        max_steps: int | None = None,
        stop_on_red_light: bool = True,
        in_form_input: bool = False,
        allow_human_resume: bool = False,
        receive_id: str | None = None,
        shell_approval_timeout_s: float = 300.0,
    ) -> StageResult:
        """Run a single isolated stage; destroys all local UIA history on return."""
        limit = min(int(max_steps or self.max_steps), 12)
        local_history: list[dict[str, str]] = []  # Destroyed automatically on stage exit
        clicks_executed = 0
        last_title = ""
        allow_set = frozenset(p.lower() for p in allowed_processes if p)

        # Resolve a real non-zero HWND upfront when caller passes target_hwnd == 0
        active_hwnd = int(target_hwnd)
        first_focus_wait_ms = 0
        if active_hwnd == 0:
            if allow_set:
                resolved_win = await asyncio.to_thread(
                    _resolve_target_window,
                    self.core,
                    stage_goal,
                    allowed_processes=allowed_processes,
                )
                if resolved_win is None:
                    return StageResult(
                        ok=False,
                        status="error",
                        steps_taken=0,
                        clicks_executed=0,
                        resolved_hwnd=0,
                        reason=f"未找到白名单进程窗口（{', '.join(sorted(allow_set))}），已拒绝操作无关窗口。",
                    )
                active_hwnd = resolved_win.hwnd
                if resolved_win.minimized:
                    first_focus_wait_ms = 180
            else:
                app_hint = _extract_explicit_app_hint(stage_goal)
                strict_win = (
                    await asyncio.to_thread(
                        _resolve_target_window, self.core, stage_goal, strict_hint_only=True
                    )
                    if app_hint
                    else None
                )
                if strict_win is not None:
                    active_hwnd = strict_win.hwnd
                    if strict_win.minimized:
                        first_focus_wait_ms = 180
                elif app_hint and self.app_launcher is not None:
                    launch_res = await self.app_launcher.launch_and_watch(
                        f"{task_id}-ensure", app_hint, notify_feishu=False
                    )
                    if not launch_res.ok or int(launch_res.ready_hwnd) == 0:
                        return StageResult(
                            ok=False,
                            status="error",
                            steps_taken=0,
                            clicks_executed=0,
                            resolved_hwnd=0,
                            reason=launch_res.detail or f"未能调动目标应用「{app_hint}」。",
                        )
                    active_hwnd = int(launch_res.ready_hwnd)
                    first_focus_wait_ms = 120
                else:
                    resolved_win = await asyncio.to_thread(_resolve_target_window, self.core, stage_goal)
                    if resolved_win is not None:
                        active_hwnd = resolved_win.hwnd
                        if resolved_win.minimized:
                            first_focus_wait_ms = 180
        else:
            try:
                cur_wins = await asyncio.to_thread(self.core.list_windows)
                for w in cur_wins:
                    if w.hwnd == active_hwnd and w.minimized:
                        first_focus_wait_ms = 180
                        break
            except Exception:
                pass

        active_proc = await asyncio.to_thread(_resolve_hwnd_proc_name, self.core, active_hwnd) if active_hwnd != 0 else ""
        if allow_set and active_proc and active_proc not in allow_set:
            return StageResult(
                ok=False,
                status="error",
                steps_taken=0,
                clicks_executed=0,
                resolved_hwnd=active_hwnd,
                reason=f"目标窗口进程 '{active_proc}' 不在白名单（{', '.join(sorted(allow_set))}）内，已拦截。",
            )
        last_captured_jpeg = b""
        prev_raw_jpeg = b""
        prev_uia_sig: tuple[tuple[str, str, str], ...] | None = None
        prev_executed_input = False
        passwordless_clicked = False
        loading_waits = 0
        step_idx = 0

        while step_idx < limit:
            step_idx += 1
            # -----------------------------------------------------------------
            # 1. Short-slice DesktopSeatLock: Observe active surface UIA & compliance gate
            # -----------------------------------------------------------------
            async with self.scheduler.acquire_desktop_seat(
                f"{task_id}-obs-{step_idx}",
                expected_hwnd=active_hwnd,
                wait_settled_ms=(first_focus_wait_ms if step_idx == 1 else 0),
                take_snapshot=(active_hwnd == 0),
                uia_max_elements=200,
            ) as seat:
                snap = seat.snapshot
                if snap is None:
                    return StageResult(
                        ok=False,
                        status="error",
                        steps_taken=step_idx,
                        clicks_executed=clicks_executed,
                        resolved_hwnd=active_hwnd,
                        reason=f"无法获取窗口 hwnd={active_hwnd} 的 UIA 快照。",
                    )
                if active_hwnd == 0 and snap.hwnd != 0:
                    active_hwnd = snap.hwnd
                    active_proc = await asyncio.to_thread(_resolve_hwnd_proc_name, self.core, active_hwnd)
                surface_hwnd = snap.hwnd or active_hwnd
                last_title = snap.window_title
                handoff = detect_human_handoff_gate(window_title=snap.window_title, elements=snap.elements)
                entry_btn = (
                    find_passwordless_entry_button(snap.elements, window_title=snap.window_title)
                    if (handoff is None and not passwordless_clicked)
                    else None
                )
                loading_kw = (
                    detect_transition_loading(snap.elements, window_title=snap.window_title)
                    if (handoff is None and entry_btn is None)
                    else ""
                )
                if entry_btn is not None:
                    await asyncio.to_thread(self.core.click, *entry_btn.center)
                    clicks_executed += 1
                    passwordless_clicked = True
            # <<< DesktopSeatLock RELEASED before handoff alert, settle sleep, or LLM call! >>>

            if entry_btn is not None:
                await asyncio.sleep(0.45)
                continue

            if loading_kw and loading_waits < 10:
                loading_waits += 1
                step_idx -= 1  # Do not consume an LLM step budget while waiting on transient splash
                await asyncio.sleep(0.6)
                try:
                    refreshed_win = await asyncio.to_thread(
                        _resolve_target_window,
                        self.core,
                        last_title or stage_goal,
                        allowed_processes=allowed_processes,
                    )
                    if refreshed_win is not None and refreshed_win.hwnd != 0:
                        active_hwnd = refreshed_win.hwnd
                except Exception:
                    pass
                continue
            loading_waits = 0

            if handoff is not None:
                resumed, preview = await self._notify_human_handoff(
                    f"{task_id}-s{step_idx}",
                    surface_hwnd,
                    handoff,
                    receive_id=receive_id,
                    allow_human_resume=allow_human_resume,
                )
                if resumed:
                    continue
                return StageResult(
                    ok=False,
                    status="human_handoff",
                    steps_taken=step_idx,
                    clicks_executed=clicks_executed,
                    window_title=last_title,
                    resolved_hwnd=active_hwnd,
                    reason=handoff.reason,
                    preview_jpeg=preview,
                    handoff_verdict=handoff,
                )

            if self.llm is None:
                return StageResult(
                    ok=False,
                    status="error",
                    steps_taken=step_idx,
                    clicks_executed=clicks_executed,
                    window_title=last_title,
                    resolved_hwnd=active_hwnd,
                    reason="DeepSeek 客户端未配置，无法执行通用阶段决策。",
                )

            # -----------------------------------------------------------------
            # 2. Always-Open Eyes: Per-step C++ SoM capture + 10x10 grid + MAD stagnation check
            # -----------------------------------------------------------------
            cur_raw_jpeg = b""
            annotated_jpg: bytes | None = None
            som_boxes = [
                el.to_som_box("blue")
                for el in snap.elements[:30]
                if el.width > 0 and el.height > 0
            ]
            try:
                cap_step = await asyncio.to_thread(
                    self.core.capture_screen,
                    surface_hwnd,
                    som_boxes or None,
                    "jpeg",
                    82,
                )
                cur_raw_jpeg = cap_step.data or b""
                if cur_raw_jpeg:
                    annotated_jpg = await asyncio.to_thread(_annotate_coordinate_grid, cur_raw_jpeg)
            except Exception as exc:
                logger.debug("[StageRunner] Per-step screenshot degraded cleanly: %s", exc)

            cur_uia_sig = tuple((el.role, el.name, el.value) for el in snap.elements)
            stagnation_note = ""
            if step_idx > 1 and prev_executed_input and cur_uia_sig == prev_uia_sig:
                if prev_raw_jpeg and cur_raw_jpeg:
                    frame_mad = await asyncio.to_thread(_compute_frame_mad, prev_raw_jpeg, cur_raw_jpeg)
                    if frame_mad < 0.8:
                        stagnation_note = (
                            f"[画面无变化告警] 上一步操作后画面灰度差 MAD={frame_mad:.2f} (< 0.8) 且 UIA 未变化，"
                            "严禁重复相同无效动作，请立即临场换招（改点截图比例坐标 rx,ry、右键、快捷键或 shell）。"
                        )
                elif cur_uia_sig:
                    stagnation_note = (
                        "[画面无变化告警] 上一步操作后 UIA 列表未发生变化，严禁重复相同无效动作，请立即临场换招。"
                    )

            merged_extra = extra_context
            if stagnation_note:
                merged_extra = f"{merged_extra}\n{stagnation_note}".strip() if merged_extra else stagnation_note

            step_res = await self.llm.step_action(
                stage_goal,
                snap.elements,
                window_title=snap.window_title,
                history=local_history,
                extra_context=merged_extra,
                image_bytes=annotated_jpg,
            )
            action = step_res.action or {}
            atype = str(action.get("type", "") or "").strip().lower()

            if step_res.done or atype == "done":
                return StageResult(
                    ok=True,
                    status="completed",
                    steps_taken=step_idx,
                    clicks_executed=clicks_executed,
                    window_title=last_title,
                    resolved_hwnd=active_hwnd,
                    reason=step_res.thought or "阶段目标已完成。",
                    preview_jpeg=last_captured_jpeg,
                )

            if atype == "handoff":
                v = GuardrailVerdict(
                    level=RiskLevel.HUMAN_HANDOFF_GATE,
                    reason=str(action.get("reason", "") or "模型检测到需要人工接管的门禁页面。"),
                    matched_rule="llm_requested_handoff",
                )
                resumed, preview = await self._notify_human_handoff(
                    f"{task_id}-llm-h{step_idx}",
                    active_hwnd,
                    v,
                    receive_id=receive_id,
                    allow_human_resume=allow_human_resume,
                )
                if resumed:
                    continue
                return StageResult(
                    ok=False,
                    status="human_handoff",
                    steps_taken=step_idx,
                    clicks_executed=clicks_executed,
                    window_title=last_title,
                    resolved_hwnd=active_hwnd,
                    reason=v.reason,
                    preview_jpeg=preview,
                    handoff_verdict=v,
                )

            # Resolve target UIElement from current snapshot
            target_el: UIElement | None = None
            el_id = action.get("element_id")
            if isinstance(el_id, int):
                for el in snap.elements:
                    if el.id == el_id:
                        target_el = el
                        break
            if target_el is None and action.get("target_name"):
                target_el = snap.find_by_name(str(action["target_name"]), exact=False)

            # -----------------------------------------------------------------
            # 3. Guardrail Evaluation & Stage 4 Draft Boundary Protection
            # -----------------------------------------------------------------
            step_intent = str(action.get("intent", "") or "")
            verdict = evaluate_action(
                action,
                target_element=target_el,
                window_title=snap.window_title,
                elements=snap.elements,
                in_chat_or_form_input=in_form_input,
                action_intent=step_intent,
            )

            if verdict.level == RiskLevel.HUMAN_HANDOFF_GATE:
                _, preview = await self._notify_human_handoff(
                    f"{task_id}-g{step_idx}",
                    active_hwnd,
                    verdict,
                    receive_id=receive_id,
                    allow_human_resume=False,
                )
                return StageResult(
                    ok=False,
                    status="human_handoff",
                    steps_taken=step_idx,
                    clicks_executed=clicks_executed,
                    window_title=last_title,
                    resolved_hwnd=active_hwnd,
                    reason=verdict.reason,
                    preview_jpeg=preview,
                    handoff_verdict=verdict,
                )

            if verdict.level == RiskLevel.RED_LIGHT:
                preview_jpg = b""
                if atype != "shell":
                    preview_jpg = await asyncio.to_thread(
                        capture_red_box_preview, self.core, surface_hwnd, target_el
                    )
                if stop_on_red_light:
                    # Stage 4 draft boundary: NEVER click submit; hand over to Stage 5 red-box review!
                    return StageResult(
                        ok=True,
                        status="ready_for_red_light_review",
                        steps_taken=step_idx,
                        clicks_executed=clicks_executed,
                        window_title=snap.window_title,
                        resolved_hwnd=active_hwnd,
                        reason=f"阶段 4 预填边界触发：已拦截红灯按钮（{verdict.matched_keyword}），转入阶段 5 红框终审。",
                        deferred_red_light_element=target_el,
                        preview_jpeg=preview_jpg,
                    )

                if atype == "shell":
                    def current_shell_request() -> ShellApprovalRequest:
                        cmd = str(action.get("command") or action.get("cmd") or "").strip()
                        if str(action.get("type") or "").strip().lower() != "shell":
                            cmd = ""
                        intent = str(action.get("intent") or "").strip()
                        return ShellApprovalRequest(cmd, stage_goal, intent, snap.hwnd, snap.window_title)

                    execution, reason = await run_approved_shell(
                        self.core, self.scheduler, self.gateway, f"{task_id}-red-{step_idx}",
                        current_shell_request, verdict, self._ps_runner_fn,
                        receive_id=receive_id, approval_timeout_s=shell_approval_timeout_s,
                    )
                    if execution is None:
                        st_code = "superseded" if reason == "__SUPERSEDED__" else "cancelled"
                        st_msg = "已被新指令替代，旧高危命令审批已静默撤回。" if st_code == "superseded" else reason
                        return StageResult(
                            ok=False, status=st_code, steps_taken=step_idx,
                            clicks_executed=clicks_executed, window_title=snap.window_title,
                            resolved_hwnd=active_hwnd, reason=st_msg,
                        )
                    rc, sh_out, sh_err = execution
                    local_history.append(
                        {
                            "role": "assistant",
                            "content": f"step {step_idx}: red-light shell rc={rc} out={(sh_out or sh_err)[:200]}",
                        }
                    )
                    if len(local_history) > 6:
                        local_history = local_history[-6:]
                    prev_uia_sig = cur_uia_sig
                    prev_raw_jpeg = cur_raw_jpeg
                    prev_executed_input = True
                    continue

                # Non-Stage-4 explicit red-light approval
                if self.gateway is None:
                    return StageResult(
                        ok=False,
                        status="cancelled",
                        steps_taken=step_idx,
                        clicks_executed=clicks_executed,
                        window_title=snap.window_title,
                        resolved_hwnd=active_hwnd,
                        reason="无飞书审批通道，拒绝执行红灯动作。",
                    )
                appr_id = f"{task_id}-red-{step_idx}"
                await self.gateway.send_approval_card_async(
                    task_id=appr_id,
                    action_summary=verdict.reason,
                    red_box_jpeg_bytes=preview_jpg or None,
                    receive_id=receive_id,
                )
                dec = await self.gateway.wait_for_approval(appr_id)
                if dec.action.lower() == "superseded":
                    return StageResult(
                        ok=False,
                        status="superseded",
                        steps_taken=step_idx,
                        clicks_executed=clicks_executed,
                        window_title=snap.window_title,
                        resolved_hwnd=active_hwnd,
                        reason="已被新指令替代，旧红灯动作已静默撤回。",
                    )
                if dec.action.lower() not in ("approve", "confirm", "submit", "ok"):
                    return StageResult(
                        ok=False,
                        status="cancelled",
                        steps_taken=step_idx,
                        clicks_executed=clicks_executed,
                        window_title=snap.window_title,
                        resolved_hwnd=active_hwnd,
                        reason="主人取消了红灯动作。",
                    )
                async with self.scheduler.acquire_desktop_seat(f"{task_id}-red-act-{step_idx}", expected_hwnd=0):
                    chk = await verify_before_commit_async(
                        self.core,
                        surface_hwnd,
                        expected_title_substr=snap.window_title,
                        original_window_title=snap.window_title,
                        expected_button_name=(target_el.name if target_el else None),
                    )
                    if not chk.ok or chk.refreshed_button is None:
                        return StageResult(
                            ok=False,
                            status="error",
                            steps_taken=step_idx,
                            clicks_executed=clicks_executed,
                            window_title=snap.window_title,
                            resolved_hwnd=active_hwnd,
                            reason=chk.reason,
                        )
                    await asyncio.to_thread(self.core.click, *chk.refreshed_button.center)
                    clicks_executed += 1
                local_history.append({"role": "assistant", "content": f"step {step_idx}: red-light click ok"})
                if len(local_history) > 6:
                    local_history = local_history[-6:]
                prev_uia_sig = cur_uia_sig
                prev_raw_jpeg = cur_raw_jpeg
                prev_executed_input = True
                continue

            # -----------------------------------------------------------------
            # 4. Execute verified GREEN_LIGHT action (Right hand: CAP_BG shell | Left hand: short-slice seat)
            # -----------------------------------------------------------------
            if atype == "shell":
                cmd = str(action.get("command") or action.get("cmd") or "").strip()
                if cmd:
                    async with self.scheduler.acquire_bg_slot(f"{task_id}-sh-{step_idx}"):
                        try:
                            rc, sh_out, sh_err = await asyncio.to_thread(self._ps_runner_fn, cmd, 10.0)
                            sh_summary = f"rc={rc} out={(sh_out or sh_err)[:240]}"
                        except Exception as exc:
                            sh_summary = f"error={exc}"
                else:
                    sh_summary = "skipped (empty command)"
                prev_uia_sig = cur_uia_sig
                prev_raw_jpeg = cur_raw_jpeg
                prev_executed_input = False
                local_history.append(
                    {"role": "assistant", "content": f"step {step_idx}: shell {sh_summary}"}
                )
                if len(local_history) > 6:
                    local_history = local_history[-6:]
                continue

            executed_click_or_key = False
            async with self.scheduler.acquire_desktop_seat(
                f"{task_id}-act-{step_idx}", expected_hwnd=active_hwnd
            ):
                if atype in ("click", "click_ratio", "double_click", "right_click"):
                    pt = _resolve_action_xy(action, target_el, snap.rect)
                    if pt is not None:
                        cx, cy = pt
                        if atype == "double_click":
                            await asyncio.to_thread(self.core.double_click, cx, cy)
                        elif atype == "right_click":
                            await asyncio.to_thread(self.core.right_click, cx, cy)
                        else:
                            await asyncio.to_thread(self.core.click, cx, cy)
                        clicks_executed += 1
                        executed_click_or_key = True
                elif atype == "set_slider" and target_el is not None:
                    try:
                        pct = max(0.0, min(100.0, float(action.get("percent", 50.0))))
                    except (TypeError, ValueError):
                        pct = 50.0
                    sx1, sy1, sx2, sy2 = target_el.rect
                    sw = max(1, sx2 - sx1)
                    pad = min(4, max(0, sw // 6))
                    span = max(1, sw - 2 * pad)
                    cx = (sx1 + pad) + int(round((pct / 100.0) * span))
                    cy = (sy1 + sy2) // 2
                    await asyncio.to_thread(self.core.click, cx, cy)
                    clicks_executed += 1
                    executed_click_or_key = True
                elif atype == "drag":
                    if (
                        action.get("rx1") is not None
                        and action.get("ry1") is not None
                        and action.get("rx2") is not None
                        and action.get("ry2") is not None
                    ):
                        p1 = _resolve_ratio_xy(action.get("rx1"), action.get("ry1"), snap.rect)
                        p2 = _resolve_ratio_xy(action.get("rx2"), action.get("ry2"), snap.rect)
                        dx1, dy1 = p1 if p1 is not None else (0, 0)
                        dx2, dy2 = p2 if p2 is not None else (0, 0)
                    else:
                        dx1 = int(action.get("x1", 0))
                        dy1 = int(action.get("y1", 0))
                        dx2 = int(action.get("x2", 0))
                        dy2 = int(action.get("y2", 0))
                    dsteps = int(action.get("steps", 10))
                    await asyncio.to_thread(self.core.drag, dx1, dy1, dx2, dy2, dsteps)
                    clicks_executed += 1
                    executed_click_or_key = True
                elif atype == "clear_input":
                    pt = _resolve_action_xy(action, target_el, snap.rect)
                    if pt is not None:
                        await asyncio.to_thread(self.core.click, *pt)
                        clicks_executed += 1
                    try:
                        await asyncio.to_thread(self.core.hotkey, ["ctrl", "a"], False)
                        await asyncio.sleep(0.02)
                        await asyncio.to_thread(self.core.key, "backspace", False)
                        await asyncio.sleep(0.02)
                    except Exception:
                        pass
                    executed_click_or_key = True
                elif atype == "paste_text":
                    pt = _resolve_action_xy(action, target_el, snap.rect)
                    if pt is not None:
                        await asyncio.to_thread(self.core.click, *pt)
                        clicks_executed += 1
                        executed_click_or_key = True
                    txt = str(action.get("text", "") or "")
                    should_replace = (
                        bool(action.get("replace", False))
                        or str(action.get("write_mode", "") or "").strip().lower() == "replace"
                        or (
                            bool(txt)
                            and target_el is not None
                            and target_el.role in ("Edit", "ComboBox")
                            and bool(target_el.value)
                            and bool(re.match(r"^[A-Za-z]:\\", txt))
                        )
                    )
                    if should_replace:
                        try:
                            await asyncio.to_thread(self.core.hotkey, ["ctrl", "a"], False)
                            await asyncio.sleep(0.02)
                            await asyncio.to_thread(self.core.key, "backspace", False)
                            await asyncio.sleep(0.02)
                        except Exception:
                            pass
                        executed_click_or_key = True
                    if txt:
                        await asyncio.to_thread(self.core.paste_text_atomic, txt, True)
                        executed_click_or_key = True
                elif atype == "paste_files":
                    pt = _resolve_action_xy(action, target_el, snap.rect)
                    if pt is not None:
                        await asyncio.to_thread(self.core.click, *pt)
                        clicks_executed += 1
                        executed_click_or_key = True
                    raw_paths = action.get("paths") or []
                    if isinstance(raw_paths, str):
                        raw_paths = [raw_paths]
                    paths = [str(p) for p in raw_paths if str(p).strip()]
                    if paths:
                        await asyncio.to_thread(self.core.paste_files_atomic, paths, True)
                        executed_click_or_key = True
                elif atype == "key":
                    key_name = str(action.get("key", "") or "").strip()
                    if key_name.lower() in _FORBIDDEN_START_MENU_KEYS:
                        logger.warning("[StageRunner] Blocked forbidden Start-Menu key '%s'", key_name)
                        local_history.append(
                            {
                                "role": "assistant",
                                "content": (
                                    f"step {step_idx}: 禁止按 {key_name} 唤起开始菜单，请改用 UIA 控件、"
                                    "比例坐标 (rx, ry) 或安全快捷键。"
                                ),
                            }
                        )
                        prev_uia_sig = cur_uia_sig
                        prev_raw_jpeg = cur_raw_jpeg
                        prev_executed_input = False
                        continue
                    await asyncio.to_thread(self.core.key, key_name, False)
                    executed_click_or_key = True
                elif atype == "hotkey":
                    await asyncio.to_thread(self.core.hotkey, list(action.get("keys") or []), False)
                    executed_click_or_key = True
                elif atype == "scroll":
                    delta = int(action.get("delta", -120))
                    pt = _resolve_action_xy(action, target_el, snap.rect)
                    if pt is not None:
                        await asyncio.to_thread(self.core.scroll, delta, pt[0], pt[1])
                    else:
                        await asyncio.to_thread(self.core.scroll, delta)
                    executed_click_or_key = True
                elif atype == "capture_window":
                    cap_win = await asyncio.to_thread(
                        self.core.capture_screen, surface_hwnd, None, "jpeg", 82
                    )
                    last_captured_jpeg = cap_win.data
                    if self.captures_dir is not None:
                        try:
                            self.captures_dir.mkdir(parents=True, exist_ok=True)
                            ts_cap = datetime.now().strftime("%Y%m%d_%H%M%S")
                            cap_path = self.captures_dir / f"capture_{ts_cap}.jpg"
                            if cap_path.exists():
                                cap_path = self.captures_dir / f"capture_{ts_cap}_{step_idx}.jpg"
                            cap_path.write_bytes(cap_win.data)
                        except OSError as exc:
                            logger.debug("[StageRunner] Failed saving capture copy: %s", exc)
                    if self.gateway is not None:
                        target_owner = receive_id or self.gateway.config.feishu.owner_open_id
                        if target_owner:
                            await self.gateway.send_image_bytes_async(target_owner, cap_win.data)
                elif atype == "wait":
                    await asyncio.sleep(min(0.4, float(action.get("seconds", 0.2))))

            # Post-action settle sleep strictly OUTSIDE DesktopSeatLock (0 ms lock held)
            prev_uia_sig = cur_uia_sig
            prev_raw_jpeg = cur_raw_jpeg
            prev_executed_input = executed_click_or_key
            if executed_click_or_key:
                await asyncio.sleep(0.18)

            local_history.append(
                {"role": "assistant", "content": f"step {step_idx}: executed {atype} ({step_res.thought[:40]})"}
            )
            if len(local_history) > 6:
                local_history = local_history[-6:]

        return StageResult(
            ok=False,
            status="max_steps",
            steps_taken=limit,
            clicks_executed=clicks_executed,
            window_title=last_title,
            resolved_hwnd=active_hwnd,
            reason=f"达到单阶段步数上限（{limit} 步）未完成。",
        )
