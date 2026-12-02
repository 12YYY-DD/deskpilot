"""Phase 6 Zero-VRAM Desktop Control Center (`tkinter` / `ttk`, pure CPU GDI).

Invariants:
- 0 MB GPU VRAM (pure CPU GDI rendering; zero PyTorch/CUDA/WebEngine).
- Per-Monitor DPI v2 aware + Win32 single-instance mutex (`CreateMutexW`).
- Background asyncio daemon thread manages `DeskPilotApp` lifecycle cleanly.
- Window `X` minimizes to Win32 system tray; tray menu supports full graceful exit.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import logging
import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from pathlib import Path
from typing import Any

from deskpilot.config import (
    DEFAULT_CONFIG_PATH,
    ConfigLoadError,
    DeskPilotConfig,
    load_config,
    update_deepseek_models,
    update_default_agent,
)
from deskpilot.main import DeskPilotApp, _query_process_vram_mb
from deskpilot.telemetry import EventBusLogHandler, RuntimeEvent, RuntimeEventBus
from deskpilot.ui.balance import BalanceSnapshot, fetch_deepseek_balance
from deskpilot.ui.icon import ensure_app_icon
from deskpilot.ui.tray import Win32TrayIcon

logger = logging.getLogger("deskpilot.ui")

APP_WINDOW_TITLE = "DeskPilot 桌面控制中心 (0 MB VRAM)"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\DeskPilotDesktopControlCenterMutex"
ERROR_ALREADY_EXISTS = 183

MODEL_PRESETS = (
    "deepseek-v4-pro",
    "deepseek-flash",
    "deepseek-reasoner",
    "deepseek-chat",
)

# Dark high-contrast palette
BG_MAIN = "#0F172A"
BG_PANEL = "#1E293B"
BG_INPUT = "#0B1220"
FG_TEXT = "#F1F5F9"
FG_MUTED = "#94A3B8"
ACCENT_BLUE = "#38BDF8"
ACCENT_GREEN = "#22C55E"
ACCENT_AMBER = "#F59E0B"
ACCENT_RED = "#EF4444"
BORDER_COLOR = "#334155"


def enable_per_monitor_dpi_v2() -> None:
    try:
        u32 = ctypes.WinDLL("user32")
        u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def acquire_single_instance_mutex(name: str = SINGLE_INSTANCE_MUTEX_NAME) -> tuple[int, bool]:
    """Acquire Win32 single-instance mutex. Returns (handle, is_first_instance)."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    handle = int(k32.CreateMutexW(None, False, name) or 0)
    err = ctypes.get_last_error()
    if handle and err == ERROR_ALREADY_EXISTS:
        return (handle, False)
    return (handle, True)


def release_single_instance_mutex(handle: int) -> None:
    if handle:
        try:
            k32 = ctypes.WinDLL("kernel32")
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.CloseHandle(wintypes.HANDLE(handle))
        except Exception:
            pass


def bring_existing_window_to_front(title: str = APP_WINDOW_TITLE) -> bool:
    try:
        u32 = ctypes.WinDLL("user32")
        u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u32.FindWindowW.restype = wintypes.HWND
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL
        hwnd = int(u32.FindWindowW(None, title) or 0)
        if hwnd:
            u32.ShowWindow(wintypes.HWND(hwnd), 9)  # SW_RESTORE
            u32.SetForegroundWindow(wintypes.HWND(hwnd))
            return True
    except Exception:
        pass
    return False


class DeskPilotDesktopUI:
    """Zero-VRAM Tkinter/ttk control center wrapping DeskPilotApp in a background asyncio loop."""

    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        auto_start_service: bool = True,
        enable_tray: bool = True,
        event_bus: RuntimeEventBus | None = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path else Path(
            os.environ.get("DESKPILOT_CONFIG", DEFAULT_CONFIG_PATH)
        )
        self.auto_start_service = auto_start_service
        self.enable_tray = enable_tray
        self.event_bus = event_bus or RuntimeEventBus(max_events=500)
        self._event_queue: queue.Queue[RuntimeEvent] = queue.Queue()
        self._unsub = self.event_bus.subscribe(self._on_bus_event)

        self._log_handler = EventBusLogHandler(self.event_bus, level=logging.INFO)
        self._log_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S"))
        logging.getLogger("deskpilot").addHandler(self._log_handler)

        self.config: DeskPilotConfig | None = None
        self.config_error: str = ""
        self._reload_config()

        # Background asyncio thread & DeskPilotApp lifecycle
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._async_thread: threading.Thread | None = None
        self._service_stop_event: asyncio.Event | None = None
        self._service_task: asyncio.Future[Any] | None = None
        self._app: DeskPilotApp | None = None
        self._service_state: str = "stopped"
        self._feishu_state: str = "stopped"
        self._vram_text: str = "0 MB"
        self._vram_checking: bool = False
        self._closing: bool = False
        self._tray_hint_shown: bool = False

        self._pending_approval: dict[str, Any] | None = None
        self._log_records: list[tuple[str, str, str]] = []  # (time_str, level, msg)
        self._recent_artifact_paths: list[Path] = []
        self._tray: Win32TrayIcon | None = None

        # Create root Tk window
        self.root = tk.Tk()
        self.root.title(APP_WINDOW_TITLE)
        self.root.geometry("1240x780")
        self.root.minsize(980, 640)
        self.root.configure(bg=BG_MAIN)

        try:
            self._icon_path = ensure_app_icon()
            self.root.iconbitmap(default=str(self._icon_path))
        except Exception as exc:
            self._icon_path = None
            logger.debug("[UI] iconbitmap skipped: %s", exc)

        self._configure_styles()
        self._build_layout()
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close_requested)

        self._start_async_loop_thread()
        if self.enable_tray:
            self._tray = Win32TrayIcon(
                icon_path=self._icon_path,
                tooltip="DeskPilot 桌面控制中心",
                on_open=lambda: self.root.after(0, self.show_window),
                on_reset_takeover=lambda: self.root.after(0, self.action_reset_takeover),
                on_exit=lambda: self.root.after(0, self.shutdown_and_exit),
            )
            self._tray.start()

        self._refresh_model_combos_from_config()
        self._refresh_artifacts_list()
        self.root.after(120, self._poll_events)
        self.root.after(1200, self._periodic_telemetry_tick)
        self.root.after(500, self._trigger_vram_probe)

        if self.auto_start_service:
            self.root.after(250, self.action_start_service)
            self.root.after(800, self.action_refresh_balance)

    # -------------------------------------------------------------------------
    # Configuration & Event Bus
    # -------------------------------------------------------------------------

    def _reload_config(self) -> None:
        try:
            self.config = load_config(self.config_path)
            self.config_error = ""
        except ConfigLoadError as exc:
            self.config = load_config(self.config_path, allow_missing_defaults=True)
            self.config_error = str(exc)

    def _on_bus_event(self, ev: RuntimeEvent) -> None:
        try:
            self._event_queue.put_nowait(ev)
        except Exception:
            pass

    def _start_async_loop_thread(self) -> None:
        ready = threading.Event()

        def _worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._async_loop = loop
            ready.set()
            loop.run_forever()
            try:
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()

        self._async_thread = threading.Thread(target=_worker, name="deskpilot-ui-async", daemon=True)
        self._async_thread.start()
        ready.wait(timeout=3.0)

    def _submit_coro(self, coro: Any) -> Any:
        if self._async_loop is None or self._async_loop.is_closed():
            return None
        return asyncio.run_coroutine_threadsafe(coro, self._async_loop)

    # -------------------------------------------------------------------------
    # Styling & UI Construction
    # -------------------------------------------------------------------------

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background=BG_MAIN)
        style.configure("Panel.TFrame", background=BG_PANEL)
        style.configure("TLabel", background=BG_PANEL, foreground=FG_TEXT, font=("Microsoft YaHei UI", 9))
        style.configure("Header.TLabel", background=BG_MAIN, foreground=FG_TEXT, font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Section.TLabel", background=BG_PANEL, foreground=ACCENT_BLUE, font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Muted.TLabel", background=BG_PANEL, foreground=FG_MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("TButton", background="#2563EB", foreground=FG_TEXT, borderwidth=0, padding=(8, 4), font=("Microsoft YaHei UI", 9))
        style.map("TButton", background=[("active", "#1D4ED8"), ("disabled", "#334155")])
        style.configure("Secondary.TButton", background="#334155", foreground=FG_TEXT, borderwidth=0, padding=(8, 4))
        style.map("Secondary.TButton", background=[("active", "#475569")])
        style.configure("Danger.TButton", background="#B91C1C", foreground=FG_TEXT, borderwidth=0, padding=(8, 4))
        style.map("Danger.TButton", background=[("active", "#991B1B")])
        style.configure("TNotebook", background=BG_PANEL, borderwidth=0)
        style.configure("TNotebook.Tab", background="#0F172A", foreground=FG_MUTED, padding=(10, 4))
        style.map("TNotebook.Tab", background=[("selected", "#1E293B")], foreground=[("selected", ACCENT_BLUE)])
        style.configure("TCombobox", fieldbackground=BG_INPUT, background=BG_PANEL, foreground=FG_TEXT)

    def _build_layout(self) -> None:
        # 1. Top Control Bar
        top = tk.Frame(self.root, bg="#0B1220", height=54, padx=12, pady=8)
        top.pack(fill=tk.X, side=tk.TOP)

        tk.Label(top, text="DeskPilot", bg="#0B1220", fg=ACCENT_BLUE, font=("Microsoft YaHei UI", 13, "bold")).pack(side=tk.LEFT, padx=(0, 12))

        self.lbl_service_led = tk.Label(
            top, text="● 已停止", bg="#1E293B", fg=ACCENT_AMBER, padx=10, pady=3, font=("Microsoft YaHei UI", 9, "bold")
        )
        self.lbl_service_led.pack(side=tk.LEFT, padx=4)

        self.lbl_feishu_led = tk.Label(
            top, text="飞书: 离线", bg="#1E293B", fg=FG_MUTED, padx=10, pady=3, font=("Microsoft YaHei UI", 9)
        )
        self.lbl_feishu_led.pack(side=tk.LEFT, padx=4)

        self.lbl_vram_badge = tk.Label(
            top, text="GPU 显存: 0 MB", bg="#14532D", fg="#86EFAC", padx=10, pady=3, font=("Microsoft YaHei UI", 9, "bold")
        )
        self.lbl_vram_badge.pack(side=tk.LEFT, padx=4)

        btn_box = tk.Frame(top, bg="#0B1220")
        btn_box.pack(side=tk.RIGHT)

        ttk.Button(btn_box, text="启动", command=self.action_start_service).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_box, text="停止", style="Danger.TButton", command=self.action_stop_service).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_box, text="重启", style="Secondary.TButton", command=self.action_restart_service).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_box, text="复位接管", style="Secondary.TButton", command=self.action_reset_takeover).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_box, text="立即截屏", style="Secondary.TButton", command=self.action_screenshot).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_box, text="打开 outputs", style="Secondary.TButton", command=self.action_open_outputs).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_box, text="清空记忆", style="Secondary.TButton", command=self.action_clear_history).pack(side=tk.LEFT, padx=3)

        # Main Split Area
        body = tk.PanedWindow(self.root, orient=tk.HORIZONTAL, bg=BG_MAIN, sashwidth=6, bd=0)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=(8, 4))

        # 2. Left Main Pane: Feishu Bidirectional Sync Feed + Inline Approval + Local Input
        left = tk.Frame(body, bg=BG_PANEL, highlightbackground=BORDER_COLOR, highlightthickness=1)
        body.add(left, minsize=520, width=720)

        left_hdr = tk.Frame(left, bg=BG_PANEL, padx=10, pady=6)
        left_hdr.pack(fill=tk.X)
        ttk.Label(left_hdr, text="飞书双向同步消息流（手机指令 / 语音转写 / 回执 / 本地直发）", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Button(left_hdr, text="清屏", style="Secondary.TButton", command=self._clear_feed).pack(side=tk.RIGHT)

        # Inline Pending Approval Banner (hidden until an approval card arrives)
        self.approval_frame = tk.Frame(left, bg="#3B1D1D", padx=10, pady=8, highlightbackground=ACCENT_RED, highlightthickness=1)
        self.lbl_approval_title = tk.Label(self.approval_frame, text="", bg="#3B1D1D", fg="#FCA5A5", font=("Microsoft YaHei UI", 9, "bold"), anchor="w")
        self.lbl_approval_title.pack(fill=tk.X)
        self.lbl_approval_summary = tk.Label(self.approval_frame, text="", bg="#3B1D1D", fg=FG_TEXT, font=("Microsoft YaHei UI", 9), anchor="w", justify=tk.LEFT, wraplength=660)
        self.lbl_approval_summary.pack(fill=tk.X, pady=(2, 6))
        self.approval_btns_frame = tk.Frame(self.approval_frame, bg="#3B1D1D")
        self.approval_btns_frame.pack(fill=tk.X)

        feed_wrap = tk.Frame(left, bg=BG_INPUT)
        feed_wrap.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 8))

        self.txt_feed = tk.Text(
            feed_wrap,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            font=("Microsoft YaHei UI", 10),
            wrap=tk.WORD,
            relief=tk.FLAT,
            state=tk.DISABLED,
            padx=8,
            pady=8,
        )
        feed_scroll = ttk.Scrollbar(feed_wrap, orient=tk.VERTICAL, command=self.txt_feed.yview)
        self.txt_feed.configure(yscrollcommand=feed_scroll.set)
        feed_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.txt_feed.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.txt_feed.tag_configure("ts", foreground=FG_MUTED)
        self.txt_feed.tag_configure("feishu_in", foreground="#38BDF8", font=("Microsoft YaHei UI", 10, "bold"))
        self.txt_feed.tag_configure("desktop_in", foreground="#A78BFA", font=("Microsoft YaHei UI", 10, "bold"))
        self.txt_feed.tag_configure("feishu_out", foreground="#4ADE80", font=("Microsoft YaHei UI", 10, "bold"))
        self.txt_feed.tag_configure("card", foreground="#FBBF24", font=("Microsoft YaHei UI", 10, "bold"))
        self.txt_feed.tag_configure("sys", foreground="#94A3B8")

        # Local direct command input bar
        input_bar = tk.Frame(left, bg=BG_PANEL, padx=10, pady=8)
        input_bar.pack(fill=tk.X, side=tk.BOTTOM)
        self.var_cmd = tk.StringVar()
        self.entry_cmd = tk.Entry(
            input_bar,
            textvariable=self.var_cmd,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 10),
        )
        self.entry_cmd.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 8))
        self.entry_cmd.bind("<Return>", lambda _e: self.action_send_local_command())
        ttk.Button(input_bar, text="发送指令", command=self.action_send_local_command).pack(side=tk.RIGHT)

        # 3. Right Side Column (3 stacked panels)
        right = tk.Frame(body, bg=BG_MAIN)
        body.add(right, minsize=380, width=480)

        # 3a. Right Top: Model & Balance Panel
        pnl_model = tk.Frame(right, bg=BG_PANEL, padx=10, pady=8, highlightbackground=BORDER_COLOR, highlightthickness=1)
        pnl_model.pack(fill=tk.X, pady=(0, 8))

        m_hdr = tk.Frame(pnl_model, bg=BG_PANEL)
        m_hdr.pack(fill=tk.X)
        ttk.Label(m_hdr, text="模型与账户余额", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Button(m_hdr, text="刷新余额", style="Secondary.TButton", command=self.action_refresh_balance).pack(side=tk.RIGHT)

        self.lbl_balance = ttk.Label(pnl_model, text="余额：等待刷新…", style="TLabel")
        self.lbl_balance.pack(fill=tk.X, pady=(4, 6))

        grid_m = tk.Frame(pnl_model, bg=BG_PANEL)
        grid_m.pack(fill=tk.X)
        self.var_reasoner = tk.StringVar()
        self.var_chat = tk.StringVar()
        self.var_flash = tk.StringVar()
        self.var_default_agent = tk.StringVar(value="antigravity")

        for row_idx, (lbl_txt, var) in enumerate(
            (("深度推理 (Reasoner)", self.var_reasoner), ("常规决策 (Chat)", self.var_chat), ("视觉快反 (Flash)", self.var_flash))
        ):
            ttk.Label(grid_m, text=lbl_txt, style="Muted.TLabel").grid(row=row_idx, column=0, sticky="w", pady=2, padx=(0, 8))
            cb = ttk.Combobox(grid_m, textvariable=var, values=MODEL_PRESETS, width=22)
            cb.grid(row=row_idx, column=1, sticky="ew", pady=2)
        ttk.Label(grid_m, text="默认智能体", style="Muted.TLabel").grid(row=3, column=0, sticky="w", pady=2, padx=(0, 8))
        cb_agent = ttk.Combobox(
            grid_m,
            textvariable=self.var_default_agent,
            values=("antigravity", "chatgpt_desktop"),
            width=22,
            state="readonly",
        )
        cb_agent.grid(row=3, column=1, sticky="ew", pady=2)
        grid_m.columnconfigure(1, weight=1)

        save_row = tk.Frame(pnl_model, bg=BG_PANEL)
        save_row.pack(fill=tk.X, pady=(6, 4))
        ttk.Button(save_row, text="保存并切换模型", command=self.action_save_models).pack(side=tk.RIGHT)
        ttk.Button(save_row, text="切换智能体", style="Secondary.TButton", command=self.action_save_default_agent).pack(side=tk.RIGHT, padx=(0, 6))
        self.lbl_model_stats = ttk.Label(pnl_model, text="调用：0 次 | Tokens：0 (in 0 / out 0)", style="Muted.TLabel")
        self.lbl_model_stats.pack(fill=tk.X, pady=(2, 0))
        self.lbl_last_call = ttk.Label(pnl_model, text="最近调用：暂无", style="Muted.TLabel")
        self.lbl_last_call.pack(fill=tk.X)

        # 3b. Right Middle: 5-Layer Telemetry Panel
        pnl_tele = tk.Frame(right, bg=BG_PANEL, padx=10, pady=8, highlightbackground=BORDER_COLOR, highlightthickness=1)
        pnl_tele.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(pnl_tele, text="五层运行遥测 (Layers 0–4)", style="Section.TLabel").pack(anchor="w", pady=(0, 4))

        self.lbl_l0 = ttk.Label(pnl_tele, text="第 0 层 Gateway/ASR：待启动 | CPU INT8 (0 MB)", style="TLabel")
        self.lbl_l0.pack(anchor="w")
        self.lbl_l1 = ttk.Label(pnl_tele, text="第 1 层 Observer：DXGI/GDI + UIA 单缓存就绪", style="TLabel")
        self.lbl_l1.pack(anchor="w")
        self.lbl_l2 = ttk.Label(pnl_tele, text="第 2 层 Scheduler：CAP_BG 0/4 | 对话记忆 0 轮", style="TLabel")
        self.lbl_l2.pack(anchor="w")
        self.lbl_l3 = ttk.Label(pnl_tele, text="第 3 层 Executor：DesktopSeatLock 空闲 | 真人接管 否", style="TLabel")
        self.lbl_l3.pack(anchor="w")
        self.lbl_l4 = ttk.Label(pnl_tele, text="第 4 层 Guardrails：红绿灯护栏 + 合规硬门禁 启用", style="TLabel")
        self.lbl_l4.pack(anchor="w")

        # 3c. Right Bottom: Recent Artifacts & Filterable Live Logs
        pnl_bot = tk.Frame(right, bg=BG_PANEL, padx=8, pady=6, highlightbackground=BORDER_COLOR, highlightthickness=1)
        pnl_bot.pack(fill=tk.BOTH, expand=True)

        nb = ttk.Notebook(pnl_bot)
        nb.pack(fill=tk.BOTH, expand=True)

        # Tab 1: Recent outputs/ files
        tab_art = tk.Frame(nb, bg=BG_PANEL)
        nb.add(tab_art, text="近期产物 (outputs/)")
        art_top = tk.Frame(tab_art, bg=BG_PANEL, pady=4)
        art_top.pack(fill=tk.X)
        ttk.Label(art_top, text="双击条目在资源管理器定位", style="Muted.TLabel").pack(side=tk.LEFT)
        ttk.Button(art_top, text="刷新", style="Secondary.TButton", command=self._refresh_artifacts_list).pack(side=tk.RIGHT)

        self.list_artifacts = tk.Listbox(
            tab_art,
            bg=BG_INPUT,
            fg=FG_TEXT,
            selectbackground="#2563EB",
            relief=tk.FLAT,
            font=("Consolas", 9),
        )
        self.list_artifacts.pack(fill=tk.BOTH, expand=True)
        self.list_artifacts.bind("<Double-Button-1>", lambda _e: self._open_selected_artifact())

        # Tab 2: Filterable Live Logs
        tab_log = tk.Frame(nb, bg=BG_PANEL)
        nb.add(tab_log, text="实时日志")
        log_bar = tk.Frame(tab_log, bg=BG_PANEL, pady=4)
        log_bar.pack(fill=tk.X)
        ttk.Label(log_bar, text="级别过滤：", style="Muted.TLabel").pack(side=tk.LEFT)
        self.var_log_level = tk.StringVar(value="ALL")
        cb_lvl = ttk.Combobox(
            log_bar,
            textvariable=self.var_log_level,
            values=("ALL", "INFO", "WARNING", "ERROR"),
            width=10,
            state="readonly",
        )
        cb_lvl.pack(side=tk.LEFT, padx=4)
        cb_lvl.bind("<<ComboboxSelected>>", lambda _e: self._rerender_logs())

        self.txt_logs = tk.Text(
            tab_log,
            bg=BG_INPUT,
            fg="#CBD5E1",
            font=("Consolas", 8),
            wrap=tk.WORD,
            relief=tk.FLAT,
            state=tk.DISABLED,
        )
        self.txt_logs.pack(fill=tk.BOTH, expand=True)

        # Status Bar
        self.lbl_statusbar = tk.Label(
            self.root,
            text="就绪 | 关闭窗口将最小化至系统托盘继续值守",
            bg="#0B1220",
            fg=FG_MUTED,
            anchor="w",
            padx=12,
            pady=4,
            font=("Microsoft YaHei UI", 8),
        )
        self.lbl_statusbar.pack(fill=tk.X, side=tk.BOTTOM)

    # -------------------------------------------------------------------------
    # Feed, Approval, Logs & Artifacts Rendering
    # -------------------------------------------------------------------------

    def _append_feed(self, time_str: str, tag: str, prefix: str, body: str) -> None:
        self.txt_feed.configure(state=tk.NORMAL)
        self.txt_feed.insert(tk.END, f"[{time_str}] ", "ts")
        self.txt_feed.insert(tk.END, f"{prefix} ", tag)
        self.txt_feed.insert(tk.END, f"{body}\n")
        self.txt_feed.see(tk.END)
        self.txt_feed.configure(state=tk.DISABLED)

    def _clear_feed(self) -> None:
        self.txt_feed.configure(state=tk.NORMAL)
        self.txt_feed.delete("1.0", tk.END)
        self.txt_feed.configure(state=tk.DISABLED)

    def _show_pending_approval(self, payload: dict[str, Any]) -> None:
        self._pending_approval = payload
        task_id = str(payload.get("task_id") or "")
        title = str(payload.get("title") or "🔴 待确认审批")
        summary = str(payload.get("summary") or "")
        options = payload.get("options") or [
            {"action": "approve", "label": "✅ 确认执行", "type": "danger"},
            {"action": "cancel", "label": "❌ 取消", "type": "default"},
        ]

        self.lbl_approval_title.configure(text=f"{title}（task_id={task_id}）")
        self.lbl_approval_summary.configure(text=summary[:300])
        for child in self.approval_btns_frame.winfo_children():
            child.destroy()

        for opt in options:
            act = str(opt.get("action") or "approve")
            lbl = str(opt.get("label") or act)
            btn_style = "Danger.TButton" if opt.get("type") == "danger" else "TButton"
            ttk.Button(
                self.approval_btns_frame,
                text=lbl,
                style=btn_style,
                command=lambda _t=task_id, _a=act, _l=lbl: self._resolve_approval_from_ui(_t, _a, _l),
            ).pack(side=tk.LEFT, padx=(0, 6))

        self.approval_frame.pack(fill=tk.X, padx=10, pady=(0, 6), before=self.txt_feed.master)

    def _hide_pending_approval(self) -> None:
        self._pending_approval = None
        self.approval_frame.pack_forget()

    def _resolve_approval_from_ui(self, task_id: str, action: str, label: str) -> None:
        if self._app is not None:
            ok = self._app.gateway.resolve_approval_local(task_id, action, label)
            if ok:
                self._set_status(f"已在桌面端处理审批：{label}")
        self._hide_pending_approval()

    def _append_log(self, time_str: str, level: str, message: str) -> None:
        self._log_records.append((time_str, level, message))
        if len(self._log_records) > 500:
            self._log_records = self._log_records[-500:]
        flt = self.var_log_level.get()
        if flt == "ALL" or flt == level:
            self.txt_logs.configure(state=tk.NORMAL)
            self.txt_logs.insert(tk.END, f"[{time_str}] [{level}] {message}\n")
            self.txt_logs.see(tk.END)
            self.txt_logs.configure(state=tk.DISABLED)

    def _rerender_logs(self) -> None:
        flt = self.var_log_level.get()
        self.txt_logs.configure(state=tk.NORMAL)
        self.txt_logs.delete("1.0", tk.END)
        for ts, lvl, msg in self._log_records:
            if flt == "ALL" or flt == lvl:
                self.txt_logs.insert(tk.END, f"[{ts}] [{lvl}] {msg}\n")
        self.txt_logs.see(tk.END)
        self.txt_logs.configure(state=tk.DISABLED)

    def _refresh_artifacts_list(self) -> None:
        if self.config is None:
            return
        out_root = self.config.paths.resolved_output_dir()
        files: list[Path] = []
        if out_root.is_dir():
            for sub in ("deliverables", "captures", "antigravity_tasks"):
                d = out_root / sub
                if not d.is_dir():
                    continue
                for p in d.rglob("*"):
                    if p.is_file():
                        files.append(p)
        files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
        self._recent_artifact_paths = files[:40]
        self.list_artifacts.delete(0, tk.END)
        for p in self._recent_artifact_paths:
            try:
                rel = p.relative_to(out_root)
            except ValueError:
                rel = p
            self.list_artifacts.insert(tk.END, str(rel))

    def _open_selected_artifact(self) -> None:
        sel = self.list_artifacts.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._recent_artifact_paths):
            target = self._recent_artifact_paths[idx]
            try:
                subprocess.Popen(["explorer", f"/select,{target}"])
            except Exception as exc:
                self._set_status(f"打开目录失败：{exc}")

    def _refresh_model_combos_from_config(self) -> None:
        if self.config is None:
            return
        self.var_reasoner.set(self.config.deepseek.reasoner_model)
        self.var_chat.set(self.config.deepseek.chat_model)
        self.var_flash.set(self.config.deepseek.flash_model)
        self.var_default_agent.set(self.config.agent.default_agent)

    def _set_status(self, text: str) -> None:
        self.lbl_statusbar.configure(text=text)

    # -------------------------------------------------------------------------
    # Event Polling & Periodic Telemetry
    # -------------------------------------------------------------------------

    def _poll_events(self) -> None:
        if self._closing:
            return
        processed = 0
        while processed < 60:
            try:
                ev = self._event_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            self._handle_ui_event(ev)
        self.root.after(120, self._poll_events)

    def _handle_ui_event(self, ev: RuntimeEvent) -> None:
        p = ev.payload
        if ev.kind == "feishu_in":
            src = str(p.get("source") or "feishu")
            mtype = str(p.get("msg_type") or "text")
            if mtype == "audio_transcript":
                self._append_feed(ev.time_str, "feishu_in", "[语音转写]", str(p.get("text") or ""))
            elif mtype == "card_action":
                self._append_feed(
                    ev.time_str,
                    "card",
                    "[审批回执]",
                    f"task={p.get('task_id')} 选择了「{p.get('label') or p.get('action')}」",
                )
                if self._pending_approval and self._pending_approval.get("task_id") == p.get("task_id"):
                    self._hide_pending_approval()
            elif src == "desktop_ui":
                self._append_feed(ev.time_str, "desktop_in", "[桌面直发]", str(p.get("text") or ""))
            else:
                txt = str(p.get("text") or p.get("file_name") or f"<{mtype}>")
                self._append_feed(ev.time_str, "feishu_in", "[手机飞书]", txt)
        elif ev.kind == "feishu_out":
            mtype = str(p.get("msg_type") or "text")
            if mtype == "text":
                self._append_feed(ev.time_str, "feishu_out", "[DeskPilot]", str(p.get("text") or ""))
            elif mtype == "image":
                sz_kb = int(p.get("size_bytes") or 0) / 1024.0
                self._append_feed(ev.time_str, "feishu_out", "[DeskPilot]", f"🖼️ 已推送图片（{sz_kb:.1f} KB）")
                self._refresh_artifacts_list()
            elif mtype == "file":
                self._append_feed(ev.time_str, "feishu_out", "[DeskPilot]", f"📁 已发送文件：{p.get('file_name')}")
                self._refresh_artifacts_list()
            elif mtype == "approval_card":
                self._append_feed(ev.time_str, "card", "[审批卡片]", f"{p.get('title')}：{p.get('summary')}")
            elif mtype == "progress_card":
                self._append_feed(ev.time_str, "sys", "[进度卡]", str(p.get("title") or "任务进度更新"))
        elif ev.kind == "approval_pending":
            self._show_pending_approval(p)
        elif ev.kind == "approval_cleared":
            cleared_tid = str(p.get("task_id") or "")
            if self._pending_approval and (
                not cleared_tid or self._pending_approval.get("task_id") == cleared_tid
            ):
                self._hide_pending_approval()
        elif ev.kind == "service_state":
            comp = str(p.get("component") or "daemon")
            st = str(p.get("state") or "stopped")
            detail = str(p.get("detail") or "")
            if comp == "daemon":
                self._service_state = st
                self._update_status_leds()
            elif comp == "feishu_ws":
                self._feishu_state = st
                self._update_status_leds()
            if detail:
                self._set_status(detail)
        elif ev.kind == "model_call":
            self._update_model_stats_labels()
        elif ev.kind == "log_line":
            self._append_log(ev.time_str, str(p.get("level") or "INFO"), str(p.get("message") or ""))

    def _update_status_leds(self) -> None:
        st_map = {
            "running": ("● 运行中", ACCENT_GREEN),
            "starting": ("● 启动中…", ACCENT_AMBER),
            "stopped": ("● 已停止", FG_MUTED),
            "error": ("● 异常", ACCENT_RED),
        }
        txt, col = st_map.get(self._service_state, ("● 未知", FG_MUTED))
        self.lbl_service_led.configure(text=txt, fg=col)

        fs_map = {
            "running": ("飞书: 已连接", ACCENT_GREEN),
            "stopped": ("飞书: 离线", FG_MUTED),
            "error": ("飞书: 异常", ACCENT_RED),
        }
        ftxt, fcol = fs_map.get(self._feishu_state, ("飞书: 离线", FG_MUTED))
        self.lbl_feishu_led.configure(text=ftxt, fg=fcol)

    def _update_model_stats_labels(self) -> None:
        st = self.event_bus.get_model_stats()
        self.lbl_model_stats.configure(
            text=f"调用：{st.total_calls} 次 | Tokens：{st.total_tokens} (in {st.prompt_tokens} / out {st.completion_tokens})"
        )
        if st.last_model:
            self.lbl_last_call.configure(
                text=f"最近：{st.last_tier} / {st.last_model} | {st.last_elapsed_ms:.0f} ms ({st.last_timestamp})"
            )

    def _periodic_telemetry_tick(self) -> None:
        if self._closing:
            return
        self._update_model_stats_labels()
        if self._app is not None:
            asr_cfg = self._app.config.asr
            ws_txt = "已连接" if self._app.gateway.is_ws_running else self._feishu_state
            self.lbl_l0.configure(
                text=f"第 0 层 Gateway/ASR：飞书 {ws_txt} | {asr_cfg.model_size}/{asr_cfg.device}/{asr_cfg.compute_type}"
            )
            sched = self._app.scheduler
            hist_cnt = len(self._app.history.turns) if hasattr(self._app, "history") else 0
            self.lbl_l2.configure(
                text=f"第 2 层 Scheduler：CAP_BG {sched.bg_active_count}/{sched.max_bg_concurrency} | 对话记忆 {hist_cnt} 轮"
            )
            seat_txt = "占用中" if sched.is_seat_locked else "空闲"
            tk_txt = "否"
            try:
                if getattr(self._app.core, "_initialized", False):
                    tk_txt = "是" if self._app.core.is_human_takeover().takeover else "否"
            except Exception:
                pass
            self.lbl_l3.configure(
                text=f"第 3 层 Executor：DesktopSeatLock {seat_txt} | 真人接管 {tk_txt}"
            )
        self.root.after(1500, self._periodic_telemetry_tick)

    def _trigger_vram_probe(self) -> None:
        if self._closing:
            return
        if not self._vram_checking:
            self._vram_checking = True

            def _probe() -> None:
                val = _query_process_vram_mb()
                self._vram_checking = False
                if not self._closing:
                    self.root.after(0, lambda v=val: self._apply_vram_badge(v))

            threading.Thread(target=_probe, name="deskpilot-vram-probe", daemon=True).start()
        self.root.after(8000, self._trigger_vram_probe)

    def _apply_vram_badge(self, vram_str: str) -> None:
        self._vram_text = vram_str
        is_zero = vram_str in ("0 MB", "n/a")
        self.lbl_vram_badge.configure(
            text=f"GPU 显存: {vram_str}",
            bg="#14532D" if is_zero else "#7F1D1D",
            fg="#86EFAC" if is_zero else "#FCA5A5",
        )

    # -------------------------------------------------------------------------
    # User Control Actions
    # -------------------------------------------------------------------------

    def action_start_service(self) -> None:
        if self._service_state in ("running", "starting"):
            return
        self._reload_config()
        if self.config is None:
            return
        self._refresh_model_combos_from_config()

        has_feishu = bool(self.config.feishu.app_id and self.config.feishu.app_secret)
        self._app = DeskPilotApp(self.config, event_bus=self.event_bus)

        async def _runner() -> None:
            assert self._app is not None
            stop_ev = asyncio.Event()
            self._service_stop_event = stop_ev
            try:
                await self._app.run_forever(
                    stop_event=stop_ev,
                    install_signal_handlers=False,
                    start_feishu_ws=has_feishu,
                )
            except Exception as exc:
                self.event_bus.emit("service_state", component="daemon", state="error", detail=f"启动失败：{exc}")

        self._service_task = self._submit_coro(_runner())
        if not has_feishu:
            self._append_feed(time.strftime("%H:%M:%S"), "sys", "[系统]", "未配置飞书凭据，已以本地桌面模式启动。")

    def action_stop_service(self) -> None:
        if self._service_stop_event is not None and self._async_loop is not None and not self._async_loop.is_closed():
            self._async_loop.call_soon_threadsafe(self._service_stop_event.set)
        self._service_state = "stopped"
        self._feishu_state = "stopped"
        self._update_status_leds()

    def action_restart_service(self) -> None:
        self.action_stop_service()
        self.root.after(450, self.action_start_service)

    def action_reset_takeover(self) -> None:
        if self._app is not None:
            try:
                self._app.core.reset_human_takeover()
                self._append_feed(time.strftime("%H:%M:%S"), "sys", "[系统]", "✅ 已复位真人物理让权标志。")
                self._set_status("已复位真人物理让权状态")
            except Exception as exc:
                self._set_status(f"复位接管失败：{exc}")

    def action_screenshot(self) -> None:
        if self._app is None:
            self._set_status("请先启动服务后再截屏")
            return
        self._submit_coro(self._app.submit_local_command("截屏", mirror_to_feishu=True))

    def action_open_outputs(self) -> None:
        if self.config is None:
            return
        out_dir = self.config.paths.ensure_output_dirs()
        try:
            os.startfile(str(out_dir))  # type: ignore[attr-defined]
        except Exception as exc:
            self._set_status(f"打开 outputs 目录失败：{exc}")

    def action_clear_history(self) -> None:
        if self._app is not None and hasattr(self._app, "history"):
            self._app.history._turns.clear()
            self._append_feed(time.strftime("%H:%M:%S"), "sys", "[系统]", "🧹 已清空跨轮对话记忆。")
            self._set_status("已清空对话记忆")

    def action_send_local_command(self) -> None:
        cmd = self.var_cmd.get().strip()
        if not cmd:
            return
        if self._app is None:
            self._set_status("请先启动服务后再发送指令")
            return
        self.var_cmd.set("")
        self._submit_coro(self._app.submit_local_command(cmd, mirror_to_feishu=True))

    def action_refresh_balance(self) -> None:
        if self.config is None:
            return
        self.lbl_balance.configure(text="余额：正在查询…")
        base_url = self.config.deepseek.base_url
        api_key = self.config.deepseek.api_key

        async def _fetch() -> None:
            snap: BalanceSnapshot = await fetch_deepseek_balance(base_url, api_key)
            if not self._closing:
                self.root.after(0, lambda s=snap: self._apply_balance_snapshot(s))

        self._submit_coro(_fetch())

    def _apply_balance_snapshot(self, snap: BalanceSnapshot) -> None:
        if snap.ok and snap.supported:
            self.lbl_balance.configure(text=f"余额：{snap.summary_text}（{snap.checked_at}）")
        else:
            self.lbl_balance.configure(text=f"余额：{snap.summary_text}")

    def action_save_models(self) -> None:
        r_m = self.var_reasoner.get().strip()
        c_m = self.var_chat.get().strip()
        f_m = self.var_flash.get().strip()
        try:
            update_deepseek_models(
                self.config_path,
                reasoner_model=r_m,
                chat_model=c_m,
                flash_model=f_m,
            )
            if self.config is not None:
                if r_m:
                    self.config.deepseek.reasoner_model = r_m
                if c_m:
                    self.config.deepseek.chat_model = c_m
                if f_m:
                    self.config.deepseek.flash_model = f_m
            if self._app is not None and self._app.llm is not None:
                self._app.llm.update_models(reasoner_model=r_m, chat_model=c_m, flash_model=f_m)
            self._set_status(f"模型已保存并切换：{r_m} / {c_m} / {f_m}")
            self._append_feed(time.strftime("%H:%M:%S"), "sys", "[模型切换]", f"已切换为 {r_m} | {c_m} | {f_m}")
        except Exception as exc:
            messagebox.showerror("保存失败", f"无法写入模型配置：{exc}")

    def action_save_default_agent(self) -> None:
        chosen = self.var_default_agent.get().strip()
        try:
            update_default_agent(self.config_path, chosen)
            if self.config is not None:
                self.config.agent.default_agent = chosen  # type: ignore[assignment]
            if self._app is not None:
                self._app.set_default_agent(chosen)
            self._set_status(f"默认委派智能体已切换为：{chosen}")
            self._append_feed(time.strftime("%H:%M:%S"), "sys", "[智能体切换]", f"默认委派智能体已切换为 {chosen}")
        except Exception as exc:
            messagebox.showerror("保存失败", f"无法写入智能体配置：{exc}")

    # -------------------------------------------------------------------------
    # Window / Tray / Shutdown Lifecycle
    # -------------------------------------------------------------------------

    def show_window(self) -> None:
        if self._closing:
            return
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass

    def _on_window_close_requested(self) -> None:
        if self._tray is not None:
            self.root.withdraw()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._set_status("DeskPilot 已最小化至系统托盘继续后台值守（右键托盘可彻底退出）")
        else:
            self.shutdown_and_exit()

    def shutdown_and_exit(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self.action_stop_service()
            if self._service_task is not None:
                try:
                    self._service_task.result(timeout=2.5)
                except Exception:
                    pass
            if self._app is not None:
                try:
                    self._app.gateway.stop()
                except Exception:
                    pass
                try:
                    self._app.core.shutdown()
                except Exception:
                    pass
        finally:
            if self._tray is not None:
                self._tray.stop()
            try:
                self._unsub()
            except Exception:
                pass
            logging.getLogger("deskpilot").removeHandler(self._log_handler)
            if self._async_loop is not None and not self._async_loop.is_closed():
                self._async_loop.call_soon_threadsafe(self._async_loop.stop)
            try:
                self.root.quit()
                self.root.destroy()
            except Exception:
                pass

    def run(self) -> int:
        self.root.mainloop()
        return 0


def run_desktop_ui(config_path: str | None = None) -> int:
    enable_per_monitor_dpi_v2()
    mutex_handle, is_first = acquire_single_instance_mutex()
    if not is_first:
        bring_existing_window_to_front(APP_WINDOW_TITLE)
        release_single_instance_mutex(mutex_handle)
        return 0

    try:
        ui = DeskPilotDesktopUI(config_path=config_path, auto_start_service=True, enable_tray=True)
        return ui.run()
    finally:
        release_single_instance_mutex(mutex_handle)
