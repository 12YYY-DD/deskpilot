"""WindowsDesktopDriver: 10 pure orthogonal atomic tools over deskcore.dll + AppCatalog + UTF-8 PowerShell.

Zero per-app state machines: exposes raw eyes, hands, shell, and app launch/focus to the VLM Harness.
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

import psutil
from PIL import Image

from deskpilot.core_bridge import DeskCore, UIElement, WindowEntry
from deskpilot.devices.app_catalog import AppCatalog, launch_target_nonblocking
from deskpilot.devices.base import (
    DeviceDriver,
    ObservationFrame,
    ToolExecResult,
    compute_frame_mad,
    compute_roi_mad,
    format_uia_brief as _format_uia_brief,
    norm_to_pixel,
)
from deskpilot.harness.seat_lock import DesktopSeatScheduler

logger = logging.getLogger(__name__)

_FORBIDDEN_START_KEYS: frozenset[str] = frozenset({"win", "lwin", "rwin", "meta", "super"})
_TAIL_PROTECTED_ROLES: frozenset[str] = frozenset({"Edit", "Document", "Button", "ComboBox"})
_CURSOR_NAV_KEYS: frozenset[str] = frozenset(
    {"end", "home", "up", "down", "left", "right", "tab", "pageup", "pagedown", "ctrl+end", "ctrl+home"}
)
_LOW_MAD_CURSOR_HINT = "（注：放光标或光标移动类操作全屏像素变化天然极小，若已定位请直接调用 keyboard_input 输入）"
_SENSITIVE_ENV_TOKENS: tuple[str, ...] = (
    "API_KEY",
    "APP_SECRET",
    "SECRET",
    "TOKEN",
    "DEEPSEEK",
    "OPENAI",
    "FEISHU",
    "LARK",
)
_SELF_CONTROL_CENTER_TITLE = "deskpilot 桌面控制中心"
_EXPLICIT_SELF_HINTS: frozenset[str] = frozenset(
    {"deskpilot", "控制中心", "deskpilot 桌面控制中心", "deskpilot控制中心"}
)


def build_sanitized_child_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of environment variables with all credential/secret keys stripped."""
    src = os.environ if base_env is None else base_env
    return {
        k: v
        for k, v in src.items()
        if not any(tok in k.upper() for tok in _SENSITIVE_ENV_TOKENS)
    }


DESKCORE_MAGIC_EXTRA_INFO = 0x41475901
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_EXTENDED_VKS: frozenset[int] = frozenset({0xA3, 0xA5, 0x5B, 0x5C})  # RCtrl, RAlt, LWin, RWin


def release_stuck_modifiers(*, user32: Any | None = None) -> int:
    """Release ONLY currently pressed modifier/mouse keys with DeskCore magic tag (0x41475901).

    Prevents self-triggering deskcore.dll's physical takeover_hook and emits zero events when clean.
    Returns the number of UP input events dispatched.
    """
    if user32 is None and sys.platform != "win32":
        return 0
    try:
        from ctypes import wintypes

        u32 = user32 if user32 is not None else ctypes.windll.user32
        INPUT_MOUSE = 0
        INPUT_KEYBOARD = 1
        MOUSEEVENTF_LEFTUP = 0x0004
        MOUSEEVENTF_RIGHTUP = 0x0010
        MOUSEEVENTF_MIDDLEUP = 0x0040

        ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR),
            ]

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR),
            ]

        class _HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", wintypes.DWORD),
                ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD),
            ]

        class _INPUTUNION(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

        mod_vks = (
            0x11, 0xA2, 0xA3,  # Ctrl / LCtrl / RCtrl
            0x12, 0xA4, 0xA5,  # Alt / LAlt / RAlt
            0x10, 0xA0, 0xA1,  # Shift / LShift / RShift
            0x5B, 0x5C,        # LWin / RWin
        )
        mouse_specs = (
            (0x01, MOUSEEVENTF_LEFTUP),    # VK_LBUTTON
            (0x02, MOUSEEVENTF_RIGHTUP),   # VK_RBUTTON
            (0x04, MOUSEEVENTF_MIDDLEUP),  # VK_MBUTTON
        )

        pressed_vks = [vk for vk in mod_vks if (int(u32.GetAsyncKeyState(vk)) & 0x8000) != 0]
        pressed_mouse = [mflag for mvk, mflag in mouse_specs if (int(u32.GetAsyncKeyState(mvk)) & 0x8000) != 0]

        total = len(pressed_vks) + len(pressed_mouse)
        if total == 0:
            return 0

        arr = (_INPUT * total)()
        idx = 0
        for vk in pressed_vks:
            arr[idx].type = INPUT_KEYBOARD
            arr[idx].u.ki.wVk = vk
            arr[idx].u.ki.dwFlags = (
                (_KEYEVENTF_KEYUP | _KEYEVENTF_EXTENDEDKEY) if vk in _EXTENDED_VKS else _KEYEVENTF_KEYUP
            )
            arr[idx].u.ki.dwExtraInfo = DESKCORE_MAGIC_EXTRA_INFO
            idx += 1
        for mflag in pressed_mouse:
            arr[idx].type = INPUT_MOUSE
            arr[idx].u.mi.dwFlags = mflag
            arr[idx].u.mi.dwExtraInfo = DESKCORE_MAGIC_EXTRA_INFO
            idx += 1

        u32.SendInput(total, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return total
    except Exception as exc:
        logger.debug("[WindowsDesktopDriver] release_stuck_modifiers ignored error: %s", exc)
        return 0


def run_powershell_utf8(command: str, timeout_s: float = 15.0) -> tuple[int, str, str]:
    """Run non-interactive PowerShell 5.1 command with forced UTF-8 encoding, CREATE_NO_WINDOW & sanitized env."""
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
        env=build_sanitized_child_env(),
    )
    return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _proc_name_lower(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return (psutil.Process(pid).name() or "").strip().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return ""


def _compact_uia_elements(elements: Sequence[UIElement], limit: int = 80) -> list[UIElement]:
    """Keep up to `limit` elements while protecting tail Edit/Document/Button/ComboBox controls."""
    all_els = list(elements)
    if len(all_els) <= limit:
        return all_els
    head_quota = max(10, int(limit * 0.65))
    head = all_els[:head_quota]
    head_ids = {id(e) for e in head}
    tail_important = [
        e for e in all_els[head_quota:] if e.role in _TAIL_PROTECTED_ROLES and id(e) not in head_ids
    ]
    tail_slots = limit - len(head)
    selected_tail = tail_important[-tail_slots:] if tail_slots > 0 else []
    return head + selected_tail


class WindowsDesktopDriver(DeviceDriver):
    """Windows desktop control object backed by 0-VRAM deskcore.dll + AppCatalog + UTF-8 PowerShell."""

    device_name = "windows_desktop"

    def __init__(
        self,
        core: DeskCore,
        scheduler: DesktopSeatScheduler,
        *,
        catalog: AppCatalog | None = None,
        launch_fn: Callable[[str], None] | None = None,
        ps_runner_fn: Callable[[str, float], tuple[int, str, str]] | None = None,
        settle_delay_s: float = 0.25,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self.catalog = catalog or AppCatalog()
        self._launch_fn = launch_fn or launch_target_nonblocking
        self._ps_runner_fn = ps_runner_fn or run_powershell_utf8
        self._settle_delay_s = max(0.0, float(settle_delay_s))
        self._last_observation: ObservationFrame | None = None

    @property
    def last_observation(self) -> ObservationFrame | None:
        return self._last_observation

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI-compatible function schemas for the 10 atomic desktop tools."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "observe_screen",
                    "description": (
                        "观察当前电脑画面与 UIA 控件摘要。scope='full' 截取全屏（推荐默认，绝不漏看新弹窗/系统托盘/多窗口）；"
                        "scope='window' 按 target_hint 精确置顶并截取单个窗口。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "scope": {"type": "string", "enum": ["full", "window"], "default": "full"},
                            "target_hint": {"type": "string", "description": "当 scope='window' 时的窗口标题或应用名关键词"},
                            "include_uia": {"type": "boolean", "default": True},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "mouse_click",
                    "description": "按当前观察画面的 0..1000 归一化坐标点击鼠标，自动返回点击后画面变化度 effect_mad。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "x": {"type": "number", "description": "0..1000 横向归一化坐标"},
                            "y": {"type": "number", "description": "0..1000 纵向归一化坐标"},
                            "button": {"type": "string", "enum": ["left", "right", "double"], "default": "left"},
                            "target_desc": {"type": "string", "description": "点击目标的简短中文说明（供安全护栏审计）"},
                        },
                        "required": ["x", "y"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "mouse_drag",
                    "description": "按 0..1000 归一化坐标从 (x1,y1) 拖拽至 (x2,y2)（适合滑块、框选、拖动窗口）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "x1": {"type": "number"},
                            "y1": {"type": "number"},
                            "x2": {"type": "number"},
                            "y2": {"type": "number"},
                        },
                        "required": ["x1", "y1", "x2", "y2"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "mouse_scroll",
                    "description": "在 (x,y) 处滚动鼠标滚轮，delta 正数向上滚、负数向下滚（如 -360 向下翻页）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "delta": {"type": "integer"},
                        },
                        "required": ["x", "y", "delta"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "keyboard_input",
                    "description": "输入文字（原子剪贴板粘贴，原生支持中文）。可选先点击 (x,y)、先幂等清空原草稿、以及输入后按 Enter。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "x": {"type": "number", "description": "可选，输入前先点击的 0..1000 X 坐标"},
                            "y": {"type": "number", "description": "可选，输入前先点击的 0..1000 Y 坐标"},
                            "clear_first": {"type": "boolean", "default": False},
                            "press_enter": {"type": "boolean", "default": False},
                        },
                        "required": ["text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "paste_files",
                    "description": "将本机一个或多个文件通过 Win32 CF_HDROP 原子粘贴至当前窗口（适合发图片、上传附件）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "paths": {"type": "array", "items": {"type": "string"}},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "clear_first": {"type": "boolean", "default": False},
                        },
                        "required": ["paths"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "keyboard_hotkey",
                    "description": "发送键盘组合键（如 ['ctrl','f']、['ctrl','s']、['alt','s']）。严禁发送 win 键。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "keys": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["keys"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "wait",
                    "description": "释放坐席锁并等待加载/动画（0.2~10.0 秒），等待结束后自动重新截屏返回最新画面与 effect_mad。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "seconds": {"type": "number", "minimum": 0.2, "maximum": 10.0},
                            "reason": {"type": "string"},
                        },
                        "required": ["seconds"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "launch_or_focus_app",
                    "description": "通过本地应用目录或现有窗口快速打开或聚焦目标软件（不自动做登录决策，拉起后请看图决定下一步）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "app_name": {"type": "string"},
                        },
                        "required": ["app_name"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_shell",
                    "description": "执行 UTF-8 PowerShell 5.1 命令（调音量、查文件、列目录、写文件等确定性操作，15s 超时；读长文本文件请改用 read_text_file）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["command"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_text_file",
                    "description": "纯 Python UTF-8 分页读取本地文本/Markdown/JSON/代码文件（支持 offset 与 max_chars=200~8000，返回 total_chars/next_offset/eof），避免用 PowerShell 截断循环。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "本地文件绝对路径"},
                            "offset": {"type": "integer", "default": 0, "description": "起始字符偏移量"},
                            "max_chars": {"type": "integer", "default": 3000, "description": "本次最多读取字符数（200~6000）"},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "save_screenshot",
                    "description": (
                        "使用 DPI 感知、0 MB 显存原生引擎截取完整无裁边的高清 PNG/JPEG 并保存至指定本地路径 path。"
                        "需要保存屏幕或指定窗口截图作为交付物时优先调用此工具，严禁自己写 PowerShell Graphics.CopyFromScreen。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "保存目标路径（如 E:\\deskpilot\\outputs\\deliverables\\...\\shot.png）"},
                            "scope": {"type": "string", "enum": ["full", "window"], "default": "full"},
                            "target_hint": {"type": "string", "description": "当 scope='window' 时的窗口名关键词"},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "crop_zoom",
                    "description": (
                        "局部无损放大镜：按 0..1000 归一化框选 (x1, y1, x2, y2) 从当前最新画面裁剪并高清放大，"
                        "用于看清极小文字、图标、按钮或 1 像素光标位置。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "x1": {"type": "number", "description": "左上角 X (0..1000)"},
                            "y1": {"type": "number", "description": "左上角 Y (0..1000)"},
                            "x2": {"type": "number", "description": "右下角 X (0..1000)"},
                            "y2": {"type": "number", "description": "右下角 Y (0..1000)"},
                        },
                        "required": ["x1", "y1", "x2", "y2"],
                    },
                },
            },
        ]

    def find_window_strict(self, windows: Sequence[WindowEntry], target_hint: str) -> WindowEntry | None:
        """Strictly match a visible/minimized window by process alias or title keyword.

        Automatically excludes DeskPilot's own control center window unless explicitly requested.
        """
        hint = (target_hint or "").strip()
        if not hint:
            return None
        hint_low = hint.lower()
        explicitly_self = hint_low in _EXPLICIT_SELF_HINTS

        pool = [
            w
            for w in windows
            if explicitly_self or (_SELF_CONTROL_CENTER_TITLE not in (w.title or "").lower())
        ]
        if not pool:
            return None

        keywords = self.catalog.resolve_keywords(hint)
        proc_names = self.catalog.resolve_process_names(hint)
        if not explicitly_self:
            proc_names = tuple(pn for pn in proc_names if pn != "deskpilot.exe")

        # Priority 1: Process name match
        if proc_names:
            proc_hits = [w for w in pool if _proc_name_lower(w.pid) in proc_names]
            if proc_hits:
                return max(
                    proc_hits,
                    key=lambda w: (
                        0 if w.minimized else 1,
                        max(0, w.rect[2] - w.rect[0]) * max(0, w.rect[3] - w.rect[1]),
                    ),
                )

        # Priority 2: Title keyword match
        title_hits = [w for w in pool if any(kw in (w.title or "").lower() for kw in keywords)]
        if title_hits:
            return max(
                title_hits,
                key=lambda w: (
                    1 if (explicitly_self and _SELF_CONTROL_CENTER_TITLE in (w.title or "").lower()) else 0,
                    0 if w.minimized else 1,
                    max(0, w.rect[2] - w.rect[0]) * max(0, w.rect[3] - w.rect[1]),
                ),
            )
        return None

    async def _query_foreground_window(self) -> tuple[int, str]:
        """Return (hwnd, title) of the current foreground window via core.list_windows(), or (0, '')."""
        try:
            wins = await asyncio.to_thread(self.core.list_windows)
        except Exception:
            return (0, "")
        for w in wins:
            if getattr(w, "foreground", False) and int(getattr(w, "hwnd", 0) or 0) != 0:
                return (int(w.hwnd), str(getattr(w, "title", "") or ""))
        return (0, "")

    async def _detect_foreground_drift(self, prev: ObservationFrame) -> tuple[int, str, str] | None:
        """Return (cur_hwnd, prev_title, cur_title) if foreground window drifted since `prev`, else None."""
        if prev.foreground_hwnd == 0:
            return None
        cur_hwnd, cur_title = await self._query_foreground_window()
        if cur_hwnd != 0 and cur_hwnd != prev.foreground_hwnd:
            prev_title = prev.foreground_title or prev.window_title or f"HWND={prev.foreground_hwnd}"
            cur_label = cur_title or f"HWND={cur_hwnd}"
            return (cur_hwnd, prev_title, cur_label)
        return None

    async def _build_drift_abort_result(
        self, prev: ObservationFrame, cur_hwnd: int, prev_title: str, cur_title: str
    ) -> ToolExecResult:
        fresh_frame = await self.observe_screen(scope="full", include_uia=True)
        return ToolExecResult(
            ok=False,
            summary=(
                f"窗口漂移拦截：点击前前台窗口已从「{prev_title}」切换为「{cur_title}」，"
                "已中止按旧坐标点击，请根据最新画面重新决策。"
            ),
            data={
                "drift_aborted": True,
                "prev_hwnd": prev.foreground_hwnd,
                "prev_title": prev_title,
                "cur_hwnd": cur_hwnd,
                "cur_title": cur_title,
            },
            observation=fresh_frame,
        )

    async def observe_screen(
        self,
        *,
        scope: str = "full",
        target_hint: str = "",
        include_uia: bool = True,
    ) -> ObservationFrame:
        norm_scope = "window" if str(scope).strip().lower() == "window" else "full"
        target_hwnd = 0
        window_title = "桌面全屏"

        if norm_scope == "window" and target_hint.strip():
            wins = await asyncio.to_thread(self.core.list_windows)
            matched = self.find_window_strict(wins, target_hint)
            if matched is not None and matched.hwnd != 0:
                target_hwnd = matched.hwnd
                window_title = matched.title
            else:
                norm_scope = "full"

        if target_hwnd != 0:
            async with self.scheduler.acquire_desktop_seat(
                "obs-window",
                expected_hwnd=target_hwnd,
                wait_settled_ms=220,
                take_snapshot=False,
            ):
                cap = await asyncio.to_thread(self.core.capture_screen, target_hwnd, None, "jpeg", 82)
        else:
            cap = await asyncio.to_thread(self.core.capture_screen, 0, None, "jpeg", 82)

        fg_hwnd, fg_title = await self._query_foreground_window()
        if fg_hwnd == 0 and target_hwnd != 0:
            fg_hwnd = target_hwnd
            fg_title = window_title

        uia_elements: list[UIElement] = []
        if include_uia:
            try:
                snap = await asyncio.to_thread(self.core.uia_snapshot, target_hwnd, 120)
                if snap is not None:
                    uia_elements = _compact_uia_elements(snap.elements, limit=80)
                    if snap.window_title:
                        window_title = snap.window_title
            except Exception as exc:
                logger.debug("[WindowsDesktopDriver] uia_snapshot degraded: %s", exc)

        frame = ObservationFrame(
            jpeg_bytes=cap.data,
            width=max(1, int(cap.width)),
            height=max(1, int(cap.height)),
            origin_x=int(cap.origin_x),
            origin_y=int(cap.origin_y),
            scope=norm_scope,
            hwnd=target_hwnd,
            window_title=window_title,
            foreground_hwnd=fg_hwnd,
            foreground_title=fg_title,
            uia_elements=uia_elements,
        )
        self._last_observation = frame
        return frame

    async def _ensure_frame(self) -> ObservationFrame:
        if self._last_observation is not None:
            return self._last_observation
        return await self.observe_screen(scope="full", include_uia=True)

    async def _observe_after_action(self, prev_frame: ObservationFrame) -> tuple[ObservationFrame, float]:
        if self._settle_delay_s > 0:
            await asyncio.sleep(self._settle_delay_s)
        new_frame = await self.observe_screen(
            scope=prev_frame.scope,
            target_hint=(prev_frame.window_title if prev_frame.scope == "window" else ""),
            include_uia=True,
        )
        mad = await asyncio.to_thread(compute_frame_mad, prev_frame.jpeg_bytes, new_frame.jpeg_bytes)
        return new_frame, round(mad, 2)

    async def execute_tool(self, tool_name: str, args: dict[str, Any]) -> ToolExecResult:
        name = (tool_name or "").strip()

        if name == "observe_screen":
            scope = str(args.get("scope") or "full")
            hint = str(args.get("target_hint") or "")
            inc_uia = bool(args.get("include_uia", True))
            frame = await self.observe_screen(scope=scope, target_hint=hint, include_uia=inc_uia)
            uia_brief = _format_uia_brief(frame.uia_elements, frame)
            return ToolExecResult(
                ok=True,
                summary=f"已观察画面（scope={frame.scope}, 窗口={frame.window_title}, {frame.width}x{frame.height}, UIA={len(frame.uia_elements)}项）\n{uia_brief}",
                data={"scope": frame.scope, "hwnd": frame.hwnd, "window_title": frame.window_title},
                observation=frame,
            )

        if name == "mouse_click":
            prev = await self._ensure_frame()
            px, py = norm_to_pixel(float(args["x"]), float(args["y"]), prev)
            btn = str(args.get("button") or "left").strip().lower()
            drift: tuple[int, str, str] | None = None
            async with self.scheduler.acquire_desktop_seat("act-click", expected_hwnd=0):
                drift = await self._detect_foreground_drift(prev)
                if drift is None:
                    if btn == "double":
                        await asyncio.to_thread(self.core.double_click, px, py)
                    else:
                        await asyncio.to_thread(self.core.click, px, py, "right" if btn == "right" else "left")
            if drift is not None:
                return await self._build_drift_abort_result(prev, *drift)
            new_frame, mad = await self._observe_after_action(prev)
            local_mad = round(
                await asyncio.to_thread(compute_roi_mad, prev.jpeg_bytes, new_frame.jpeg_bytes, px, py, prev),
                2,
            )
            low_note = _LOW_MAD_CURSOR_HINT if mad < 0.5 else ""
            return ToolExecResult(
                ok=True,
                summary=(
                    f"已{btn}点击归一化({args['x']},{args['y']})->像素({px},{py})，"
                    f"effect_mad={mad} (local_mad={local_mad}){low_note}。\n"
                    f"{_format_uia_brief(new_frame.uia_elements, new_frame, 30)}"
                ),
                data={"button": btn, "px": px, "py": py, "effect_mad": mad, "local_mad": local_mad},
                observation=new_frame,
                effect_mad=mad,
                local_mad=local_mad,
                mapped_px=(px, py),
            )

        if name == "mouse_drag":
            prev = await self._ensure_frame()
            x1, y1 = norm_to_pixel(float(args["x1"]), float(args["y1"]), prev)
            x2, y2 = norm_to_pixel(float(args["x2"]), float(args["y2"]), prev)
            drift = None
            async with self.scheduler.acquire_desktop_seat("act-drag", expected_hwnd=0):
                drift = await self._detect_foreground_drift(prev)
                if drift is None:
                    await asyncio.to_thread(self.core.drag, x1, y1, x2, y2)
            if drift is not None:
                return await self._build_drift_abort_result(prev, *drift)
            new_frame, mad = await self._observe_after_action(prev)
            local_mad = round(
                await asyncio.to_thread(compute_roi_mad, prev.jpeg_bytes, new_frame.jpeg_bytes, x2, y2, prev),
                2,
            )
            return ToolExecResult(
                ok=True,
                summary=f"已从像素({x1},{y1})拖拽至({x2},{y2})，effect_mad={mad} (local_mad={local_mad})。",
                data={"from": [x1, y1], "to": [x2, y2], "effect_mad": mad, "local_mad": local_mad},
                observation=new_frame,
                effect_mad=mad,
                local_mad=local_mad,
                mapped_px=(x2, y2),
            )

        if name == "mouse_scroll":
            prev = await self._ensure_frame()
            px, py = norm_to_pixel(float(args["x"]), float(args["y"]), prev)
            delta = int(args.get("delta", -360))
            async with self.scheduler.acquire_desktop_seat("act-scroll", expected_hwnd=0):
                await asyncio.to_thread(self.core.scroll, delta=delta, x=px, y=py)
            new_frame, mad = await self._observe_after_action(prev)
            return ToolExecResult(
                ok=True,
                summary=f"已在({px},{py})滚轮 delta={delta}，effect_mad={mad}。",
                data={"px": px, "py": py, "delta": delta, "effect_mad": mad},
                observation=new_frame,
                effect_mad=mad,
                mapped_px=(px, py),
            )

        if name == "keyboard_input":
            prev = await self._ensure_frame()
            text = str(args.get("text") or "")
            clear_first = bool(args.get("clear_first", False))
            press_enter = bool(args.get("press_enter", False))
            mapped_px: tuple[int, int] | None = None
            has_xy = args.get("x") is not None and args.get("y") is not None
            drift = None
            async with self.scheduler.acquire_desktop_seat("act-input", expected_hwnd=0):
                if has_xy:
                    drift = await self._detect_foreground_drift(prev)
                if drift is None:
                    if has_xy:
                        px, py = norm_to_pixel(float(args["x"]), float(args["y"]), prev)
                        mapped_px = (px, py)
                        await asyncio.to_thread(self.core.click, px, py, "left")
                        await asyncio.sleep(0.08)
                    if clear_first:
                        for _ in range(2):
                            await asyncio.to_thread(self.core.hotkey, ["ctrl", "a"])
                            await asyncio.sleep(0.04)
                            await asyncio.to_thread(self.core.key, "backspace")
                            await asyncio.sleep(0.04)
                    if text:
                        await asyncio.to_thread(self.core.paste_text_atomic, text, True)
                    if press_enter:
                        await asyncio.sleep(0.05)
                        await asyncio.to_thread(self.core.key, "enter")
            if drift is not None:
                return await self._build_drift_abort_result(prev, *drift)
            new_frame, mad = await self._observe_after_action(prev)
            local_mad: float | None = None
            if mapped_px is not None:
                local_mad = round(
                    await asyncio.to_thread(
                        compute_roi_mad, prev.jpeg_bytes, new_frame.jpeg_bytes, mapped_px[0], mapped_px[1], prev
                    ),
                    2,
                )
            mad_str = f"effect_mad={mad} (local_mad={local_mad})" if local_mad is not None else f"effect_mad={mad}"
            return ToolExecResult(
                ok=True,
                summary=f"已完成输入（len={len(text)}, clear_first={clear_first}, press_enter={press_enter}），{mad_str}。",
                data={
                    "len": len(text),
                    "clear_first": clear_first,
                    "press_enter": press_enter,
                    "effect_mad": mad,
                    "local_mad": local_mad,
                },
                observation=new_frame,
                effect_mad=mad,
                local_mad=local_mad,
                mapped_px=mapped_px,
            )

        if name == "paste_files":
            prev = await self._ensure_frame()
            raw_paths = args.get("paths") or []
            valid_paths = [Path(str(p)) for p in raw_paths if str(p).strip() and Path(str(p)).is_file()]
            if not valid_paths:
                return ToolExecResult(ok=False, summary=f"paste_files 失败：未找到有效本地文件 {raw_paths!r}。")
            clear_first = bool(args.get("clear_first", False))
            mapped_px = None
            async with self.scheduler.acquire_desktop_seat("act-paste-files", expected_hwnd=0):
                if args.get("x") is not None and args.get("y") is not None:
                    px, py = norm_to_pixel(float(args["x"]), float(args["y"]), prev)
                    mapped_px = (px, py)
                    await asyncio.to_thread(self.core.click, px, py, "left")
                    await asyncio.sleep(0.08)
                if clear_first:
                    for _ in range(2):
                        await asyncio.to_thread(self.core.hotkey, ["ctrl", "a"])
                        await asyncio.sleep(0.04)
                        await asyncio.to_thread(self.core.key, "backspace")
                        await asyncio.sleep(0.04)
                await asyncio.to_thread(self.core.paste_files_atomic, valid_paths, True)
            await asyncio.sleep(0.25)
            new_frame, mad = await self._observe_after_action(prev)
            return ToolExecResult(
                ok=True,
                summary=f"已原子粘贴 {len(valid_paths)} 个文件（{[p.name for p in valid_paths]}），effect_mad={mad}。",
                data={"files": [str(p) for p in valid_paths], "effect_mad": mad},
                observation=new_frame,
                effect_mad=mad,
                mapped_px=mapped_px,
            )

        if name == "keyboard_hotkey":
            raw_keys = [str(k).strip().lower() for k in (args.get("keys") or []) if str(k).strip()]
            if not raw_keys:
                return ToolExecResult(ok=False, summary="keyboard_hotkey 参数 keys 不能为空。")
            if any(k in _FORBIDDEN_START_KEYS for k in raw_keys):
                return ToolExecResult(ok=False, summary=f"安全拦截：禁止发送开始菜单按键 {raw_keys}。")
            prev = await self._ensure_frame()
            need_esc = any(k in ("esc", "escape") for k in raw_keys)
            async with self.scheduler.acquire_desktop_seat("act-hotkey", expected_hwnd=0):
                if len(raw_keys) == 1:
                    await asyncio.to_thread(self.core.key, raw_keys[0], allow_esc=need_esc)
                else:
                    await asyncio.to_thread(self.core.hotkey, raw_keys, allow_esc=need_esc)
            new_frame, mad = await self._observe_after_action(prev)
            combo = "+".join(raw_keys)
            low_note = _LOW_MAD_CURSOR_HINT if (mad < 0.5 and combo in _CURSOR_NAV_KEYS) else ""
            return ToolExecResult(
                ok=True,
                summary=f"已发送快捷键 {combo}，effect_mad={mad}{low_note}。",
                data={"keys": raw_keys, "effect_mad": mad},
                observation=new_frame,
                effect_mad=mad,
            )

        if name == "wait":
            secs = max(0.2, min(10.0, float(args.get("seconds", 1.0))))
            reason = str(args.get("reason") or "").strip()
            prev = await self._ensure_frame()
            # Never hold DesktopSeatLock while sleeping!
            await asyncio.sleep(secs)
            new_frame = await self.observe_screen(
                scope=prev.scope,
                target_hint=(prev.window_title if prev.scope == "window" else ""),
                include_uia=True,
            )
            mad = await asyncio.to_thread(compute_frame_mad, prev.jpeg_bytes, new_frame.jpeg_bytes)
            mad = round(mad, 2)
            return ToolExecResult(
                ok=True,
                summary=f"已等待 {secs:.1f}s（{reason or '界面稳定'}），effect_mad={mad}。\n{_format_uia_brief(new_frame.uia_elements, new_frame, 30)}",
                data={"seconds": secs, "effect_mad": mad},
                observation=new_frame,
                effect_mad=mad,
            )

        if name == "launch_or_focus_app":
            app_name = str(args.get("app_name") or "").strip()
            if not app_name:
                return ToolExecResult(ok=False, summary="app_name 不能为空。")
            wins = await asyncio.to_thread(self.core.list_windows)
            existing = self.find_window_strict(wins, app_name)
            if existing is not None and existing.hwnd != 0:
                async with self.scheduler.acquire_desktop_seat(
                    "act-focus-app", expected_hwnd=existing.hwnd, wait_settled_ms=220
                ):
                    pass
                frame = await self.observe_screen(scope="full", include_uia=True)
                return ToolExecResult(
                    ok=True,
                    summary=f"已找到并聚焦现有窗口「{existing.title}」(hwnd={existing.hwnd})，请观察全屏画面决定下一步。",
                    data={"mode": "focused", "hwnd": existing.hwnd, "title": existing.title},
                    observation=frame,
                )

            entry = await asyncio.to_thread(self.catalog.resolve, app_name)
            if entry is None:
                return ToolExecResult(
                    ok=False,
                    summary=f"未在快捷方式/Steam/系统应用中找到「{app_name}」，可改用 run_shell 查找可执行路径。",
                )
            await asyncio.to_thread(self._launch_fn, entry.target)
            await asyncio.sleep(0.8)
            frame = await self.observe_screen(scope="full", include_uia=True)
            return ToolExecResult(
                ok=True,
                summary=f"已拉起「{entry.name}」({entry.target})，请观察全屏画面判断窗口是否就绪。",
                data={"mode": "launched", "name": entry.name, "target": entry.target},
                observation=frame,
            )

        if name == "run_shell":
            cmd = str(args.get("command") or "").strip()
            if not cmd:
                return ToolExecResult(ok=False, summary="command 不能为空。")
            t0 = time.perf_counter()
            try:
                rc, stdout, stderr = await asyncio.to_thread(self._ps_runner_fn, cmd, 15.0)
            except subprocess.TimeoutExpired:
                return ToolExecResult(ok=False, summary="PowerShell 命令执行超时（>15s）。")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            total_out = len(stdout)
            if total_out > 3000:
                out_clip = (
                    stdout[:3000]
                    + f"\n...[输出已截断：共 {total_out} 字符，仅展示前 3000 字符；读长文件请改用 read_text_file(path, offset=...)]"
                )
            else:
                out_clip = stdout
            err_clip = stderr[:800]
            ok = rc == 0
            detail = f"rc={rc} ({elapsed_ms:.0f}ms)"
            if out_clip:
                detail += f"\nstdout:\n{out_clip}"
            if err_clip:
                detail += f"\nstderr:\n{err_clip}"
            return ToolExecResult(
                ok=ok,
                summary=detail,
                data={"rc": rc, "stdout": out_clip, "stderr": err_clip, "total_stdout_chars": total_out},
            )

        if name == "read_text_file":
            raw_path = str(args.get("path") or "").strip()
            if not raw_path:
                return ToolExecResult(ok=False, summary="read_text_file 失败：path 不能为空。")
            p = Path(raw_path)
            if not p.is_file():
                return ToolExecResult(ok=False, summary=f"read_text_file 失败：文件不存在 ({raw_path})。")
            offset = max(0, int(args.get("offset", 0) or 0))
            max_chars = max(200, min(6000, int(args.get("max_chars", 3000) or 3000)))
            try:
                full_text = await asyncio.to_thread(p.read_text, "utf-8", "replace")
            except OSError as exc:
                return ToolExecResult(ok=False, summary=f"read_text_file 读取异常：{exc}")
            total_chars = len(full_text)
            chunk = full_text[offset : offset + max_chars]
            returned_chars = len(chunk)
            next_offset = offset + returned_chars
            eof = next_offset >= total_chars
            header = (
                f"文件：{p} | total_chars={total_chars}, offset={offset}, "
                f"returned={returned_chars}, next_offset={next_offset}, eof={eof}"
            )
            return ToolExecResult(
                ok=True,
                summary=f"{header}\n---\n{chunk}",
                data={
                    "path": str(p),
                    "total_chars": total_chars,
                    "offset": offset,
                    "returned_chars": returned_chars,
                    "next_offset": next_offset,
                    "eof": eof,
                    "content": chunk,
                },
            )

        if name == "save_screenshot":
            raw_path = str(args.get("path") or "").strip()
            if not raw_path:
                return ToolExecResult(ok=False, summary="save_screenshot 失败：path 不能为空。")
            scope = str(args.get("scope") or "full")
            hint = str(args.get("target_hint") or "")
            frame = await self.observe_screen(scope=scope, target_hint=hint, include_uia=False)
            out_path = Path(raw_path)
            try:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                if out_path.suffix.lower() == ".png":
                    import io as _io
                    from PIL import Image as _Image

                    def _save_png(raw_bytes: bytes, dest: Path) -> None:
                        with _Image.open(_io.BytesIO(raw_bytes)) as im:
                            im.convert("RGB").save(dest, format="PNG")

                    await asyncio.to_thread(_save_png, frame.jpeg_bytes, out_path)
                else:
                    await asyncio.to_thread(out_path.write_bytes, frame.jpeg_bytes)
                size_bytes = out_path.stat().st_size
            except Exception as exc:
                return ToolExecResult(ok=False, summary=f"save_screenshot 写盘失败：{exc}")

            return ToolExecResult(
                ok=True,
                summary=(
                    f"已保存完整无裁边高清截图至 {out_path}（{frame.width}x{frame.height}, "
                    f"scope={frame.scope}, {size_bytes / 1024:.1f} KB）。"
                ),
                data={
                    "path": str(out_path),
                    "width": frame.width,
                    "height": frame.height,
                    "scope": frame.scope,
                    "window_title": frame.window_title,
                    "size_bytes": size_bytes,
                },
                observation=frame,
                deliverables=[str(out_path)],
            )

        if name == "crop_zoom":
            prev = await self._ensure_frame()
            if not prev.jpeg_bytes:
                return ToolExecResult(ok=False, summary="crop_zoom 失败：当前无可用画面。")
            try:
                nx1 = max(0.0, min(1000.0, float(args["x1"])))
                ny1 = max(0.0, min(1000.0, float(args["y1"])))
                nx2 = max(0.0, min(1000.0, float(args["x2"])))
                ny2 = max(0.0, min(1000.0, float(args["y2"])))
                if nx2 < nx1:
                    nx1, nx2 = nx2, nx1
                if ny2 < ny1:
                    ny1, ny2 = ny2, ny1
                if (nx2 - nx1) < 5 or (ny2 - ny1) < 5:
                    return ToolExecResult(ok=False, summary="crop_zoom 失败：框选区域过小（宽高至少需 >= 5）。")

                def _do_crop(raw_jpg: bytes) -> tuple[bytes, int, int]:
                    with Image.open(io.BytesIO(raw_jpg)) as im:
                        rgb = im.convert("RGB")
                        iw, ih = rgb.size
                        cx1 = max(0, min(iw - 1, int(round((nx1 / 1000.0) * iw))))
                        cy1 = max(0, min(ih - 1, int(round((ny1 / 1000.0) * ih))))
                        cx2 = max(cx1 + 1, min(iw, int(round((nx2 / 1000.0) * iw))))
                        cy2 = max(cy1 + 1, min(ih, int(round((ny2 / 1000.0) * ih))))
                        cropped = rgb.crop((cx1, cy1, cx2, cy2))
                        cw, ch = cropped.size
                        longest = max(cw, ch)
                        if longest < 960:
                            scale = min(2.0, 1280.0 / float(max(1, longest)))
                            cropped = cropped.resize(
                                (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                                Image.Resampling.LANCZOS,
                            )
                        buf = io.BytesIO()
                        cropped.save(buf, format="JPEG", quality=90, optimize=True)
                        return buf.getvalue(), cropped.size[0], cropped.size[1]

                crop_bytes, out_w, out_h = await asyncio.to_thread(_do_crop, prev.jpeg_bytes)
            except Exception as exc:
                return ToolExecResult(ok=False, summary=f"crop_zoom 裁剪异常：{exc}")

            return ToolExecResult(
                ok=True,
                summary=(
                    f"已高清裁剪放大区域 ({nx1:.0f},{ny1:.0f})->({nx2:.0f},{ny2:.0f}) "
                    f"输出 {out_w}x{out_h} 局部放大图，请结合放大图精确决策。"
                ),
                data={
                    "crop_jpeg_bytes": crop_bytes,
                    "box_norm": [nx1, ny1, nx2, ny2],
                    "crop_size": [out_w, out_h],
                },
            )

        return ToolExecResult(ok=False, summary=f"未知设备工具：{name}")
