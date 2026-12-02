"""Layer 2 & 3 Adapter: Game & App Launcher (Shortcut/Steam Discovery + CAP_BG Window Polling).

Execution flow:
1. Resolve target app/game via custom aliases, Desktop/Start Menu `.lnk` shortcuts, and
   Steam `libraryfolders.vdf` + `appmanifest_*.acf` manifests.
2. Launch executable/shortcut/Steam URI non-blockingly.
3. Optional short-slice `DesktopSeatLock` to click a green-light launcher button
   ("开始游戏" / "更新" / "启动" / "Play"), then IMMEDIATELY release `DesktopSeatLock`.
4. Transition into `CAP_BG` background slot to poll `core.list_windows()` with ZERO seat
   lock contention until the target main window is ready, then push a status screenshot to Feishu.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

import psutil

from deskpilot.core_bridge import DeskCore, UIElement, WindowEntry
from deskpilot.gateway_feishu import FeishuGateway
from deskpilot.guardrails import RiskLevel, detect_human_handoff_gate, evaluate_action
from deskpilot.scheduler import ResourceLockScheduler

logger = logging.getLogger(__name__)

DEFAULT_ALIASES: dict[str, tuple[str, ...]] = {
    "星铁": ("starrail", "崩坏：星穹铁道", "星穹铁道", "hoyoplay", "米哈游启动器"),
    "崩铁": ("starrail", "崩坏：星穹铁道", "星穹铁道", "hoyoplay", "米哈游启动器"),
    "原神": ("genshin", "原神", "hoyoplay", "米哈游启动器"),
    "绝区零": ("zenless", "绝区零", "hoyoplay", "米哈游启动器"),
    "微信": ("wechat", "weixin", "微信"),
    "qq": ("qq", "腾讯qq"),
    "网易云": ("网易云音乐", "cloudmusic", "网易云"),
    "网易云音乐": ("网易云音乐", "cloudmusic", "网易云"),
    "qq音乐": ("qqmusic", "qq音乐"),
    "记事本": ("记事本", "notepad"),
    "计算器": ("计算器", "calculator"),
    "画图": ("画图", "paint"),
    "edge": ("microsoft edge", "edge"),
    "浏览器": ("microsoft edge", "edge", "chrome"),
    "antigravity": ("antigravity",),
    "steam": ("steam",),
}

BUILTIN_SYSTEM_APPS: dict[str, str] = {
    "记事本": "notepad.exe",
    "notepad": "notepad.exe",
    "计算器": "calc.exe",
    "calculator": "calc.exe",
    "画图": "mspaint.exe",
    "paint": "mspaint.exe",
    "资源管理器": "explorer.exe",
    "文件管理器": "explorer.exe",
    "edge": "msedge.exe",
    "浏览器": "msedge.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
}

APP_PROCESS_NAMES: dict[str, tuple[str, ...]] = {
    "网易云": ("cloudmusic.exe",),
    "网易云音乐": ("cloudmusic.exe",),
    "cloudmusic": ("cloudmusic.exe",),
    "qq音乐": ("qqmusic.exe",),
    "微信": ("weixin.exe", "wechat.exe"),
    "wechat": ("weixin.exe", "wechat.exe"),
    "weixin": ("weixin.exe", "wechat.exe"),
    "qq": ("qq.exe",),
    "steam": ("steam.exe",),
    "antigravity": ("antigravity.exe",),
    "edge": ("msedge.exe",),
    "浏览器": ("msedge.exe", "chrome.exe"),
    "chrome": ("chrome.exe",),
    "记事本": ("notepad.exe",),
    "notepad": ("notepad.exe",),
    "计算器": ("calculatorapp.exe", "calc.exe"),
    "画图": ("mspaint.exe",),
}

COMMON_APP_INSTALL_PATHS: dict[str, tuple[str, ...]] = {
    "cloudmusic.exe": (
        r"D:\Apps\CloudMusic\cloudmusic.exe",
        r"C:\Program Files (x86)\Netease\CloudMusic\cloudmusic.exe",
        r"C:\Program Files\Netease\CloudMusic\cloudmusic.exe",
        r"D:\CloudMusic\cloudmusic.exe",
    ),
    "weixin.exe": (
        r"D:\Apps\Weixin\Weixin.exe",
        r"C:\Program Files\Tencent\Weixin\Weixin.exe",
    ),
    "qqmusic.exe": (
        r"D:\Apps\QQMusic\QQMusic.exe",
        r"C:\Program Files (x86)\Tencent\QQMusic\QQMusic.exe",
    ),
    "antigravity.exe": (
        r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe",
        r"%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe",
    ),
}


@dataclass(frozen=True, slots=True)
class TrayWakeProfile:
    wake_hotkey: tuple[str, ...]
    multi_instance_on_relaunch: bool = False


TRAY_WAKE_PROFILES: dict[str, TrayWakeProfile] = {
    "weixin.exe": TrayWakeProfile(wake_hotkey=("ctrl", "alt", "w"), multi_instance_on_relaunch=True),
    "wechat.exe": TrayWakeProfile(wake_hotkey=("ctrl", "alt", "w"), multi_instance_on_relaunch=True),
    "qq.exe": TrayWakeProfile(wake_hotkey=("ctrl", "alt", "z"), multi_instance_on_relaunch=False),
}

_SHELL_PROCESS_BLACKLIST: frozenset[str] = frozenset(
    {
        "searchhost.exe",
        "searchapp.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "textinputhost.exe",
        "lockapp.exe",
        "explorer.exe",
    }
)

_WEB_SEARCH_RESULT_TOKENS: tuple[str, ...] = (
    "网页",
    "web",
    "bing",
    "百度",
    "互联网",
    "搜索建议",
    "查看网页结果",
)

_HELPER_PROC_TOKENS: tuple[str, ...] = ("reporter", "crash", "updater", "helper", "service", "daemon")


def _get_proc_name_lower(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return (psutil.Process(pid).name() or "").strip().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return ""


def _is_helper_process_name(proc_name: str) -> bool:
    low = (proc_name or "").lower()
    return any(tok in low for tok in _HELPER_PROC_TOKENS)


def _is_main_window_size(w: WindowEntry, *, allow_minimized: bool = False) -> bool:
    if w.minimized:
        return allow_minimized
    return (w.rect[2] - w.rect[0]) >= 220 and (w.rect[3] - w.rect[1]) >= 150

LAUNCHER_PLAY_KEYWORDS: tuple[str, ...] = (
    "开始游戏",
    "启动游戏",
    "更新游戏",
    "立即更新",
    "获取游戏",
    "更新",
    "开始",
    "启动",
    "play",
    "launch",
    "update",
)


@dataclass(slots=True)
class AppEntry:
    name: str
    target: str  # filesystem path or `steam://rungameid/<id>`
    source: str  # "alias" | "shortcut" | "steam"


@dataclass(slots=True)
class LaunchResult:
    ok: bool
    app_name: str
    status: str  # "ready" | "launched_timeout" | "tray_locked" | "not_found" | "error"
    launched_target: str = ""
    clicked_launcher_button: str = ""
    ready_hwnd: int = 0
    ready_title: str = ""
    screenshot_sent: bool = False
    elapsed_s: float = 0.0
    detail: str = ""
    activation_tier: str = ""  # "tier1_taskbar" | "tier1_tray" | "tier2_direct" | "tier3_start_menu" | ""


def _parse_steam_library_paths(vdf_path: Path) -> list[Path]:
    libs: list[Path] = []
    if not vdf_path.is_file():
        return libs
    try:
        text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return libs
    for m in re.finditer(r'"path"\s+"([^"]+)"', text):
        raw_p = m.group(1).replace("\\\\", "\\")
        p = Path(raw_p) / "steamapps"
        if p.is_dir():
            libs.append(p)
    return libs


def _scan_steam_manifests(extra_roots: Sequence[Path] = ()) -> list[AppEntry]:
    entries: list[AppEntry] = []
    candidate_steamapps: set[Path] = set()
    default_roots = [
        Path(r"C:\Program Files (x86)\Steam\steamapps"),
        Path(r"C:\Program Files\Steam\steamapps"),
        Path(r"D:\Steam\steamapps"),
        Path(r"D:\SteamLibrary\steamapps"),
        Path(r"E:\Steam\steamapps"),
        Path(r"E:\SteamLibrary\steamapps"),
    ]
    for root in [*default_roots, *extra_roots]:
        if root.is_dir():
            candidate_steamapps.add(root)
            vdf = root / "libraryfolders.vdf"
            for lib in _parse_steam_library_paths(vdf):
                candidate_steamapps.add(lib)

    seen_appids: set[str] = set()
    for steamapps in candidate_steamapps:
        try:
            for acf in steamapps.glob("appmanifest_*.acf"):
                text = acf.read_text(encoding="utf-8", errors="ignore")
                m_id = re.search(r'"appid"\s+"(\d+)"', text)
                m_name = re.search(r'"name"\s+"([^"]+)"', text)
                if m_id and m_name:
                    appid = m_id.group(1)
                    if appid in seen_appids:
                        continue
                    seen_appids.add(appid)
                    entries.append(
                        AppEntry(
                            name=m_name.group(1).strip(),
                            target=f"steam://rungameid/{appid}",
                            source="steam",
                        )
                    )
        except OSError:
            continue
    return entries


def _scan_windows_shortcuts(extra_dirs: Sequence[Path] = ()) -> list[AppEntry]:
    dirs: list[Path] = []
    for env_var, sub in (
        ("USERPROFILE", "Desktop"),
        ("PUBLIC", "Desktop"),
        ("APPDATA", r"Microsoft\Windows\Start Menu\Programs"),
        ("PROGRAMDATA", r"Microsoft\Windows\Start Menu\Programs"),
    ):
        base = os.environ.get(env_var)
        if base:
            p = Path(base) / sub
            if p.is_dir():
                dirs.append(p)
    dirs.extend(Path(d) for d in extra_dirs if Path(d).is_dir())

    entries: list[AppEntry] = []
    seen: set[str] = set()
    for root in dirs:
        try:
            for lnk in root.rglob("*.lnk"):
                key = str(lnk).lower()
                if key in seen:
                    continue
                seen.add(key)
                entries.append(AppEntry(name=lnk.stem, target=str(lnk), source="shortcut"))
        except OSError:
            continue
    return entries


class AppCatalog:
    """Discovers locally installed shortcuts, Steam games, and custom aliases."""

    def __init__(
        self,
        custom_aliases: dict[str, str] | None = None,
        *,
        extra_shortcut_dirs: Sequence[Path] = (),
        extra_steamapps_dirs: Sequence[Path] = (),
    ) -> None:
        self._custom_aliases = {k.strip().lower(): v.strip() for k, v in (custom_aliases or {}).items()}
        self._extra_shortcut_dirs = list(extra_shortcut_dirs)
        self._extra_steamapps_dirs = list(extra_steamapps_dirs)
        self._entries: list[AppEntry] | None = None

    def refresh(self) -> list[AppEntry]:
        shortcuts = _scan_windows_shortcuts(self._extra_shortcut_dirs)
        steam_games = _scan_steam_manifests(self._extra_steamapps_dirs)
        self._entries = shortcuts + steam_games
        return self._entries

    def entries(self) -> list[AppEntry]:
        if self._entries is None:
            return self.refresh()
        return self._entries

    def resolve(self, query: str) -> AppEntry | None:
        q = (query or "").strip()
        if not q:
            return None
        q_low = q.lower()

        # Direct filesystem path or steam URI
        if q_low.startswith("steam://") or Path(q).is_file():
            return AppEntry(name=Path(q).stem or q, target=q, source="direct")

        # Expand aliases into ranked keywords
        keywords: list[str] = [q_low]
        for alias, mapped in self._custom_aliases.items():
            if alias in q_low or q_low in alias:
                if Path(mapped).is_file() or mapped.lower().startswith("steam://"):
                    return AppEntry(name=alias, target=mapped, source="alias")
                keywords.insert(0, mapped.lower())

        for alias, targets in DEFAULT_ALIASES.items():
            if alias in q_low:
                for t in targets:
                    if t not in keywords:
                        keywords.append(t)

        all_entries = self.entries()
        # Exact name match first, then substring match
        for kw in keywords:
            for e in all_entries:
                if e.name.lower() == kw:
                    return e
        for kw in keywords:
            for e in all_entries:
                if kw in e.name.lower():
                    return e

        # Built-in Windows system apps (notepad, calc, mspaint, msedge, explorer, cmd, powershell)
        for alias, exe_name in BUILTIN_SYSTEM_APPS.items():
            if alias in q_low:
                found = shutil.which(exe_name) or exe_name
                return AppEntry(name=alias, target=found, source="builtin")

        # Running process exe or common install path lookup via APP_PROCESS_NAMES
        target_procs: list[str] = []
        for alias, pnames in APP_PROCESS_NAMES.items():
            if alias in q_low:
                for pn in pnames:
                    if pn not in target_procs:
                        target_procs.append(pn)

        if target_procs:
            for proc in psutil.process_iter(["name", "exe"]):
                try:
                    pname = (proc.info.get("name") or "").strip().lower()
                    if pname in target_procs and not _is_helper_process_name(pname):
                        exe = (proc.info.get("exe") or "").strip()
                        if exe and Path(exe).is_file():
                            return AppEntry(name=q, target=exe, source="running_process")
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                    continue
            for pn in target_procs:
                for raw_candidate in COMMON_APP_INSTALL_PATHS.get(pn, ()):
                    candidate = os.path.expandvars(raw_candidate)
                    if Path(candidate).is_file():
                        return AppEntry(name=q, target=candidate, source="common_path")
                which_hit = shutil.which(pn)
                if which_hit:
                    return AppEntry(name=q, target=which_hit, source="path")

        which_q = shutil.which(q)
        if which_q:
            return AppEntry(name=Path(which_q).stem, target=which_q, source="path")
        return None


def _default_start_target(target: str) -> None:
    if hasattr(os, "startfile"):
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        subprocess.Popen([target])


class AppLauncher:
    """Launches apps/games non-blockingly with short-slice click + CAP_BG window watch."""

    def __init__(
        self,
        core: DeskCore,
        scheduler: ResourceLockScheduler,
        *,
        gateway: FeishuGateway | None = None,
        catalog: AppCatalog | None = None,
        start_fn: Callable[[str], None] | None = None,
        allow_start_menu_fallback: bool | None = None,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self.gateway = gateway
        self.catalog = catalog or AppCatalog()
        self._start_fn = start_fn or _default_start_target
        if allow_start_menu_fallback is None:
            self.allow_start_menu_fallback = start_fn is None
        else:
            self.allow_start_menu_fallback = bool(allow_start_menu_fallback)

    def _find_running_target_processes(self, proc_names: set[str]) -> list[str]:
        if not proc_names:
            return []
        found: list[str] = []
        for proc in psutil.process_iter(["name"]):
            try:
                pname = (proc.info.get("name") or "").strip().lower()
                if pname in proc_names and not _is_helper_process_name(pname):
                    if pname not in found:
                        found.append(pname)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue
        return found

    async def _fallback_launch_via_start_menu(
        self,
        task_id: str,
        app_query: str,
        *,
        pre_hwnds: set[int] | None = None,
        ready_window_substr: str | None = None,
        poll_timeout_s: float = 12.0,
        poll_interval_s: float = 0.4,
    ) -> WindowEntry | None:
        """Tier 3 single-shot fallback: open Windows Search (Win+S), paste app name, click local app item."""
        if pre_hwnds is None:
            existing = await asyncio.to_thread(self.core.list_windows)
            pre_hwnds = {w.hwnd for w in existing}

        aborted = False
        async with self.scheduler.acquire_desktop_seat(f"{task_id}-t3-start", expected_hwnd=0):
            await asyncio.to_thread(self.core.hotkey, ["win", "s"], False)
            await asyncio.sleep(0.45)
            await asyncio.to_thread(self.core.paste_text_atomic, app_query, True)
            await asyncio.sleep(0.55)
            snap = await asyncio.to_thread(self.core.uia_snapshot, 0, 80)
            if snap is None or len(snap.elements) < 3:
                await asyncio.sleep(0.3)
                snap = await asyncio.to_thread(self.core.uia_snapshot, 0, 80)

            if snap is not None:
                handoff = detect_human_handoff_gate(
                    window_title=snap.window_title, elements=snap.elements
                )
                if handoff is not None:
                    aborted = True
                    try:
                        await asyncio.to_thread(self.core.key, "esc", True)
                    except Exception:
                        pass
                else:
                    q_low = (app_query or "").strip().lower()
                    has_web_suggestion = False
                    local_candidates: list[tuple[int, UIElement]] = []
                    for el in snap.elements:
                        combined = f"{el.name} {el.value}".lower()
                        if any(wt in combined for wt in _WEB_SEARCH_RESULT_TOKENS):
                            has_web_suggestion = True
                            continue
                        if not el.enabled or el.role not in ("ListItem", "Button", "MenuItem"):
                            continue
                        name_low = (el.name or "").strip().lower()
                        if not name_low:
                            continue
                        is_name_match = bool(q_low and (q_low in name_low or name_low in q_low))
                        is_app_badge = any(tok in combined for tok in ("应用", "app", "打开"))
                        if is_name_match or is_app_badge:
                            score = (2 if is_name_match else 0) + (1 if is_app_badge else 0)
                            local_candidates.append((score, el))

                    if local_candidates:
                        local_candidates.sort(key=lambda item: item[0], reverse=True)
                        chosen = local_candidates[0][1]
                        await asyncio.to_thread(self.core.click, *chosen.center)
                    elif has_web_suggestion:
                        # Only web search suggestions exist -> app not installed locally; NEVER press Enter!
                        aborted = True
                        try:
                            await asyncio.to_thread(self.core.key, "esc", True)
                        except Exception:
                            pass
                    else:
                        await asyncio.to_thread(self.core.key, "enter", False)
            else:
                await asyncio.to_thread(self.core.key, "enter", False)

        if aborted:
            return None

        # Transition to CAP_BG slot (0 ms DesktopSeatLock) to watch for newly opened main window
        ready_win: WindowEntry | None = None
        async with self.scheduler.acquire_bg_slot(f"{task_id}-t3-watch"):
            deadline = time.monotonic() + max(0.2, float(poll_timeout_s))
            while time.monotonic() <= deadline:
                windows = await asyncio.to_thread(self.core.list_windows)
                match = self._find_existing_app_window(
                    windows,
                    app_query,
                    ready_window_substr=ready_window_substr,
                    allow_minimized=False,
                )
                if match is not None:
                    ready_win = match
                    break
                for w in windows:
                    if w.hwnd in pre_hwnds or w.minimized:
                        continue
                    if not _is_main_window_size(w, allow_minimized=False):
                        continue
                    pname = _get_proc_name_lower(w.pid)
                    if pname and (pname in _SHELL_PROCESS_BLACKLIST or _is_helper_process_name(pname)):
                        continue
                    ready_win = w
                    break
                if ready_win is not None:
                    break
                await asyncio.sleep(poll_interval_s)

        if ready_win is None:
            # Dismiss any lingering Start Menu / Search popup with a single Esc
            try:
                async with self.scheduler.acquire_desktop_seat(f"{task_id}-t3-esc", expected_hwnd=0):
                    await asyncio.to_thread(self.core.key, "esc", True)
            except Exception:
                pass
            return None

        return ready_win

    def _find_window_matching(self, windows: Sequence[WindowEntry], substr: str) -> WindowEntry | None:
        sub_low = substr.lower()
        for w in windows:
            if sub_low in w.title.lower():
                return w
        return None

    def _expected_process_names(
        self,
        app_query: str,
        *,
        launched_target: str = "",
        entry_name: str = "",
    ) -> set[str]:
        procs: set[str] = set()
        for src in (app_query, entry_name):
            low = (src or "").strip().lower()
            if not low:
                continue
            for alias, pnames in APP_PROCESS_NAMES.items():
                if alias in low:
                    procs.update(pnames)
            for alias, exe_name in BUILTIN_SYSTEM_APPS.items():
                if alias in low:
                    procs.add(exe_name.lower())
        if launched_target and launched_target.lower().endswith(".exe"):
            base = Path(launched_target).name.lower()
            if base and not _is_helper_process_name(base):
                procs.add(base)
        return procs

    def _find_window_by_process(
        self,
        windows: Sequence[WindowEntry],
        proc_names: set[str],
        *,
        allow_minimized: bool = False,
    ) -> WindowEntry | None:
        if not proc_names:
            return None
        matches: list[WindowEntry] = []
        for w in windows:
            if not _is_main_window_size(w, allow_minimized=allow_minimized):
                continue
            pname = _get_proc_name_lower(w.pid)
            if pname and pname in proc_names and not _is_helper_process_name(pname):
                matches.append(w)
        if not matches:
            return None
        return max(
            matches,
            key=lambda w: (
                0 if w.minimized else 1,
                max(0, w.rect[2] - w.rect[0]) * max(0, w.rect[3] - w.rect[1]),
            ),
        )

    def _find_existing_app_window(
        self,
        windows: Sequence[WindowEntry],
        app_query: str,
        *,
        ready_window_substr: str | None = None,
        entry_name: str = "",
        launched_target: str = "",
        allow_minimized: bool = True,
    ) -> WindowEntry | None:
        """Check whether the target app window exists (process-name first, then title keywords)."""
        if ready_window_substr:
            match = self._find_window_matching(windows, ready_window_substr)
            if match is not None and (allow_minimized or not match.minimized):
                return match
            return None

        # Priority 1: Match by process name (handles apps like CloudMusic whose title is a song name!)
        proc_names = self._expected_process_names(
            app_query, launched_target=launched_target, entry_name=entry_name
        )
        proc_win = self._find_window_by_process(
            windows, proc_names, allow_minimized=allow_minimized
        )
        if proc_win is not None:
            return proc_win

        # Priority 2: Title keyword fallback
        candidates: list[str] = []
        q_low = (app_query or "").strip().lower()
        if q_low:
            candidates.append(q_low)
        if entry_name and entry_name.strip().lower() not in candidates:
            candidates.append(entry_name.strip().lower())
        for alias, targets in DEFAULT_ALIASES.items():
            if alias in q_low:
                for t in targets:
                    if t not in candidates:
                        candidates.append(t)

        passes = (True, False) if allow_minimized else (True,)
        for require_vis in passes:
            for kw in candidates:
                for w in windows:
                    if require_vis and w.minimized:
                        continue
                    if not _is_main_window_size(w, allow_minimized=not require_vis):
                        continue
                    if kw and kw in w.title.lower():
                        return w
        return None

    async def _try_click_passwordless_entry(
        self,
        task_id: str,
        win: WindowEntry,
        *,
        app_query: str = "",
        ready_window_substr: str | None = None,
        entry_name: str = "",
        launched_target: str = "",
        wait_settled_ms: int = 0,
        cold_start_recheck: bool = False,
        max_wait_s: float = 8.0,
        poll_interval_s: float = 0.35,
    ) -> WindowEntry:
        """Short-slice DesktopSeatLock: click one-click passwordless entry button if safe, then wait for handoff.

        Returns the updated WindowEntry (may have a brand-new HWND after splash -> main window replacement).
        """
        from deskpilot.guardrails import (
            detect_human_handoff_gate,
            detect_transition_loading,
            find_passwordless_entry_button,
        )

        clicked = False
        in_loading = False
        need_cold_recheck = False
        old_hwnd = win.hwnd
        old_rect = win.rect
        async with self.scheduler.acquire_desktop_seat(
            task_id,
            expected_hwnd=win.hwnd,
            wait_settled_ms=wait_settled_ms,
        ) as seat:
            snap = seat.snapshot
            if snap is not None:
                old_rect = snap.rect
                ow = max(0, old_rect[2] - old_rect[0])
                oh = max(0, old_rect[3] - old_rect[1])
                is_small_now = ow > 0 and oh > 0 and (ow < 520 or oh < 420)
                if (
                    detect_human_handoff_gate(
                        window_title=snap.window_title, elements=snap.elements
                    )
                    is None
                ):
                    entry_btn = find_passwordless_entry_button(
                        snap.elements, window_title=snap.window_title
                    )
                    if entry_btn is not None:
                        await asyncio.to_thread(self.core.click, *entry_btn.center)
                        clicked = True
                    elif detect_transition_loading(
                        snap.elements, window_title=snap.window_title
                    ):
                        in_loading = True
                    elif cold_start_recheck and is_small_now and not any(
                        el.role in ("Edit", "Document") and el.enabled for el in snap.elements
                    ):
                        need_cold_recheck = True

        # Cold-start small splash recheck: avoid missing "进入微信" during initial 0.3s white-box render
        if need_cold_recheck:
            await asyncio.sleep(0.60)
            async with self.scheduler.acquire_desktop_seat(
                f"{task_id}-recheck",
                expected_hwnd=win.hwnd,
                wait_settled_ms=0,
            ) as seat2:
                snap2 = seat2.snapshot
                if snap2 is not None:
                    old_rect = snap2.rect
                    if (
                        detect_human_handoff_gate(
                            window_title=snap2.window_title, elements=snap2.elements
                        )
                        is None
                    ):
                        entry_btn2 = find_passwordless_entry_button(
                            snap2.elements, window_title=snap2.window_title
                        )
                        if entry_btn2 is not None:
                            await asyncio.to_thread(self.core.click, *entry_btn2.center)
                            clicked = True
                        elif detect_transition_loading(
                            snap2.elements, window_title=snap2.window_title
                        ):
                            in_loading = True

        if not clicked and not in_loading:
            return win

        # Non-blocking wait (outside DesktopSeatLock) for transition splash -> main window handoff
        old_w = max(0, old_rect[2] - old_rect[0])
        old_h = max(0, old_rect[3] - old_rect[1])
        is_small_login_splash = old_w > 0 and old_h > 0 and (old_w < 520 or old_h < 420)
        cur_win = win
        t_start = time.monotonic()
        deadline = t_start + max(0.5, float(max_wait_s))

        while time.monotonic() <= deadline:
            await asyncio.sleep(poll_interval_s)
            try:
                wins = await asyncio.to_thread(self.core.list_windows)
            except Exception:
                wins = []

            old_visible = any(w.hwnd == old_hwnd and not w.minimized for w in wins)
            cand = self._find_existing_app_window(
                wins,
                app_query or win.title,
                ready_window_substr=ready_window_substr,
                entry_name=entry_name,
                launched_target=launched_target,
                allow_minimized=False,
            )
            if cand is not None and cand.hwnd != old_hwnd:
                cw = max(0, cand.rect[2] - cand.rect[0])
                ch = max(0, cand.rect[3] - cand.rect[1])
                if (not old_visible) or (cw >= 520 and ch >= 380):
                    cur_win = cand
            elif cur_win.hwnd == old_hwnd and not old_visible:
                continue

            try:
                snap_poll = await asyncio.to_thread(self.core.uia_snapshot, cur_win.hwnd, 80)
            except Exception:
                continue

            if (
                detect_human_handoff_gate(
                    window_title=snap_poll.window_title, elements=snap_poll.elements
                )
                is not None
            ):
                return cur_win

            loading_kw = detect_transition_loading(
                snap_poll.elements, window_title=snap_poll.window_title
            )
            entry_still = find_passwordless_entry_button(
                snap_poll.elements, window_title=snap_poll.window_title
            )
            if not loading_kw and entry_still is None:
                if cur_win.hwnd != old_hwnd:
                    await asyncio.sleep(0.35)
                    return cur_win
                cur_w = max(0, snap_poll.rect[2] - snap_poll.rect[0])
                cur_h = max(0, snap_poll.rect[3] - snap_poll.rect[1])
                has_real_edit = any(
                    el.role in ("Edit", "Document") and el.enabled for el in snap_poll.elements
                )
                expanded = (cur_w >= old_w + 150) or (cur_h >= old_h + 120)
                if expanded or has_real_edit or (
                    (not is_small_login_splash) and (time.monotonic() - t_start) >= 1.2
                ):
                    return cur_win

        return cur_win

    async def launch_and_watch(
        self,
        task_id: str,
        app_query: str,
        *,
        launcher_window_substr: str | None = None,
        ready_window_substr: str | None = None,
        launcher_button_keywords: Sequence[str] = LAUNCHER_PLAY_KEYWORDS,
        ready_timeout_s: float | None = None,
        poll_interval_s: float = 0.5,
        tray_wake_timeout_s: float = 3.5,
        notify_feishu: bool = True,
        receive_id: str | None = None,
        skip_catalog_launch: bool = False,
    ) -> LaunchResult:
        t0 = time.perf_counter()
        launched_target = ""

        # Resolve catalog entry (read-only) to enrich process/title metadata across Tiers 1-2
        entry = None
        if not skip_catalog_launch:
            entry = await asyncio.to_thread(self.catalog.resolve, app_query)

        # =====================================================================
        # Tier 1A: Taskbar / visible window observe & in-place SW_RESTORE (0 process relaunch)
        # =====================================================================
        existing_windows = await asyncio.to_thread(self.core.list_windows)
        existing_win = self._find_existing_app_window(
            existing_windows,
            app_query,
            ready_window_substr=ready_window_substr,
            entry_name=(entry.name if entry is not None else ""),
            launched_target=(entry.target if entry is not None else ""),
            allow_minimized=True,
        )
        if existing_win is not None:
            wait_ms = 180 if existing_win.minimized else 80
            existing_win = await self._try_click_passwordless_entry(
                task_id,
                existing_win,
                app_query=app_query,
                ready_window_substr=ready_window_substr,
                entry_name=(entry.name if entry is not None else ""),
                launched_target=(entry.target if entry is not None else ""),
                wait_settled_ms=wait_ms,
            )
            elapsed = time.perf_counter() - t0
            sent = False
            if notify_feishu and self.gateway is not None:
                try:
                    cap = await asyncio.to_thread(
                        self.core.capture_screen, existing_win.hwnd, None, "jpeg", 80
                    )
                    target_id = receive_id or self.gateway.config.feishu.owner_open_id
                    if target_id:
                        state_note = "已从任务栏原地还原" if existing_win.minimized else "已在运行并聚焦"
                        await self.gateway.send_text_async(
                            target_id,
                            f"🖥️ 「{existing_win.title}」{state_note}（耗时 {elapsed:.1f}s），当前画面如下：",
                        )
                        await self.gateway.send_image_bytes_async(target_id, cap.data)
                        sent = True
                except Exception as exc:
                    logger.warning("[AppLauncher] Failed sending restored screenshot to Feishu: %s", exc)
            return LaunchResult(
                ok=True,
                app_name=app_query,
                status="ready",
                launched_target="",
                clicked_launcher_button="",
                ready_hwnd=existing_win.hwnd,
                ready_title=existing_win.title,
                screenshot_sent=sent,
                elapsed_s=elapsed,
                detail=f"检测到「{existing_win.title}」已存在，已原地还原聚焦（未重复拉起进程）。",
                activation_tier="tier1_taskbar",
            )

        # =====================================================================
        # Tier 1B: Tray-hidden running process wake & anti-multi-instance lock
        # =====================================================================
        if not skip_catalog_launch:
            expected_procs = self._expected_process_names(
                app_query,
                launched_target=(entry.target if entry is not None else ""),
                entry_name=(entry.name if entry is not None else ""),
            )
            running_procs = await asyncio.to_thread(self._find_running_target_processes, expected_procs)
            matched_tray_profile: TrayWakeProfile | None = None
            for rp in running_procs:
                prof = TRAY_WAKE_PROFILES.get(rp)
                if prof is not None:
                    matched_tray_profile = prof
                    if prof.multi_instance_on_relaunch:
                        break

            if matched_tray_profile is not None:
                woken_win: WindowEntry | None = None
                if matched_tray_profile.wake_hotkey:
                    try:
                        async with self.scheduler.acquire_desktop_seat(f"{task_id}-t1-tray", expected_hwnd=0):
                            await asyncio.to_thread(
                                self.core.hotkey, list(matched_tray_profile.wake_hotkey), False
                            )
                    except Exception as exc:
                        logger.warning("[AppLauncher] Tray wake hotkey failed: %s", exc)

                    async with self.scheduler.acquire_bg_slot(f"{task_id}-t1-tray-watch"):
                        tray_deadline = time.monotonic() + max(0.1, float(tray_wake_timeout_s))
                        while time.monotonic() <= tray_deadline:
                            await asyncio.sleep(min(0.25, poll_interval_s))
                            cur_wins = await asyncio.to_thread(self.core.list_windows)
                            hit = self._find_existing_app_window(
                                cur_wins,
                                app_query,
                                ready_window_substr=ready_window_substr,
                                entry_name=(entry.name if entry is not None else ""),
                                launched_target=(entry.target if entry is not None else ""),
                                allow_minimized=True,
                            )
                            if hit is not None:
                                woken_win = hit
                                break

                if woken_win is not None:
                    wait_ms = 180 if woken_win.minimized else 80
                    woken_win = await self._try_click_passwordless_entry(
                        f"{task_id}-t1-tray-focus",
                        woken_win,
                        app_query=app_query,
                        ready_window_substr=ready_window_substr,
                        entry_name=(entry.name if entry is not None else ""),
                        launched_target=(entry.target if entry is not None else ""),
                        wait_settled_ms=wait_ms,
                    )
                    elapsed = time.perf_counter() - t0
                    sent = False
                    if notify_feishu and self.gateway is not None:
                        try:
                            cap = await asyncio.to_thread(
                                self.core.capture_screen, woken_win.hwnd, None, "jpeg", 80
                            )
                            target_id = receive_id or self.gateway.config.feishu.owner_open_id
                            if target_id:
                                await self.gateway.send_text_async(
                                    target_id,
                                    f"🖥️ 「{woken_win.title}」已从系统托盘唤醒（耗时 {elapsed:.1f}s），当前画面如下：",
                                )
                                await self.gateway.send_image_bytes_async(target_id, cap.data)
                                sent = True
                        except Exception as exc:
                            logger.warning("[AppLauncher] Failed sending tray-woken screenshot to Feishu: %s", exc)
                    return LaunchResult(
                        ok=True,
                        app_name=app_query,
                        status="ready",
                        launched_target="",
                        clicked_launcher_button="",
                        ready_hwnd=woken_win.hwnd,
                        ready_title=woken_win.title,
                        screenshot_sent=sent,
                        elapsed_s=elapsed,
                        detail=f"已通过托盘热键唤醒「{woken_win.title}」。",
                        activation_tier="tier1_tray",
                    )

                if matched_tray_profile.multi_instance_on_relaunch:
                    return LaunchResult(
                        ok=False,
                        app_name=app_query,
                        status="tray_locked",
                        elapsed_s=time.perf_counter() - t0,
                        detail="检测到该应用已在后台托盘运行，为防止多开顶出未登录窗口已拦截重复启动，请从右下角托盘点开。",
                        activation_tier="tier1_tray",
                    )

        # =====================================================================
        # Tier 2: AppCatalog direct local launch (or Tier 3 Start Menu single-shot fallback)
        # =====================================================================
        if not skip_catalog_launch:
            if entry is None:
                if self.allow_start_menu_fallback:
                    pre_hwnds = {w.hwnd for w in existing_windows}
                    t3_timeout = float(ready_timeout_s) if ready_timeout_s is not None else 12.0
                    t3_win = await self._fallback_launch_via_start_menu(
                        task_id,
                        app_query,
                        pre_hwnds=pre_hwnds,
                        ready_window_substr=ready_window_substr,
                        poll_timeout_s=t3_timeout,
                        poll_interval_s=poll_interval_s,
                    )
                    if t3_win is not None:
                        async with self.scheduler.acquire_desktop_seat(
                            f"{task_id}-t3-focus",
                            expected_hwnd=t3_win.hwnd,
                            wait_settled_ms=80,
                        ):
                            pass
                        elapsed = time.perf_counter() - t0
                        sent = False
                        if notify_feishu and self.gateway is not None:
                            try:
                                cap = await asyncio.to_thread(
                                    self.core.capture_screen, t3_win.hwnd, None, "jpeg", 80
                                )
                                target_id = receive_id or self.gateway.config.feishu.owner_open_id
                                if target_id:
                                    await self.gateway.send_text_async(
                                        target_id,
                                        f"🚀 已通过开始菜单打开「{t3_win.title}」（耗时 {elapsed:.1f}s），当前画面如下：",
                                    )
                                    await self.gateway.send_image_bytes_async(target_id, cap.data)
                                    sent = True
                            except Exception as exc:
                                logger.warning("[AppLauncher] Failed sending Tier 3 screenshot to Feishu: %s", exc)
                        return LaunchResult(
                            ok=True,
                            app_name=app_query,
                            status="ready",
                            launched_target="start_menu_search",
                            clicked_launcher_button="",
                            ready_hwnd=t3_win.hwnd,
                            ready_title=t3_win.title,
                            screenshot_sent=sent,
                            elapsed_s=elapsed,
                            detail=f"已通过开始菜单搜索打开「{t3_win.title}」。",
                            activation_tier="tier3_start_menu",
                        )

                return LaunchResult(
                    ok=False,
                    app_name=app_query,
                    status="not_found",
                    elapsed_s=time.perf_counter() - t0,
                    detail=f"未在桌面/开始菜单/Steam 库、系统内置应用或别名表中找到「{app_query}」。",
                )
            launched_target = entry.target
            await asyncio.to_thread(self._start_fn, entry.target)
            logger.info("[AppLauncher] Launched '%s' -> %s (%s)", entry.name, entry.target, entry.source)

        effective_timeout_s = (
            float(ready_timeout_s)
            if ready_timeout_s is not None
            else (120.0 if (launcher_window_substr or launched_target.lower().startswith("steam://")) else 25.0)
        )

        clicked_btn = ""

        # Step 1: Optional short-slice DesktopSeatLock to click launcher's "开始游戏 / 更新" button
        if launcher_window_substr:
            windows = await asyncio.to_thread(self.core.list_windows)
            launcher_win = self._find_window_matching(windows, launcher_window_substr)
            if launcher_win is not None:
                async with self.scheduler.acquire_desktop_seat(
                    task_id,
                    expected_hwnd=launcher_win.hwnd,
                    expected_title_substr=launcher_window_substr,
                ) as seat:
                    snap = seat.snapshot
                    if snap is not None:
                        target_btn = None
                        for kw in launcher_button_keywords:
                            for el in snap.elements:
                                if el.role == "Button" and el.enabled and kw.lower() in el.name.lower():
                                    target_btn = el
                                    break
                            if target_btn is not None:
                                break

                        if target_btn is not None:
                            verdict = evaluate_action(
                                {"type": "click", "target_name": target_btn.name},
                                target_element=target_btn,
                                window_title=snap.window_title,
                                elements=snap.elements,
                                action_intent=f"启动器点击{target_btn.name}",
                            )
                            if verdict.level == RiskLevel.GREEN_LIGHT:
                                cx, cy = target_btn.center
                                await asyncio.to_thread(self.core.click, cx, cy)
                                clicked_btn = target_btn.name

        # Step 2: Transition to CAP_BG background slot (ZERO DesktopSeatLock held!) to poll target window
        watch_substr = ready_window_substr or app_query
        ready_win: WindowEntry | None = None
        async with self.scheduler.acquire_bg_slot(task_id):
            deadline = time.monotonic() + effective_timeout_s
            while time.monotonic() <= deadline:
                windows = await asyncio.to_thread(self.core.list_windows)
                match = self._find_existing_app_window(
                    windows,
                    app_query,
                    ready_window_substr=ready_window_substr,
                    entry_name=(entry.name if entry is not None else ""),
                    launched_target=launched_target,
                    allow_minimized=False,
                )
                if match is not None:
                    ready_win = match
                    break
                await asyncio.sleep(poll_interval_s)

        elapsed = time.perf_counter() - t0
        if ready_win is None:
            return LaunchResult(
                ok=False,
                app_name=app_query,
                status="launched_timeout",
                launched_target=launched_target,
                clicked_launcher_button=clicked_btn,
                elapsed_s=elapsed,
                detail=f"已拉起应用，但在 {effective_timeout_s:.0f}s 内未检测到主窗口「{watch_substr}」。",
                activation_tier="tier2_direct" if launched_target else "",
            )

        # Step 2.5: If the newly ready window is a passwordless one-click login splash, enter once safely
        ready_win = await self._try_click_passwordless_entry(
            f"{task_id}-t2-ready",
            ready_win,
            app_query=app_query,
            ready_window_substr=ready_window_substr,
            entry_name=(entry.name if entry is not None else ""),
            launched_target=launched_target,
            wait_settled_ms=80,
            cold_start_recheck=True,
        )

        # Step 3: Capture ready window screenshot and push to Feishu
        sent = False
        if notify_feishu and self.gateway is not None:
            try:
                cap = await asyncio.to_thread(
                    self.core.capture_screen, ready_win.hwnd, None, "jpeg", 80
                )
                target_id = receive_id or self.gateway.config.feishu.owner_open_id
                if target_id:
                    await self.gateway.send_text_async(
                        target_id,
                        f"🎮 「{ready_win.title}」已就绪（耗时 {elapsed:.1f}s），当前画面如下：",
                    )
                    await self.gateway.send_image_bytes_async(target_id, cap.data)
                    sent = True
            except Exception as exc:
                logger.warning("[AppLauncher] Failed sending ready screenshot to Feishu: %s", exc)

        return LaunchResult(
            ok=True,
            app_name=app_query,
            status="ready",
            launched_target=launched_target,
            clicked_launcher_button=clicked_btn,
            ready_hwnd=ready_win.hwnd,
            ready_title=ready_win.title,
            screenshot_sent=sent,
            elapsed_s=elapsed,
            detail=f"主窗口「{ready_win.title}」已就绪。",
            activation_tier="tier2_direct" if launched_target else "",
        )
