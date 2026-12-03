"""Pure local Windows application catalog (shortcuts, Steam manifests, builtins, running processes).

Zero login/splash/dialog state machines: resolves a user app query into a local target path or URI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

import psutil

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
    "chatgpt": ("chatgpt",),
    "steam": ("steam",),
    "deskpilot": ("deskpilot",),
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
    "chatgpt": ("chatgpt.exe",),
    "deskpilot": ("deskpilot.exe",),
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

_HELPER_PROC_TOKENS: tuple[str, ...] = ("reporter", "crash", "updater", "helper", "service", "daemon")


@dataclass(slots=True)
class AppEntry:
    name: str
    target: str
    source: str


def _parse_steam_library_paths(vdf_path: Path) -> list[Path]:
    libs: list[Path] = []
    if not vdf_path.is_file():
        return libs
    try:
        text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return libs
    for m in re.finditer(r'"path"\s+"([^"]+)"', text):
        p = Path(m.group(1).replace("\\\\", "\\")) / "steamapps"
        if p.is_dir():
            libs.append(p)
    return libs


def _scan_steam_manifests(extra_roots: Sequence[Path] = ()) -> list[AppEntry]:
    entries: list[AppEntry] = []
    candidate_roots: set[Path] = set()
    defaults = [
        Path(r"C:\Program Files (x86)\Steam\steamapps"),
        Path(r"C:\Program Files\Steam\steamapps"),
        Path(r"D:\Steam\steamapps"),
        Path(r"D:\SteamLibrary\steamapps"),
        Path(r"E:\Steam\steamapps"),
        Path(r"E:\SteamLibrary\steamapps"),
    ]
    for root in [*defaults, *extra_roots]:
        if root.is_dir():
            candidate_roots.add(root)
            for lib in _parse_steam_library_paths(root / "libraryfolders.vdf"):
                candidate_roots.add(lib)

    seen_ids: set[str] = set()
    for steamapps in candidate_roots:
        try:
            for acf in steamapps.glob("appmanifest_*.acf"):
                text = acf.read_text(encoding="utf-8", errors="ignore")
                m_id = re.search(r'"appid"\s+"(\d+)"', text)
                m_name = re.search(r'"name"\s+"([^"]+)"', text)
                if m_id and m_name and m_id.group(1) not in seen_ids:
                    appid = m_id.group(1)
                    seen_ids.add(appid)
                    entries.append(
                        AppEntry(name=m_name.group(1).strip(), target=f"steam://rungameid/{appid}", source="steam")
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
                if key not in seen:
                    seen.add(key)
                    entries.append(AppEntry(name=lnk.stem, target=str(lnk), source="shortcut"))
        except OSError:
            continue
    return entries


def _scan_start_apps() -> list[AppEntry]:
    """Discover Windows Store / MSIX / Start-Menu apps once via silent PowerShell `Get-StartApps`."""
    entries: list[AppEntry] = []
    if os.name != "nt":
        return entries
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress"
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=flags,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return entries
        parsed = json.loads(proc.stdout.strip())
    except Exception:
        return entries

    items = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("Name") or "").strip()
        app_id = str(it.get("AppID") or "").strip()
        if not name or not app_id:
            continue
        key = app_id.lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append(AppEntry(name=name, target=f"shell:AppsFolder\\{app_id}", source="uwp_msix"))
    return entries


def launch_target_nonblocking(target: str) -> None:
    raw = (target or "").strip()
    if raw.lower().startswith("shell:appsfolder\\"):
        subprocess.Popen(
            ["explorer.exe", raw],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return
    p = Path(raw)
    if p.suffix.lower() == ".exe" and p.is_file():
        subprocess.Popen(
            [str(p)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    elif hasattr(os, "startfile"):
        os.startfile(raw)  # type: ignore[attr-defined]
    else:
        subprocess.Popen([raw])


class AppCatalog:
    """Discovers locally installed shortcuts, Steam games, MSIX/Store apps, builtins, and custom aliases."""

    def __init__(
        self,
        custom_aliases: dict[str, str] | None = None,
        *,
        extra_shortcut_dirs: Sequence[Path] = (),
        extra_steamapps_dirs: Sequence[Path] = (),
        start_apps_fn: Callable[[], list[AppEntry]] | None = None,
    ) -> None:
        self._custom_aliases = {k.strip().lower(): v.strip() for k, v in (custom_aliases or {}).items()}
        self._extra_shortcut_dirs = list(extra_shortcut_dirs)
        self._extra_steamapps_dirs = list(extra_steamapps_dirs)
        self._start_apps_fn = start_apps_fn or _scan_start_apps
        self._entries: list[AppEntry] | None = None

    def refresh(self) -> list[AppEntry]:
        self._entries = (
            _scan_windows_shortcuts(self._extra_shortcut_dirs)
            + _scan_steam_manifests(self._extra_steamapps_dirs)
            + self._start_apps_fn()
        )
        return self._entries

    def entries(self) -> list[AppEntry]:
        return self.refresh() if self._entries is None else self._entries

    def resolve_keywords(self, query: str) -> list[str]:
        q_low = (query or "").strip().lower()
        if not q_low:
            return []
        kws: list[str] = [q_low]
        for alias, targets in DEFAULT_ALIASES.items():
            if alias in q_low or q_low in alias:
                for t in targets:
                    if t not in kws:
                        kws.append(t)
        return kws

    def resolve_process_names(self, query: str) -> tuple[str, ...]:
        q_low = (query or "").strip().lower()
        found: list[str] = []
        for alias, pnames in APP_PROCESS_NAMES.items():
            if alias in q_low:
                for pn in pnames:
                    if pn not in found:
                        found.append(pn)
        return tuple(found)

    def resolve(self, query: str) -> AppEntry | None:
        q = (query or "").strip()
        if not q:
            return None
        q_low = q.lower()

        if q_low.startswith("steam://") or Path(q).is_file():
            return AppEntry(name=Path(q).stem or q, target=q, source="direct")

        keywords = self.resolve_keywords(q)
        for alias, mapped in self._custom_aliases.items():
            if alias in q_low or q_low in alias:
                if Path(mapped).is_file() or mapped.lower().startswith("steam://"):
                    return AppEntry(name=alias, target=mapped, source="alias")
                keywords.insert(0, mapped.lower())

        all_entries = self.entries()
        for kw in keywords:
            for e in all_entries:
                if e.name.lower() == kw:
                    return e
        for kw in keywords:
            for e in all_entries:
                if kw in e.name.lower():
                    return e

        for alias, exe_name in BUILTIN_SYSTEM_APPS.items():
            if alias in q_low:
                return AppEntry(name=alias, target=shutil.which(exe_name) or exe_name, source="builtin")

        target_procs = self.resolve_process_names(q)
        if target_procs:
            for proc in psutil.process_iter(["name", "exe"]):
                try:
                    pname = (proc.info.get("name") or "").strip().lower()
                    if pname in target_procs and not any(tok in pname for tok in _HELPER_PROC_TOKENS):
                        exe = (proc.info.get("exe") or "").strip()
                        if exe and Path(exe).is_file():
                            return AppEntry(name=q, target=exe, source="running_process")
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                    continue
            for pn in target_procs:
                for raw in COMMON_APP_INSTALL_PATHS.get(pn, ()):
                    cand = os.path.expandvars(raw)
                    if Path(cand).is_file():
                        return AppEntry(name=q, target=cand, source="common_path")
                hit = shutil.which(pn)
                if hit:
                    return AppEntry(name=q, target=hit, source="path")

        which_q = shutil.which(q)
        if which_q:
            return AppEntry(name=Path(which_q).stem, target=which_q, source="path")
        return None
