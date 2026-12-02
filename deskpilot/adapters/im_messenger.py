"""Layer 2 & 3 Adapter: Declarative Multi-IM Draft & Red-Light Confirmed Sender (WeChat / QQ / Feishu).

General Cross-IM Architecture:
- Declarative `IMAppProfile` registry (`IM_APP_PROFILES`) defines process names, title keywords,
  wake/search/send hotkeys, and `multi_instance_on_relaunch` protection per IM client (WeChat,
  QQ, Feishu/Lark, or any custom IM fallback).
- Universal window discovery & anti-multi-instance wake (`_find_or_wake_im_window`):
  1. First matches existing windows INCLUDING minimized taskbar windows (preferring non-login
     larger main windows) and restores them in-place via `SW_RESTORE` (`wait_settled_ms=220`).
  2. If tray-hidden while process is already running AND `profile.multi_instance_on_relaunch=True`
     (e.g. WeChat 4.2 `Weixin.exe`), strictly forbids re-executing `.exe` and wakes only via
     `profile.wake_hotkey` (e.g. `Ctrl+Alt+W`); cold-starts only when no process is running.
- Dual-mode safe messaging pipeline:
  - Real desktop IM windows (`target_hwnd == 0`) or zero-UIA self-drawn windows: UIA-first search
    with `profile.search_hotkey` fallback (`Ctrl+F` / `Ctrl+K`), ListItem click or `Enter`,
    cross-role recipient verification with visual red-box fallback for self-drawn surfaces,
    and post-approval `verify_before_commit_async` + Send button click / `profile.send_hotkey` +
    receipt screenshot.
  - Explicit UIA targets (`target_hwnd != 0` with UIA controls): 100% preserved strict UIA flow.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import psutil

from deskpilot.adapters.app_launcher import AppCatalog
from deskpilot.core_bridge import DeskCore, UIASnapshot, UIElement, WindowEntry
from deskpilot.gateway_feishu import FeishuGateway
from deskpilot.guardrails import (
    RiskLevel,
    capture_red_box_preview,
    detect_human_handoff_gate,
    detect_transition_loading,
    evaluate_action,
    find_passwordless_entry_button,
    verify_before_commit_async,
)
from deskpilot.scheduler import ResourceLockScheduler

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IMAppProfile:
    canonical_name: str
    process_names: tuple[str, ...]
    title_keywords: tuple[str, ...]
    wake_hotkey: tuple[str, ...] = ()
    search_hotkey: tuple[str, ...] = ("ctrl", "f")
    send_hotkey: tuple[str, ...] = ("alt", "s")
    multi_instance_on_relaunch: bool = False


_WECHAT_PROFILE = IMAppProfile(
    canonical_name="微信",
    process_names=("weixin.exe", "wechat.exe"),
    title_keywords=("微信", "wechat", "weixin"),
    wake_hotkey=("ctrl", "alt", "w"),
    search_hotkey=("ctrl", "f"),
    send_hotkey=("alt", "s"),
    multi_instance_on_relaunch=True,
)

_QQ_PROFILE = IMAppProfile(
    canonical_name="QQ",
    process_names=("qq.exe",),
    title_keywords=("qq", "腾讯qq"),
    wake_hotkey=("ctrl", "alt", "z"),
    search_hotkey=("ctrl", "f"),
    send_hotkey=("alt", "s"),
    multi_instance_on_relaunch=False,
)

_FEISHU_PROFILE = IMAppProfile(
    canonical_name="飞书",
    process_names=("feishu.exe", "lark.exe"),
    title_keywords=("飞书", "lark", "feishu"),
    wake_hotkey=(),
    search_hotkey=("ctrl", "k"),
    send_hotkey=("enter",),
    multi_instance_on_relaunch=False,
)

IM_APP_PROFILES: dict[str, IMAppProfile] = {
    "微信": _WECHAT_PROFILE,
    "wechat": _WECHAT_PROFILE,
    "weixin": _WECHAT_PROFILE,
    "qq": _QQ_PROFILE,
    "腾讯qq": _QQ_PROFILE,
    "飞书": _FEISHU_PROFILE,
    "lark": _FEISHU_PROFILE,
    "feishu": _FEISHU_PROFILE,
}

IM_EXCLUDE_TITLE_SUBSTRS: tuple[str, ...] = (
    "edge",
    "chrome",
    "firefox",
    "antigravity",
    "cmd",
    "powershell",
    "notepad",
)

IM_LOGIN_TITLE_KEYWORDS: tuple[str, ...] = (
    "登录",
    "新账号",
    "切换账号",
)

SEND_BUTTON_KEYWORDS: tuple[str, ...] = ("发送", "发送(s)", "send", "发送草稿")


def resolve_im_profile(app_name: str) -> IMAppProfile:
    raw = (app_name or "").strip()
    low = raw.lower()
    if low in IM_APP_PROFILES:
        return IM_APP_PROFILES[low]
    for key, prof in IM_APP_PROFILES.items():
        if key in low:
            return prof
    return IMAppProfile(
        canonical_name=raw or "IM",
        process_names=(),
        title_keywords=((low,) if low else ()),
        wake_hotkey=(),
        search_hotkey=("ctrl", "f"),
        send_hotkey=("alt", "s"),
        multi_instance_on_relaunch=False,
    )


def _format_hotkey_label(keys: Sequence[str]) -> str:
    return "+".join(k.capitalize() for k in keys if k)


@dataclass(slots=True)
class IMSendResult:
    ok: bool
    status: str  # "sent" | "cancelled" | "aborted_misdelivery_guard" | "human_handoff" | "window_not_found" | "error"
    recipient: str
    app_name: str
    target_hwnd: int = 0
    window_title: str = ""
    reason: str = ""
    approval_msg_id: str = ""
    receipt_jpeg: bytes = b""


def _get_proc_name_lower(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return (psutil.Process(pid).name() or "").strip().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return ""


def _window_area(w: WindowEntry) -> int:
    x1, y1, x2, y2 = w.rect
    return max(0, x2 - x1) * max(0, y2 - y1)


def _pick_best_im_window(candidates: Sequence[WindowEntry]) -> WindowEntry | None:
    """Prefer logged-in main window (no login title keywords), then non-minimized, then larger area."""
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda w: (
            0 if any(k in w.title for k in IM_LOGIN_TITLE_KEYWORDS) else 1,
            0 if w.minimized else 1,
            _window_area(w),
        ),
    )


def _pick_chat_input_box(snap: UIASnapshot) -> UIElement | None:
    edits = [e for e in snap.elements if e.role in ("Edit", "Document") and e.enabled]
    if not edits:
        return None
    non_search = [e for e in edits if "搜索" not in e.name and "search" not in e.name.lower()]
    pool = non_search or edits
    pool.sort(key=lambda e: (e.rect[1], e.width), reverse=True)
    return pool[0]


def _pick_search_box(snap: UIASnapshot) -> UIElement | None:
    for el in snap.elements:
        if el.role in ("Edit", "Document") and el.enabled:
            if "搜索" in el.name or "search" in el.name.lower():
                return el
    return None


def _pick_send_button(snap: UIASnapshot) -> UIElement | None:
    for kw in SEND_BUTTON_KEYWORDS:
        for el in snap.elements:
            if el.role == "Button" and el.enabled and kw in el.name.lower():
                return el
    return None


def _has_uia_chat_controls(snap: UIASnapshot) -> bool:
    """Return True if the IM window exposes UIA input, send button, or non-empty Text controls."""
    if _pick_chat_input_box(snap) is not None:
        return True
    if _pick_send_button(snap) is not None:
        return True
    if any(el.role == "Text" and bool((el.name or el.value).strip()) for el in snap.elements):
        return True
    return False


def _compute_safe_input_xy(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    x1, y1, x2, y2 = rect
    w = max(1, x2 - x1)
    h = max(1, y2 - y1)
    return (x1 + int(0.68 * w), y2 - max(75, min(115, int(0.14 * h))))


def _build_virtual_send_box(rect: tuple[int, int, int, int], profile: IMAppProfile) -> UIElement:
    x1, y1, x2, y2 = rect
    w = max(1, x2 - x1)
    h = max(1, y2 - y1)
    hk_lbl = _format_hotkey_label(profile.send_hotkey) or "Alt+S"
    return UIElement(
        id=99,
        role="Button",
        name=f"发送({hk_lbl})",
        value="",
        rect=(
            x2 - max(110, int(0.16 * w)),
            y2 - max(52, int(0.09 * h)),
            x2 - 16,
            y2 - 12,
        ),
    )


def _default_launch_nonblocking(target: str) -> None:
    p = Path(target)
    if p.suffix.lower() == ".exe" and p.is_file():
        subprocess.Popen(
            [str(p)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        os.startfile(target)  # type: ignore[attr-defined]


class IMMessenger:
    """Declarative multi-IM draft-then-red-light sender with anti-multi-instance wake."""

    def __init__(
        self,
        core: DeskCore,
        scheduler: ResourceLockScheduler,
        gateway: FeishuGateway,
        *,
        catalog: AppCatalog | None = None,
        launch_fn: Callable[[str], None] | None = None,
        app_launcher: Any | None = None,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self.gateway = gateway
        self.catalog = catalog
        self._launch_fn = launch_fn or _default_launch_nonblocking
        self.app_launcher = app_launcher

    def _find_im_window(
        self,
        windows: Sequence[WindowEntry],
        app_name: str,
        *,
        require_non_minimized: bool = False,
    ) -> WindowEntry | None:
        profile = resolve_im_profile(app_name)

        # Priority 1: Exact process name match via psutil (immune to browser tabs mentioning IM names)
        if profile.process_names:
            proc_matches: list[WindowEntry] = []
            for w in windows:
                if require_non_minimized and w.minimized:
                    continue
                pname = _get_proc_name_lower(w.pid)
                if pname and pname in profile.process_names:
                    proc_matches.append(w)
            best = _pick_best_im_window(proc_matches)
            if best is not None:
                return best

        # Priority 2: Title keyword match excluding browsers, editors, and terminals
        title_matches: list[WindowEntry] = []
        for w in windows:
            if require_non_minimized and w.minimized:
                continue
            tlow = w.title.lower()
            if any(ex in tlow for ex in IM_EXCLUDE_TITLE_SUBSTRS):
                continue
            if any(k in tlow for k in profile.title_keywords):
                title_matches.append(w)
        return _pick_best_im_window(title_matches)

    def _discover_running_im_exe(self, app_name: str) -> str:
        """Return running exe path if found, or '<running>' sentinel if process exists without exe access."""
        profile = resolve_im_profile(app_name)
        if not profile.process_names:
            return ""
        found_without_exe = False
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                name = (proc.info.get("name") or "").strip().lower()
                if name in profile.process_names:
                    exe = (proc.info.get("exe") or "").strip()
                    if exe and Path(exe).is_file():
                        return exe
                    found_without_exe = True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue
        return "<running>" if found_without_exe else ""

    async def _send_keys(self, keys: Sequence[str]) -> None:
        norm = [k for k in keys if k]
        if not norm:
            return
        if len(norm) == 1:
            await asyncio.to_thread(self.core.key, norm[0])
        else:
            await asyncio.to_thread(self.core.hotkey, norm)

    async def _find_or_wake_im_window(
        self,
        task_id: str,
        app_name: str,
        *,
        tray_wake_timeout_s: float = 3.0,
        cold_start_timeout_s: float = 4.0,
    ) -> tuple[WindowEntry | None, str]:
        profile = resolve_im_profile(app_name)

        # Step 1: Match existing window INCLUDING minimized taskbar windows (restored via SW_RESTORE)
        windows = await asyncio.to_thread(self.core.list_windows)
        win = self._find_im_window(windows, app_name, require_non_minimized=False)
        if win is not None:
            return win, ""

        # Step 2: Tray-hidden or not running yet
        running_exe = await asyncio.to_thread(self._discover_running_im_exe, app_name)

        # IRON RULE: When process is already running AND profile forbids relaunching (multi-instance risk),
        # NEVER re-execute .exe — wake ONLY via profile.wake_hotkey!
        if running_exe and profile.multi_instance_on_relaunch:
            hk_label = _format_hotkey_label(profile.wake_hotkey)
            if profile.wake_hotkey:
                logger.info(
                    "[IMMessenger] %s already running in tray (multi_instance_on_relaunch=True); waking via %s.",
                    profile.canonical_name,
                    hk_label,
                )
                try:
                    async with self.scheduler.acquire_desktop_seat(task_id, expected_hwnd=0):
                        await self._send_keys(profile.wake_hotkey)
                except Exception as exc:
                    logger.warning("[IMMessenger] Tray wake hotkey %s failed: %s", hk_label, exc)

                t0 = time.monotonic()
                async with self.scheduler.acquire_bg_slot(task_id):
                    while (time.monotonic() - t0) < tray_wake_timeout_s:
                        await asyncio.sleep(0.20)
                        windows = await asyncio.to_thread(self.core.list_windows)
                        win = self._find_im_window(windows, app_name, require_non_minimized=False)
                        if win is not None:
                            return win, ""
            return (
                None,
                f"检测到{profile.canonical_name}在后台托盘隐藏且默认热键 {hk_label or '无'} 未唤醒，"
                f"请先点开{profile.canonical_name}窗口（可最小化在任务栏，勿关闭到托盘）后重试。",
            )

        # Single-instance tray wake or cold-start (process not running)
        launch_target = running_exe if (running_exe and running_exe != "<running>") else ""
        if not launch_target and not running_exe:
            catalog = self.catalog or AppCatalog()
            entry = await asyncio.to_thread(catalog.resolve, app_name)
            if entry is not None:
                launch_target = entry.target

        if launch_target:
            logger.info("[IMMessenger] Launching/waking %s via '%s'", profile.canonical_name, launch_target)
            try:
                await asyncio.to_thread(self._launch_fn, launch_target)
            except Exception as exc:
                logger.warning("[IMMessenger] Launch '%s' failed: %s", launch_target, exc)
        elif running_exe and profile.wake_hotkey:
            try:
                async with self.scheduler.acquire_desktop_seat(task_id, expected_hwnd=0):
                    await self._send_keys(profile.wake_hotkey)
            except Exception:
                pass
        elif (
            not running_exe
            and not launch_target
            and self.app_launcher is not None
            and getattr(self.app_launcher, "allow_start_menu_fallback", False)
        ):
            t3_win = await self.app_launcher._fallback_launch_via_start_menu(
                f"{task_id}-t3-im",
                profile.canonical_name or app_name,
                pre_hwnds={w.hwnd for w in windows},
            )
            if t3_win is not None:
                return t3_win, ""
            return None, f"未找到或未能唤醒「{profile.canonical_name}」主窗口，请确认客户端已安装并登录。"

        t0 = time.monotonic()
        async with self.scheduler.acquire_bg_slot(task_id):
            while (time.monotonic() - t0) < cold_start_timeout_s:
                await asyncio.sleep(0.20)
                windows = await asyncio.to_thread(self.core.list_windows)
                win = self._find_im_window(windows, app_name, require_non_minimized=False)
                if win is not None:
                    return win, ""
        return None, f"未找到或未能唤醒「{profile.canonical_name}」主窗口，请确认客户端已安装并登录。"

    async def _ensure_post_entry_window_ready(
        self,
        task_id: str,
        display_app: str,
        hwnd: int,
        was_minimized: bool,
        owner_id: str,
        *,
        recipient: str,
        max_wait_s: float = 12.0,
        poll_interval_s: float = 0.35,
    ) -> tuple[int, IMSendResult | None]:
        """Pre-Phase-A handoff: handle passwordless one-click entry & wait for splash->main HWND handoff.

        Never holds DesktopSeatLock during polling; never draws red boxes on transient loading splashes.
        """
        clicked_entry = False
        need_wait_transition = False
        old_hwnd = hwnd
        old_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        last_loading_kw = ""

        # (a) Short DesktopSeatLock slice: inspect handoff gate, passwordless entry, or loading state
        async with self.scheduler.acquire_desktop_seat(
            f"{task_id}-pre-entry",
            expected_hwnd=hwnd,
            wait_settled_ms=220 if was_minimized else 0,
        ) as seat:
            snap = seat.snapshot
            if snap is None:
                return hwnd, None

            old_rect = snap.rect
            handoff = detect_human_handoff_gate(
                window_title=snap.window_title, elements=snap.elements
            )
            if handoff is not None:
                cap = await asyncio.to_thread(self.core.capture_screen, hwnd, None, "jpeg", 80)
                if owner_id:
                    await self.gateway.send_text_async(owner_id, f"⏸️ {handoff.reason}")
                    await self.gateway.send_image_bytes_async(owner_id, cap.data)
                return hwnd, IMSendResult(
                    ok=False,
                    status="human_handoff",
                    recipient=recipient,
                    app_name=display_app,
                    target_hwnd=hwnd,
                    window_title=snap.window_title,
                    reason=handoff.reason,
                )

            entry_btn = find_passwordless_entry_button(
                snap.elements, window_title=snap.window_title
            )
            if entry_btn is not None:
                logger.info(
                    "[IMMessenger] Clicking passwordless entry button '%s' (old_hwnd=%s)",
                    entry_btn.name,
                    hwnd,
                )
                await asyncio.to_thread(self.core.click, *entry_btn.center)
                clicked_entry = True
            else:
                loading_kw = detect_transition_loading(
                    snap.elements, window_title=snap.window_title
                )
                if loading_kw:
                    need_wait_transition = True
                    last_loading_kw = loading_kw
        # <<< DesktopSeatLock RELEASED before any polling sleep! >>>

        if not clicked_entry and not need_wait_transition:
            return hwnd, None

        # (b) Non-blocking wait loop (max 12.0s, 0.35s interval) for splash -> main window handoff
        old_w = max(0, old_rect[2] - old_rect[0])
        old_h = max(0, old_rect[3] - old_rect[1])
        is_small_login_splash = old_w > 0 and old_h > 0 and (old_w < 520 or old_h < 420)
        cur_hwnd = old_hwnd
        last_cur_w = old_w
        last_cur_h = old_h
        last_has_edit = False
        t_start = time.monotonic()
        deadline = t_start + max(0.5, float(max_wait_s))

        while time.monotonic() <= deadline:
            await asyncio.sleep(poll_interval_s)
            try:
                wins = await asyncio.to_thread(self.core.list_windows)
            except Exception:
                wins = []

            old_visible = any(w.hwnd == old_hwnd and not w.minimized for w in wins)
            cand_win = self._find_im_window(wins, display_app, require_non_minimized=False)
            if cand_win is not None and cand_win.hwnd != old_hwnd:
                cw = max(0, cand_win.rect[2] - cand_win.rect[0])
                ch = max(0, cand_win.rect[3] - cand_win.rect[1])
                if (not old_visible) or (cw >= 520 and ch >= 380):
                    if cur_hwnd != cand_win.hwnd:
                        logger.info(
                            "[IMMessenger] Detected post-entry HWND handoff: %s -> %s (%dx%d)",
                            old_hwnd,
                            cand_win.hwnd,
                            cw,
                            ch,
                        )
                    cur_hwnd = cand_win.hwnd
            elif cur_hwnd == old_hwnd and not old_visible:
                # Old login window just closed; wait for the new main window to register
                continue

            try:
                snap_poll = await asyncio.to_thread(self.core.uia_snapshot, cur_hwnd, 80)
            except Exception as exc:
                logger.debug(
                    "[IMMessenger] Read-only UIA poll on hwnd=%s failed (likely closing): %s",
                    cur_hwnd,
                    exc,
                )
                continue

            handoff_poll = detect_human_handoff_gate(
                window_title=snap_poll.window_title, elements=snap_poll.elements
            )
            if handoff_poll is not None:
                cap = await asyncio.to_thread(self.core.capture_screen, cur_hwnd, None, "jpeg", 80)
                if owner_id:
                    await self.gateway.send_text_async(owner_id, f"⏸️ {handoff_poll.reason}")
                    await self.gateway.send_image_bytes_async(owner_id, cap.data)
                return cur_hwnd, IMSendResult(
                    ok=False,
                    status="human_handoff",
                    recipient=recipient,
                    app_name=display_app,
                    target_hwnd=cur_hwnd,
                    window_title=snap_poll.window_title,
                    reason=handoff_poll.reason,
                )

            loading_kw = detect_transition_loading(
                snap_poll.elements, window_title=snap_poll.window_title
            )
            entry_still = find_passwordless_entry_button(
                snap_poll.elements, window_title=snap_poll.window_title
            )
            last_loading_kw = loading_kw
            cur_w = max(0, snap_poll.rect[2] - snap_poll.rect[0])
            cur_h = max(0, snap_poll.rect[3] - snap_poll.rect[1])
            has_real_edit = _pick_chat_input_box(snap_poll) is not None
            last_cur_w, last_cur_h, last_has_edit = cur_w, cur_h, has_real_edit

            if not loading_kw and entry_still is None:
                if cur_hwnd != old_hwnd:
                    await asyncio.sleep(0.35)
                    return cur_hwnd, None
                expanded = (cur_w >= old_w + 150) or (cur_h >= old_h + 120)
                if expanded or has_real_edit or (
                    (not is_small_login_splash) and (time.monotonic() - t_start) >= 1.2
                ):
                    return cur_hwnd, None

        stuck_on_small_splash = (
            cur_hwnd == old_hwnd
            and is_small_login_splash
            and not (last_cur_w >= old_w + 150 or last_cur_h >= old_h + 120)
            and not last_has_edit
        )
        if last_loading_kw or stuck_on_small_splash:
            detail_kw = f"「{last_loading_kw}」过渡加载态" if last_loading_kw else "未展开的登录小窗状态"
            return cur_hwnd, IMSendResult(
                ok=False,
                status="loading_timeout",
                recipient=recipient,
                app_name=display_app,
                target_hwnd=cur_hwnd,
                reason=(
                    f"「{display_app}」在免密进入后持续处于{detail_kw}超过 "
                    f"{max_wait_s:.0f}s，主窗口尚未就绪，已安全中止（未在登录小窗上搜索或画红框）。"
                ),
            )
        return cur_hwnd, None

    async def send_message(
        self,
        task_id: str,
        *,
        app_name: str = "微信",
        recipient: str,
        text: str = "",
        image_bytes: bytes | None = None,
        file_paths: Sequence[str | Path] = (),
        target_hwnd: int = 0,
        approval_timeout_s: float = 300.0,
        receive_id: str | None = None,
        clear_existing_draft: bool = True,
    ) -> IMSendResult:
        profile = resolve_im_profile(app_name)
        display_app = app_name or profile.canonical_name
        norm_files = [Path(p) for p in file_paths if str(p).strip()]

        if not text and not image_bytes and not norm_files:
            return IMSendResult(
                ok=False,
                status="error",
                recipient=recipient,
                app_name=display_app,
                reason="发送内容为空（文字、图片与附件不能同时为空）。",
            )

        owner_id = receive_id or self.gateway.config.feishu.owner_open_id

        # Resolve (or restore/wake) IM window if HWND not explicitly passed
        hwnd = target_hwnd
        was_minimized = False
        if hwnd == 0:
            win, wake_err = await self._find_or_wake_im_window(task_id, display_app)
            if win is None:
                return IMSendResult(
                    ok=False,
                    status="window_not_found",
                    recipient=recipient,
                    app_name=display_app,
                    reason=wake_err or f"未找到或未能唤醒「{display_app}」主窗口，请确认客户端已安装并登录。",
                )
            hwnd = win.hwnd
            was_minimized = win.minimized

        # Pre-Phase-A: handle passwordless one-click entry & splash->main window HWND handoff
        hwnd, pre_err = await self._ensure_post_entry_window_ready(
            task_id,
            display_app,
            hwnd,
            was_minimized,
            owner_id,
            recipient=recipient,
        )
        if pre_err is not None:
            return pre_err

        # =====================================================================
        # Phase A (Short DesktopSeatLock slice): Inspect -> Draft -> Red-box preview -> RELEASE!
        # =====================================================================
        red_box_jpeg: bytes = b""
        original_title: str = ""
        send_btn_name: str = "发送"
        verdict_reason: str = ""
        use_hotkey_commit: bool = False
        visual_confirm_mode: bool = False

        async with self.scheduler.acquire_desktop_seat(
            task_id,
            expected_hwnd=hwnd,
            wait_settled_ms=0,
        ) as seat:
            snap = seat.snapshot
            if snap is None:
                return IMSendResult(
                    ok=False,
                    status="error",
                    recipient=recipient,
                    app_name=display_app,
                    target_hwnd=hwnd,
                    reason="无法抓取目标 IM 窗口 UIA 快照。",
                )

            # 1. Compliance / Login-expired / Credential-input / CAPTCHA gate check
            handoff = detect_human_handoff_gate(window_title=snap.window_title, elements=snap.elements)
            if handoff is not None:
                cap = await asyncio.to_thread(self.core.capture_screen, hwnd, None, "jpeg", 80)
                if owner_id:
                    await self.gateway.send_text_async(owner_id, f"⏸️ {handoff.reason}")
                    await self.gateway.send_image_bytes_async(owner_id, cap.data)
                return IMSendResult(
                    ok=False,
                    status="human_handoff",
                    recipient=recipient,
                    app_name=display_app,
                    target_hwnd=hwnd,
                    window_title=snap.window_title,
                    reason=handoff.reason,
                )

            # Real desktop IM windows (target_hwnd == 0) or self-drawn zero-UIA targets use
            # the universal UIA-first + profile hotkey/red-box fallback pipeline;
            # explicit UIA targets (target_hwnd != 0 with UIA controls) keep strict UIA mode 100% intact.
            use_hybrid_pipeline = (target_hwnd == 0) or (not _has_uia_chat_controls(snap))

            if use_hybrid_pipeline:
                # -------------------------------------------------------------
                # Universal UIA-First + Hotkey/Self-Drawn Fallback Pipeline
                # -------------------------------------------------------------
                search_box = _pick_search_box(snap)
                if search_box is not None:
                    sx, sy = search_box.center
                    await asyncio.to_thread(self.core.click, sx, sy)
                else:
                    await asyncio.to_thread(self.core.focus_window, hwnd, 120)
                    await self._send_keys(profile.search_hotkey)
                await asyncio.sleep(0.15)
                try:
                    await self._send_keys(["ctrl", "a"])
                    await asyncio.sleep(0.03)
                    await self._send_keys(["backspace"])
                    await asyncio.sleep(0.03)
                except Exception:
                    pass
                await asyncio.to_thread(self.core.paste_text_atomic, recipient, True)
                await asyncio.sleep(0.65)

                snap_search = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 80)
                match_item = snap_search.find_by_name(recipient, role="ListItem", exact=False)
                if match_item is not None:
                    mx, my = match_item.center
                    await asyncio.to_thread(self.core.click, mx, my)
                else:
                    await asyncio.to_thread(self.core.key, "enter")
                await asyncio.sleep(0.40)

                snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 80)
                handoff_post = detect_human_handoff_gate(
                    window_title=snap.window_title, elements=snap.elements
                )
                if handoff_post is not None:
                    cap = await asyncio.to_thread(self.core.capture_screen, hwnd, None, "jpeg", 80)
                    if owner_id:
                        await self.gateway.send_text_async(owner_id, f"⏸️ {handoff_post.reason}")
                        await self.gateway.send_image_bytes_async(owner_id, cap.data)
                    return IMSendResult(
                        ok=False,
                        status="human_handoff",
                        recipient=recipient,
                        app_name=display_app,
                        target_hwnd=hwnd,
                        window_title=snap.window_title,
                        reason=handoff_post.reason,
                    )

                # Pre-draft guard: if standalone chat title contains "-" and lacks recipient, block!
                if "-" in snap.window_title and recipient not in snap.window_title:
                    return IMSendResult(
                        ok=False,
                        status="aborted_misdelivery_guard",
                        recipient=recipient,
                        app_name=display_app,
                        target_hwnd=hwnd,
                        window_title=snap.window_title,
                        reason=(
                            f"草稿填前校验拦截：当前「{display_app}」窗口标题（{snap.window_title}）"
                            f"不含目标联系人「{recipient}」，已停止拟稿以防错发。"
                        ),
                    )

                # Scan all UIA roles for recipient; if self-drawn client hides header, enable visual confirm
                recipient_in_uia = (recipient in snap.window_title) or any(
                    (recipient in el.name or recipient in el.value) for el in snap.elements
                )
                if not recipient_in_uia:
                    visual_confirm_mode = True

                # Click compose box (UIA preferred, safe bottom-right fallback) & atomic draft paste
                input_box = _pick_chat_input_box(snap)
                if input_box is not None:
                    ix, iy = input_box.center
                else:
                    ix, iy = _compute_safe_input_xy(snap.rect)
                await asyncio.to_thread(self.core.click, ix, iy)
                await asyncio.sleep(0.10)
                if clear_existing_draft:
                    try:
                        for _ in range(2):
                            await self._send_keys(["ctrl", "a"])
                            await asyncio.sleep(0.05)
                            await self._send_keys(["backspace"])
                            await asyncio.sleep(0.05)
                    except Exception:
                        pass
                if text:
                    await asyncio.to_thread(self.core.paste_text_atomic, text, True)
                if image_bytes:
                    await asyncio.to_thread(self.core.paste_image_atomic, image_bytes, True)
                if norm_files:
                    await asyncio.to_thread(self.core.paste_files_atomic, norm_files, True)
                if image_bytes or norm_files:
                    await asyncio.sleep(0.25)

                snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 80)
                send_btn = _pick_send_button(snap)
                if send_btn is None or visual_confirm_mode:
                    use_hotkey_commit = True
                    preview_btn = _build_virtual_send_box(snap.rect, profile)
                    send_act = (
                        {"type": "key", "key": profile.send_hotkey[0], "target_name": preview_btn.name}
                        if len(profile.send_hotkey) == 1
                        else {"type": "hotkey", "keys": list(profile.send_hotkey), "target_name": preview_btn.name}
                    )
                    verdict = evaluate_action(
                        send_act,
                        target_element=preview_btn,
                        window_title=snap.window_title,
                        elements=snap.elements,
                        in_chat_or_form_input=True,
                        action_intent=f"在{display_app}给{recipient}发送消息",
                    )
                    assert verdict.level == RiskLevel.RED_LIGHT, "IM Send action MUST be classified RED_LIGHT!"
                    verdict_reason = verdict.reason
                    original_title = snap.window_title
                    send_btn_name = preview_btn.name
                    red_box_jpeg = await asyncio.to_thread(
                        capture_red_box_preview, self.core, hwnd, preview_btn
                    )
                else:
                    use_hotkey_commit = False
                    verdict = evaluate_action(
                        {"type": "click", "target_name": send_btn.name},
                        target_element=send_btn,
                        window_title=snap.window_title,
                        elements=snap.elements,
                        in_chat_or_form_input=True,
                        action_intent=f"在{display_app}给{recipient}发送消息",
                    )
                    assert verdict.level == RiskLevel.RED_LIGHT, "IM Send action MUST be classified RED_LIGHT!"
                    verdict_reason = verdict.reason
                    original_title = snap.window_title
                    send_btn_name = send_btn.name
                    red_box_jpeg = await asyncio.to_thread(
                        capture_red_box_preview, self.core, hwnd, send_btn
                    )
            else:
                # -------------------------------------------------------------
                # Mode 1: Strict UIA Mode (100% preserved for explicit UIA targets)
                # -------------------------------------------------------------
                recipient_visible = (
                    recipient in snap.window_title
                    or any(recipient in el.name for el in snap.elements if el.role in ("Text", "TitleBar"))
                )
                if not recipient_visible:
                    search_box = _pick_search_box(snap)
                    if search_box is not None:
                        sx, sy = search_box.center
                        await asyncio.to_thread(self.core.click, sx, sy)
                        await asyncio.to_thread(self.core.paste_text_atomic, recipient, True)
                        await asyncio.sleep(0.18)
                        snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 80)
                        match_item = snap.find_by_name(recipient, role="ListItem", exact=False)
                        if match_item is None:
                            match_item = snap.find_by_name(recipient, role="Button", exact=False)
                        if match_item is not None:
                            mx, my = match_item.center
                            await asyncio.to_thread(self.core.click, mx, my)
                            await asyncio.sleep(0.12)
                            snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 80)
                        else:
                            try:
                                await asyncio.to_thread(self.core.key, "enter")
                                await asyncio.sleep(0.15)
                                snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 80)
                            except Exception:
                                pass

                recipient_confirmed = (
                    recipient in snap.window_title
                    or any(
                        recipient in el.name
                        for el in snap.elements
                        if el.role in ("Text", "TitleBar", "Custom")
                    )
                )
                if not recipient_confirmed:
                    return IMSendResult(
                        ok=False,
                        status="aborted_misdelivery_guard",
                        recipient=recipient,
                        app_name=display_app,
                        target_hwnd=hwnd,
                        window_title=snap.window_title,
                        reason=(
                            f"草稿填前校验拦截：当前「{display_app}」窗口（{snap.window_title}）"
                            f"未匹配到目标联系人「{recipient}」，已停止拟稿以防错发。"
                        ),
                    )

                input_box = _pick_chat_input_box(snap)
                if input_box is None:
                    return IMSendResult(
                        ok=False,
                        status="error",
                        recipient=recipient,
                        app_name=display_app,
                        target_hwnd=hwnd,
                        window_title=snap.window_title,
                        reason="未定位到聊天输入框，无法粘贴草稿。",
                    )

                ix, iy = input_box.center
                await asyncio.to_thread(self.core.click, ix, iy)
                if clear_existing_draft:
                    try:
                        await self._send_keys(["ctrl", "a"])
                        await asyncio.sleep(0.02)
                        await self._send_keys(["backspace"])
                        await asyncio.sleep(0.02)
                    except Exception:
                        pass
                if text:
                    await asyncio.to_thread(self.core.paste_text_atomic, text, True)
                if image_bytes:
                    await asyncio.to_thread(self.core.paste_image_atomic, image_bytes, True)
                if norm_files:
                    await asyncio.to_thread(self.core.paste_files_atomic, norm_files, True)

                snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 80)
                send_btn = _pick_send_button(snap)
                if send_btn is None:
                    return IMSendResult(
                        ok=False,
                        status="error",
                        recipient=recipient,
                        app_name=display_app,
                        target_hwnd=hwnd,
                        window_title=snap.window_title,
                        reason="草稿已粘贴，但未在 UIA 快照中找到「发送」按钮。",
                    )

                verdict = evaluate_action(
                    {"type": "click", "target_name": send_btn.name},
                    target_element=send_btn,
                    window_title=snap.window_title,
                    elements=snap.elements,
                    in_chat_or_form_input=True,
                    action_intent=f"在{display_app}给{recipient}发送消息",
                )
                assert verdict.level == RiskLevel.RED_LIGHT, "IM Send action MUST be classified RED_LIGHT!"
                verdict_reason = verdict.reason
                original_title = snap.window_title
                send_btn_name = send_btn.name
                red_box_jpeg = await asyncio.to_thread(capture_red_box_preview, self.core, hwnd, send_btn)
        # <<< DesktopSeatLock RELEASED IMMEDIATELY HERE before sending Feishu card! >>>

        # =====================================================================
        # Phase B (ZERO lock held): Push Feishu red-box approval card & wait
        # =====================================================================
        files_label = (" [附件：" + "、".join(p.name for p in norm_files) + "]") if norm_files else ""
        preview_text = ((text[:80] + "…") if len(text) > 80 else (text or ("[图片草稿]" if image_bytes else "[文件草稿]"))) + files_label
        if use_hotkey_commit or visual_confirm_mode:
            action_summary = (
                f"⚠️ **自绘/快捷键确认模式（{display_app}）：请务必在下方截图中肉眼核对顶部聊天标题为『{recipient}』"
                f"且底部草稿无误后再点击批准！**\n"
                f"目标窗口：`{original_title}` | 发送动作：红框【{send_btn_name}】\n"
                f"草稿内容：{preview_text}\n"
                f"护栏判定：{verdict_reason}"
            )
        else:
            action_summary = (
                f"在 **{display_app}** 窗口（`{original_title}`）向「**{recipient}**」点击红框【{send_btn_name}】\n"
                f"草稿内容：{preview_text}\n"
                f"护栏判定：{verdict_reason}"
            )
        approval_id = f"im-send-{task_id}"
        msg_id, _ = await self.gateway.send_approval_card_async(
            task_id=approval_id,
            action_summary=action_summary,
            red_box_jpeg_bytes=red_box_jpeg,
            receive_id=owner_id,
        )

        try:
            decision = await self.gateway.wait_for_approval(approval_id, timeout_seconds=approval_timeout_s)
        except asyncio.TimeoutError:
            return IMSendResult(
                ok=False,
                status="cancelled",
                recipient=recipient,
                app_name=display_app,
                target_hwnd=hwnd,
                window_title=original_title,
                reason="红灯审批超时未确认，已保留草稿未发送。",
                approval_msg_id=msg_id,
            )

        if decision.action.lower() == "superseded":
            return IMSendResult(
                ok=False,
                status="superseded",
                recipient=recipient,
                app_name=display_app,
                target_hwnd=hwnd,
                window_title=original_title,
                reason="已被新指令替代，旧待确认任务已静默撤回。",
                approval_msg_id=msg_id,
            )

        if decision.action.lower() not in ("approve", "confirm", "send", "ok"):
            return IMSendResult(
                ok=False,
                status="cancelled",
                recipient=recipient,
                app_name=display_app,
                target_hwnd=hwnd,
                window_title=original_title,
                reason=f"主人已取消发送（choice={decision.action}），草稿保留未发。",
                approval_msg_id=msg_id,
            )

        # =====================================================================
        # Phase C (Re-acquire DesktopSeatLock + Mandatory Anti-Misdelivery Check)
        # =====================================================================
        receipt_jpeg = b""
        async with self.scheduler.acquire_desktop_seat(task_id, expected_hwnd=0) as _seat:
            if use_hotkey_commit:
                check = await verify_before_commit_async(
                    self.core,
                    hwnd,
                    expected_title_substr=original_title,
                    original_window_title=original_title,
                )
                if not check.ok:
                    if owner_id:
                        await self.gateway.send_text_async(owner_id, f"🚨 {check.reason}")
                    return IMSendResult(
                        ok=False,
                        status="aborted_misdelivery_guard",
                        recipient=recipient,
                        app_name=display_app,
                        target_hwnd=hwnd,
                        window_title=(
                            check.refreshed_snapshot.window_title if check.refreshed_snapshot else ""
                        ),
                        reason=check.reason,
                        approval_msg_id=msg_id,
                    )

                await asyncio.to_thread(self.core.focus_window, hwnd, 80)
                cur_rect = (
                    check.refreshed_snapshot.rect if check.refreshed_snapshot is not None else snap.rect
                )
                cx, cy = _compute_safe_input_xy(cur_rect)
                await asyncio.to_thread(self.core.click, cx, cy)
                await asyncio.sleep(0.08)
                await self._send_keys(profile.send_hotkey)
                await asyncio.sleep(0.30)
                try:
                    cap_receipt = await asyncio.to_thread(
                        self.core.capture_screen, hwnd, None, "jpeg", 80
                    )
                    receipt_jpeg = cap_receipt.data
                except Exception as exc:
                    logger.warning("[IMMessenger] Receipt capture failed: %s", exc)
            else:
                check = await verify_before_commit_async(
                    self.core,
                    hwnd,
                    expected_recipient=recipient,
                    original_window_title=original_title,
                    expected_button_name=send_btn_name,
                )
                if not check.ok or check.refreshed_button is None:
                    if owner_id:
                        await self.gateway.send_text_async(owner_id, f"🚨 {check.reason}")
                    return IMSendResult(
                        ok=False,
                        status="aborted_misdelivery_guard",
                        recipient=recipient,
                        app_name=display_app,
                        target_hwnd=hwnd,
                        window_title=(
                            check.refreshed_snapshot.window_title if check.refreshed_snapshot else ""
                        ),
                        reason=check.reason,
                        approval_msg_id=msg_id,
                    )

                bx, by = check.refreshed_button.center
                await asyncio.to_thread(self.core.click, bx, by)
                if use_hybrid_pipeline:
                    await asyncio.sleep(0.25)
                    try:
                        cap_receipt = await asyncio.to_thread(
                            self.core.capture_screen, hwnd, None, "jpeg", 80
                        )
                        receipt_jpeg = cap_receipt.data
                    except Exception:
                        pass

        hk_label = _format_hotkey_label(profile.send_hotkey) or "Alt+S"
        return IMSendResult(
            ok=True,
            status="sent",
            recipient=recipient,
            app_name=display_app,
            target_hwnd=hwnd,
            window_title=(check.refreshed_snapshot.window_title if check.refreshed_snapshot else original_title),
            reason=(
                f"{display_app}自绘/快捷键模式二次核验通过，已发送 {hk_label} 并抓取回执。"
                if use_hotkey_commit
                else "二次防串台核验通过，已成功点击发送。"
            ),
            approval_msg_id=msg_id,
            receipt_jpeg=receipt_jpeg,
        )
