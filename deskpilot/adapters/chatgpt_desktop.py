"""Layer 2 & 3 Adapter: Windows Native ChatGPT Desktop Controller (`chatgpt.exe`).

Controls the locally installed ChatGPT Windows Desktop app (`chatgpt.exe`, Store/MSIX
package family `OpenAI.Codex_*!App` / `OpenAI.ChatGPT*!App`) using the same clean,
short-slice `DesktopSeatLock` + Layer 1 UIA (300 elements) + atomic clipboard paste
discipline as `AntigravityController`.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import psutil

from deskpilot.core_bridge import DeskCore, UIElement, WindowEntry
from deskpilot.guardrails import detect_human_handoff_gate
from deskpilot.scheduler import ResourceLockScheduler

logger = logging.getLogger(__name__)

CHATGPT_DESKTOP_PROCESSES: frozenset[str] = frozenset({"chatgpt.exe"})
_BROWSER_PROCESSES: frozenset[str] = frozenset({"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe"})

NEW_CHAT_BUTTON_KEYWORDS: tuple[str, ...] = (
    "新聊天",
    "新建聊天",
    "新建会话",
    "新建对话",
    "new chat",
    "new conversation",
)


def _get_proc_name_lower(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return (psutil.Process(pid).name() or "").strip().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return ""


def discover_chatgpt_aumid() -> str:
    """Probe installed Windows Store/MSIX AppID for ChatGPT Desktop (e.g. `OpenAI.Codex_*!App`)."""
    cmd = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$a = Get-StartApps | Where-Object { $_.AppID -like 'OpenAI.Codex_*' -or $_.AppID -like 'OpenAI.ChatGPT*' -or $_.Name -eq 'ChatGPT' } | Select-Object -First 1; "
        "if ($a) { Write-Output $a.AppID }"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception as exc:
        logger.debug("[ChatGPTDesktop] discover_chatgpt_aumid failed: %s", exc)
    return ""


def _default_launch_aumid(aumid: str) -> None:
    target = f"shell:AppsFolder\\{aumid}"
    subprocess.Popen(
        ["explorer.exe", target],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@dataclass(slots=True)
class ChatGPTDesktopResult:
    ok: bool
    status: str  # "completed" | "pasted" | "not_found" | "human_handoff" | "error"
    target_hwnd: int = 0
    window_title: str = ""
    elapsed_s: float = 0.0
    detail: str = ""
    output_dir: str = ""


class ChatGPTDesktopController:
    """Controls the Windows native ChatGPT Desktop app (`chatgpt.exe`) via short-slice UIA."""

    def __init__(
        self,
        core: DeskCore,
        scheduler: ResourceLockScheduler,
        *,
        app_launcher: Any | None = None,
        launch_fn: Callable[[str], None] | None = None,
        aumid_resolver: Callable[[], str] | None = None,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self.app_launcher = app_launcher
        self._launch_fn = launch_fn
        self._aumid_resolver = aumid_resolver or discover_chatgpt_aumid

    def find_chatgpt_window(
        self,
        windows: Sequence[WindowEntry],
        title_substr: str = "ChatGPT",
    ) -> WindowEntry | None:
        # Priority 1: Match exact process name `chatgpt.exe` (non-minimized largest window first)
        proc_matches = [w for w in windows if _get_proc_name_lower(w.pid) in CHATGPT_DESKTOP_PROCESSES]
        if proc_matches:
            return max(
                proc_matches,
                key=lambda w: (
                    0 if w.minimized else 1,
                    max(0, w.rect[2] - w.rect[0]) * max(0, w.rect[3] - w.rect[1]),
                ),
            )

        # Priority 2: Title fallback strictly excluding web browser windows (msedge/chrome/firefox)
        sub = title_substr.lower()
        title_matches = [
            w
            for w in windows
            if sub in w.title.lower() and _get_proc_name_lower(w.pid) not in _BROWSER_PROCESSES
        ]
        if title_matches:
            return max(
                title_matches,
                key=lambda w: (
                    0 if w.minimized else 1,
                    max(0, w.rect[2] - w.rect[0]) * max(0, w.rect[3] - w.rect[1]),
                ),
            )
        return None

    @staticmethod
    def _find_new_chat_button(elements: Sequence[UIElement]) -> UIElement | None:
        for el in elements:
            if not el.enabled:
                continue
            if el.role not in ("Button", "MenuItem", "Hyperlink", "ListItem", "Text"):
                continue
            low = el.name.strip().lower()
            if not low:
                continue
            if any(kw in low for kw in NEW_CHAT_BUTTON_KEYWORDS):
                return el
        return None

    @staticmethod
    def _find_prompt_box(elements: Sequence[UIElement]) -> UIElement | None:
        candidates = [
            el
            for el in elements
            if el.enabled and el.role in ("Edit", "Document") and el.width >= 80 and el.height >= 20
        ]
        if not candidates:
            return None
        # Prefer bottommost wide input box
        return max(candidates, key=lambda el: (el.rect[1], el.width * el.height))

    async def _wake_or_launch_window(self, task_id: str, title_substr: str = "ChatGPT") -> tuple[int, bool, str]:
        windows = await asyncio.to_thread(self.core.list_windows)
        win = self.find_chatgpt_window(windows, title_substr=title_substr)
        if win is not None:
            return (win.hwnd, win.minimized, "")

        # Try injected launch_fn or MSIX AUMID shell:AppsFolder launch first
        aumid = await asyncio.to_thread(self._aumid_resolver)
        launched = False
        if self._launch_fn is not None:
            try:
                await asyncio.to_thread(self._launch_fn, aumid or "OpenAI.Codex!App")
                launched = True
            except Exception as exc:
                return (0, False, f"启动 ChatGPT 桌面端失败：{exc}")
        elif aumid:
            try:
                await asyncio.to_thread(_default_launch_aumid, aumid)
                launched = True
            except Exception as exc:
                logger.warning("[ChatGPTDesktop] shell:AppsFolder launch failed: %s", exc)

        if not launched and self.app_launcher is not None:
            lres = await self.app_launcher.launch_and_watch(
                f"{task_id}-wake-chatgpt", "ChatGPT", notify_feishu=False
            )
            if lres.ok and int(lres.ready_hwnd) != 0:
                return (int(lres.ready_hwnd), False, "")
            return (0, False, lres.detail or "未能唤醒 ChatGPT Windows 桌面端（chatgpt.exe）。")

        if launched:
            async with self.scheduler.acquire_bg_slot(f"{task_id}-chatgpt-watch"):
                deadline = time.monotonic() + 8.0
                while time.monotonic() <= deadline:
                    cur_wins = await asyncio.to_thread(self.core.list_windows)
                    found = self.find_chatgpt_window(cur_wins, title_substr=title_substr)
                    if found is not None:
                        return (found.hwnd, found.minimized, "")
                    await asyncio.sleep(0.25)

        return (0, False, "未找到运行中的 ChatGPT Windows 桌面端（chatgpt.exe）窗口。")

    async def send_to_window(
        self,
        task_id: str,
        prompt: str,
        *,
        image_bytes: bytes | None = None,
        open_new_chat: bool = True,
        submit_after_paste: bool = True,
        context_files: Sequence[str | Path] = (),
        upstream_context: str = "",
        target_hwnd: int = 0,
        window_title_substr: str = "ChatGPT",
    ) -> ChatGPTDesktopResult:
        """Send prompt and optional image/files to Windows native ChatGPT Desktop under short SeatLock."""
        t0 = time.perf_counter()

        effective_prompt = (prompt or "").strip()
        norm_ctx_files = [str(Path(p)) for p in context_files if str(p).strip()]
        if (upstream_context.strip() or norm_ctx_files) and "【前置任务上下文与本地产物文件】" not in effective_prompt:
            ctx_lines = ["【前置任务上下文与本地产物文件】"]
            if upstream_context.strip():
                ctx_lines.append(upstream_context.strip())
            if norm_ctx_files:
                ctx_lines.append("本地产物文件（纯绝对路径）：")
                for fp in norm_ctx_files:
                    ctx_lines.append(f"- `{fp}`")
            effective_prompt = f"{effective_prompt}\n\n" + "\n".join(ctx_lines)

        hwnd = int(target_hwnd)
        was_minimized = False
        if hwnd == 0:
            hwnd, was_minimized, err = await self._wake_or_launch_window(
                task_id, title_substr=window_title_substr
            )
            if hwnd == 0:
                return ChatGPTDesktopResult(
                    ok=False,
                    status="not_found",
                    elapsed_s=time.perf_counter() - t0,
                    detail=err,
                )

        async with self.scheduler.acquire_desktop_seat(
            task_id,
            expected_hwnd=hwnd,
            wait_settled_ms=(200 if was_minimized else 0),
            uia_max_elements=300,
        ) as seat:
            snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 300)
            if snap is None:
                snap = seat.snapshot
            if snap is None:
                return ChatGPTDesktopResult(
                    ok=False,
                    status="error",
                    target_hwnd=hwnd,
                    elapsed_s=time.perf_counter() - t0,
                    detail="无法读取 ChatGPT 桌面端 UIA 快照。",
                )

            # Compliance hard-stop FIRST (0 clicks on login/QR/CAPTCHA!)
            handoff = detect_human_handoff_gate(window_title=snap.window_title, elements=snap.elements)
            if handoff is not None:
                return ChatGPTDesktopResult(
                    ok=False,
                    status="human_handoff",
                    target_hwnd=hwnd,
                    window_title=snap.window_title,
                    elapsed_s=time.perf_counter() - t0,
                    detail=handoff.reason,
                )

            # Start a fresh chat if requested
            if open_new_chat:
                new_btn = self._find_new_chat_button(snap.elements)
                if new_btn is not None:
                    await asyncio.to_thread(self.core.click, *new_btn.center)
                else:
                    await asyncio.to_thread(self.core.hotkey, ["ctrl", "shift", "o"], False)
                await asyncio.sleep(0.2)
                snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 300)
                handoff2 = detect_human_handoff_gate(window_title=snap.window_title, elements=snap.elements)
                if handoff2 is not None:
                    return ChatGPTDesktopResult(
                        ok=False,
                        status="human_handoff",
                        target_hwnd=hwnd,
                        window_title=snap.window_title,
                        elapsed_s=time.perf_counter() - t0,
                        detail=handoff2.reason,
                    )

            prompt_box = self._find_prompt_box(snap.elements)
            if prompt_box is not None:
                await asyncio.to_thread(self.core.click, *prompt_box.center)
            else:
                # Fallback: click bottom-center input area of the ChatGPT window
                x1, y1, x2, y2 = snap.rect
                if x2 > x1 and y2 > y1:
                    await asyncio.to_thread(self.core.click, (x1 + x2) // 2, y1 + int((y2 - y1) * 0.88))

            if image_bytes:
                await asyncio.to_thread(self.core.paste_image_atomic, image_bytes, True)
                await asyncio.sleep(0.12)

            existing_files = [p for p in norm_ctx_files if Path(p).is_file()]
            if existing_files and not image_bytes:
                try:
                    await asyncio.to_thread(self.core.paste_files_atomic, existing_files, True)
                    await asyncio.sleep(0.12)
                except Exception as exc:
                    logger.debug("[ChatGPTDesktop] paste_files_atomic skipped: %s", exc)

            if effective_prompt:
                await asyncio.to_thread(self.core.paste_text_atomic, effective_prompt, True)
                await asyncio.sleep(0.08)

            if submit_after_paste:
                await asyncio.to_thread(self.core.key, "enter", False)

            title = snap.window_title

        return ChatGPTDesktopResult(
            ok=True,
            status="completed" if submit_after_paste else "pasted",
            target_hwnd=hwnd,
            window_title=title,
            elapsed_s=time.perf_counter() - t0,
            detail=(
                f"已通过 ChatGPT Windows 桌面端（{title}）发送任务指令。"
                if submit_after_paste
                else f"已将指令原子粘贴至 ChatGPT Windows 桌面端（{title}）。"
            ),
        )

    async def delegate_blackboard_job(
        self,
        task_id: str,
        brief_path: Path,
        round_idx: int,
        *,
        revision_path: Path | None = None,
        target_hwnd: int = 0,
    ) -> ChatGPTDesktopResult:
        """Delegate a BlackboardPipeline round to Windows native ChatGPT Desktop."""
        brief_abs = Path(brief_path).resolve()
        ws_dir = brief_abs.parent
        deliverables_dir = ws_dir / "deliverables"
        done_path = ws_dir / "DONE.json"
        inbox_dir = ws_dir.parent / "inbox"
        page_files = sorted(inbox_dir.glob("page_*.jpg")) if inbox_dir.is_dir() else []

        lines = [
            f"请阅读任务书并完成第 {round_idx} 轮产出（纯绝对路径）：",
            f"- 任务书：`{brief_abs}`",
            f"- 成果输出目录：`{deliverables_dir}`",
            f"- 完成信号文件：`{done_path}`（写入 round={round_idx}, status='done', summary, files）",
        ]
        if revision_path is not None:
            lines.append(f"- 本轮修改意见：`{Path(revision_path).resolve()}`")
        if page_files:
            lines.append("- 采集页面截图：" + "、".join(f"`{p}`" for p in page_files[:6]))

        return await self.send_to_window(
            task_id,
            "\n".join(lines),
            open_new_chat=(round_idx == 1),
            submit_after_paste=True,
            context_files=page_files[:6],
            target_hwnd=target_hwnd,
        )
