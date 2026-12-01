"""Layer 2 & 3 Adapter: Local Antigravity Controller (Window UIA Paste + CAP_BG `agy` CLI).

Supports two complementary control channels:
1. Background CLI mode (`run_cli_task`): executes local `agy` CLI inside a `CAP_BG` slot
   (holds `DesktopSeatLock` for 0 ms!), streaming output and exit status cleanly.
2. Interactive Window mode (`send_to_window`): wakes an open Antigravity Electron window via
   short-slice `DesktopSeatLock`, checks compliance gates, locates the bottom prompt box via
   Layer 1 UIA, and atomically pastes text and/or reference image bytes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

import psutil

from deskpilot.core_bridge import DeskCore, UIElement, WindowEntry
from deskpilot.guardrails import detect_human_handoff_gate
from deskpilot.scheduler import ResourceLockScheduler

logger = logging.getLogger(__name__)

NEW_CHAT_BUTTON_KEYWORDS: tuple[str, ...] = (
    "新建会话",
    "+ 新建会话",
    "新建对话",
    "new conversation",
    "new chat",
)

PLAYGROUND_NAV_KEYWORDS: tuple[str, ...] = (
    "playground",
    "+ playground",
    "无项目",
    "无项目对话",
    "无工作空间",
)

_NO_WORKSPACE_DETACH_KEYWORDS: tuple[str, ...] = (
    "无工作空间",
    "无项目",
    "no workspace",
    "playground",
)


def _slugify_task(text: str, max_len: int = 24) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", (text or "task").strip()).strip("_")
    return (cleaned[:max_len] or "task")


def _get_proc_name_lower(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return (psutil.Process(pid).name() or "").strip().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return ""


@dataclass(slots=True)
class AntigravityResult:
    ok: bool
    mode: str  # "cli" | "window"
    status: str  # "completed" | "pasted" | "not_found" | "human_handoff" | "timeout" | "error"
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    target_hwnd: int = 0
    window_title: str = ""
    elapsed_s: float = 0.0
    detail: str = ""
    output_dir: str = ""


class AntigravityController:
    """Controls local Antigravity via background `agy` CLI or interactive Electron UIA."""

    def __init__(
        self,
        core: DeskCore,
        scheduler: ResourceLockScheduler,
        *,
        agy_executable: str | None = None,
        app_launcher: Any | None = None,
        tasks_output_root: Path | None = None,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self._agy_executable = agy_executable
        self.app_launcher = app_launcher
        self.tasks_output_root = Path(tasks_output_root) if tasks_output_root is not None else None

    def find_agy_cli(self) -> str | None:
        if self._agy_executable:
            return self._agy_executable
        found = shutil.which("agy")
        if found:
            return found
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            bin_dir = Path(local_app) / "Programs" / "Antigravity" / "bin"
            for name in ("agy.cmd", "agy.exe"):
                candidate = bin_dir / name
                if candidate.is_file():
                    return str(candidate)
        return None

    def find_antigravity_window(
        self,
        windows: Sequence[WindowEntry],
        title_substr: str = "Antigravity",
    ) -> WindowEntry | None:
        # Priority 1: Match by process name == "antigravity.exe" (largest main window first)
        proc_matches = [w for w in windows if _get_proc_name_lower(w.pid) == "antigravity.exe"]
        if proc_matches:
            return max(
                proc_matches,
                key=lambda w: (
                    0 if w.minimized else 1,
                    max(0, w.rect[2] - w.rect[0]) * max(0, w.rect[3] - w.rect[1]),
                ),
            )

        # Priority 2: Fallback to title substring match (compatible with sandbox mock targets)
        sub = title_substr.lower()
        title_matches = [w for w in windows if sub in w.title.lower()]
        if title_matches:
            return max(
                title_matches,
                key=lambda w: (
                    0 if w.minimized else 1,
                    max(0, w.rect[2] - w.rect[0]) * max(0, w.rect[3] - w.rect[1]),
                ),
            )
        return None

    async def run_cli_task(
        self,
        task_id: str,
        prompt: str,
        *,
        workdir: str | Path | None = None,
        cli_command: Sequence[str] | None = None,
        timeout_seconds: float = 300.0,
    ) -> AntigravityResult:
        """Run `agy` CLI in `CAP_BG` background pool (ZERO DesktopSeatLock held)."""
        t0 = time.perf_counter()
        if cli_command is not None:
            cmd = list(cli_command)
        else:
            agy = self.find_agy_cli()
            if not agy:
                return AntigravityResult(
                    ok=False,
                    mode="cli",
                    status="not_found",
                    elapsed_s=time.perf_counter() - t0,
                    detail="未在 PATH 中找到 `agy` CLI，请改用窗口 UIA 模式或检查 Antigravity CLI 安装。",
                )
            cmd = [agy, "chat", "--prompt", prompt]

        cwd = str(workdir) if workdir else None
        async with self.scheduler.acquire_bg_slot(task_id):
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                return AntigravityResult(
                    ok=False,
                    mode="cli",
                    status="timeout",
                    returncode=-1,
                    elapsed_s=time.perf_counter() - t0,
                    detail=f"Antigravity CLI 执行超过 {timeout_seconds:.0f}s 已终止。",
                )

        stdout = (out_b or b"").decode("utf-8", errors="replace").strip()
        stderr = (err_b or b"").decode("utf-8", errors="replace").strip()
        rc = int(proc.returncode or 0)
        return AntigravityResult(
            ok=(rc == 0),
            mode="cli",
            status="completed" if rc == 0 else "error",
            stdout=stdout,
            stderr=stderr,
            returncode=rc,
            elapsed_s=time.perf_counter() - t0,
            detail="CLI 后台执行完成。" if rc == 0 else f"CLI 返回非零状态码 {rc}。",
        )

    async def send_to_window(
        self,
        task_id: str,
        prompt: str,
        *,
        image_bytes: bytes | None = None,
        target_hwnd: int = 0,
        window_title_substr: str = "Antigravity",
        open_new_chat: bool = False,
        submit_after_paste: bool = False,
        projectless: bool = False,
        dedicated_output_dir: Path | None = None,
        context_files: Sequence[str | Path] = (),
        upstream_context: str = "",
    ) -> AntigravityResult:
        """Locate open Antigravity window and paste prompt/image atomically under short SeatLock."""
        t0 = time.perf_counter()

        # Allocate/bind dedicated output folder for standalone or explicitly directed tasks
        effective_prompt = prompt
        norm_ctx_files = [str(Path(p)) for p in context_files if str(p).strip()]
        if (upstream_context.strip() or norm_ctx_files) and "【前置任务上下文与本地产物文件】" not in effective_prompt:
            ctx_lines = ["【前置任务上下文与本地产物文件】"]
            if upstream_context.strip():
                ctx_lines.append(upstream_context.strip())
            if norm_ctx_files:
                ctx_lines.append("请直接读取以下本地产物文件（纯绝对路径）：")
                for fp in norm_ctx_files:
                    ctx_lines.append(f"- `{fp}`")
            effective_prompt = f"{effective_prompt}\n\n" + "\n".join(ctx_lines)

        target_out_dir: Path | None = None
        if dedicated_output_dir is not None:
            target_out_dir = Path(dedicated_output_dir)
            target_out_dir.mkdir(parents=True, exist_ok=True)
        elif (
            projectless
            and self.tasks_output_root is not None
            and "专属产出目录" not in effective_prompt
            and "DONE.json" not in effective_prompt
        ):
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            slug = _slugify_task(prompt or task_id)
            candidate = self.tasks_output_root / f"{ts}_{slug}"
            idx = 1
            while candidate.exists():
                candidate = self.tasks_output_root / f"{ts}_{slug}_{idx}"
                idx += 1
            candidate.mkdir(parents=True, exist_ok=True)
            target_out_dir = candidate

        if target_out_dir is not None and str(target_out_dir) not in effective_prompt and "专属产出目录要求" not in effective_prompt:
            effective_prompt = (
                f"{effective_prompt}\n\n"
                f"【专属产出目录要求】本任务为独立任务，请勿修改任何无关项目仓库；"
                f"凡是生成的任何代码、文档、图表或数据文件，请一律保存到专属目录：`{target_out_dir}`。"
            )
        output_dir_str = str(target_out_dir) if target_out_dir is not None else ""

        hwnd = target_hwnd
        was_minimized = False
        if hwnd == 0:
            windows = await asyncio.to_thread(self.core.list_windows)
            win = self.find_antigravity_window(windows, title_substr=window_title_substr)
            if win is None:
                if self.app_launcher is not None:
                    launch_res = await self.app_launcher.launch_and_watch(
                        f"{task_id}-wake-agy", "Antigravity", notify_feishu=False
                    )
                    if launch_res.ok and int(launch_res.ready_hwnd) != 0:
                        hwnd = int(launch_res.ready_hwnd)
                        was_minimized = False
                        await asyncio.sleep(1.0)
                    else:
                        return AntigravityResult(
                            ok=False,
                            mode="window",
                            status="not_found",
                            elapsed_s=time.perf_counter() - t0,
                            detail=launch_res.detail
                            or f"未找到运行中的 Antigravity（antigravity.exe / 标题含「{window_title_substr}」）窗口。",
                            output_dir=output_dir_str,
                        )
                else:
                    return AntigravityResult(
                        ok=False,
                        mode="window",
                        status="not_found",
                        elapsed_s=time.perf_counter() - t0,
                        detail=f"未找到运行中的 Antigravity（antigravity.exe / 标题含「{window_title_substr}」）窗口。",
                        output_dir=output_dir_str,
                    )
            else:
                hwnd = win.hwnd
                was_minimized = win.minimized

        async with self.scheduler.acquire_desktop_seat(
            task_id,
            expected_hwnd=hwnd,
            wait_settled_ms=(200 if was_minimized else 0),
        ) as seat:
            # Re-fetch with max_elements=300 so long sidebar lists don't truncate the bottom prompt box
            snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 300)
            if snap is None:
                snap = seat.snapshot
            if snap is None:
                return AntigravityResult(
                    ok=False,
                    mode="window",
                    status="error",
                    target_hwnd=hwnd,
                    elapsed_s=time.perf_counter() - t0,
                    detail="无法读取 Antigravity 窗口 UIA 快照。",
                    output_dir=output_dir_str,
                )

            handoff = detect_human_handoff_gate(window_title=snap.window_title, elements=snap.elements)
            if handoff is not None:
                return AntigravityResult(
                    ok=False,
                    mode="window",
                    status="human_handoff",
                    target_hwnd=hwnd,
                    window_title=snap.window_title,
                    elapsed_s=time.perf_counter() - t0,
                    detail=handoff.reason,
                    output_dir=output_dir_str,
                )

            # On round 1 / new chat: prefer projectless Playground entry when projectless=True
            if open_new_chat:
                win_x1, win_y1, win_x2, win_y2 = snap.rect
                win_w = max(0, win_x2 - win_x1)
                win_h = max(0, win_y2 - win_y1)
                clicked_playground = False

                if projectless:
                    pg_exact: UIElement | None = None
                    pg_fuzzy: UIElement | None = None
                    for el in snap.elements:
                        if not el.enabled:
                            continue
                        if el.role not in ("Button", "Hyperlink", "MenuItem", "ListItem", "TabItem", "TreeItem", "Text"):
                            continue
                        in_nav = (
                            win_w > 0
                            and win_h > 0
                            and (el.center[0] - win_x1) <= 0.35 * win_w
                            and (el.center[1] - win_y1) <= 0.45 * win_h
                        )
                        if not in_nav:
                            continue
                        low_name = el.name.strip().lower()
                        if not low_name:
                            continue
                        if low_name == "playground":
                            pg_exact = el
                            break
                        if pg_fuzzy is None and any(kw in low_name for kw in PLAYGROUND_NAV_KEYWORDS):
                            pg_fuzzy = el

                    pg_target = pg_exact or pg_fuzzy
                    if pg_target is not None:
                        await asyncio.to_thread(self.core.click, *pg_target.center)
                        await asyncio.sleep(0.45)
                        snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 300)
                        clicked_playground = True

                if not clicked_playground:
                    new_chat_btn: UIElement | None = None
                    for el in snap.elements:
                        if not el.enabled:
                            continue
                        role_ok = el.role in ("Button", "Hyperlink", "MenuItem", "ListItem", "TabItem") or (
                            el.role == "Text" and win_w > 0 and (el.center[0] - win_x1) <= 0.35 * win_w
                        )
                        if not role_ok:
                            continue
                        low_name = el.name.lower()
                        if any(kw in low_name for kw in NEW_CHAT_BUTTON_KEYWORDS):
                            new_chat_btn = el
                            break
                    if new_chat_btn is not None:
                        await asyncio.to_thread(self.core.click, *new_chat_btn.center)
                        await asyncio.sleep(0.4)
                        snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 300)
                        if projectless and snap is not None:
                            detach_el: UIElement | None = None
                            for el in snap.elements:
                                if not el.enabled:
                                    continue
                                if el.role not in ("Button", "Hyperlink", "MenuItem", "ListItem", "TabItem", "Text"):
                                    continue
                                low_name = el.name.strip().lower()
                                if any(kw in low_name for kw in _NO_WORKSPACE_DETACH_KEYWORDS):
                                    detach_el = el
                                    break
                            if detach_el is not None:
                                await asyncio.to_thread(self.core.click, *detach_el.center)
                                await asyncio.sleep(0.35)
                                snap = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 300)

            # Locate bottom-most enabled Edit/Document/ComboBox input box for prompt injection;
            # retry once if empty (Electron may lazily initialize Blink AX tree on first UIA query)
            inputs: list[UIElement] = [
                el for el in snap.elements if el.role in ("Edit", "Document", "ComboBox") and el.enabled
            ]
            if not inputs:
                await asyncio.sleep(0.35)
                snap_retry = await asyncio.to_thread(self.core.uia_snapshot, hwnd, 300)
                if snap_retry is not None:
                    snap = snap_retry
                    handoff = detect_human_handoff_gate(
                        window_title=snap.window_title, elements=snap.elements
                    )
                    if handoff is not None:
                        return AntigravityResult(
                            ok=False,
                            mode="window",
                            status="human_handoff",
                            target_hwnd=hwnd,
                            window_title=snap.window_title,
                            elapsed_s=time.perf_counter() - t0,
                            detail=handoff.reason,
                            output_dir=output_dir_str,
                        )
                    inputs = [
                        el for el in snap.elements if el.role in ("Edit", "Document", "ComboBox") and el.enabled
                    ]

            if not inputs:
                return AntigravityResult(
                    ok=False,
                    mode="window",
                    status="error",
                    target_hwnd=hwnd,
                    window_title=snap.window_title,
                    elapsed_s=time.perf_counter() - t0,
                    detail="未在 Antigravity 窗口中找到可用的对话输入框。",
                    output_dir=output_dir_str,
                )

            inputs.sort(key=lambda e: (e.rect[1], e.width), reverse=True)
            prompt_box = inputs[0]
            px, py = prompt_box.center
            await asyncio.to_thread(self.core.click, px, py)

            if effective_prompt:
                await asyncio.to_thread(self.core.paste_text_atomic, effective_prompt, True)
            if image_bytes:
                await asyncio.to_thread(self.core.paste_image_atomic, image_bytes, True)

            if submit_after_paste:
                await asyncio.sleep(0.15)
                await asyncio.to_thread(self.core.key, "enter", False)

            return AntigravityResult(
                ok=True,
                mode="window",
                status="completed" if submit_after_paste else "pasted",
                target_hwnd=hwnd,
                window_title=snap.window_title,
                elapsed_s=time.perf_counter() - t0,
                detail=(
                    f"已向 Antigravity 窗口「{snap.window_title}」注入指令"
                    + ("并提交。" if submit_after_paste else "草稿。")
                ),
                output_dir=output_dir_str,
            )

    async def delegate_blackboard_job(
        self,
        task_id: str,
        brief_path: Path,
        round_idx: int,
        *,
        revision_path: Path | None = None,
        mode: str = "auto",
        target_hwnd: int = 0,
        window_title_substr: str = "Antigravity",
        workdir: Path | None = None,
        worker_fn: Callable[[Path, int, Path | None], Awaitable[Any]] | None = None,
        timeout_seconds: float = 300.0,
        projectless: bool = True,
    ) -> AntigravityResult:
        """Delegate a Phase 4 blackboard task brief (and optional revision note) to Antigravity.

        Supports:
        - Pluggable `worker_fn` under `CAP_BG` (for deterministic sandbox integration tests);
        - Background `agy` CLI under `CAP_BG` (0 ms DesktopSeatLock);
        - Interactive Antigravity window new-chat UIA injection (short SeatLock paste + submit, then immediate release).
        """
        t0 = time.perf_counter()
        deliverables_dir = brief_path.parent / "deliverables"
        done_path = brief_path.parent / "DONE.json"
        if worker_fn is not None:
            async with self.scheduler.acquire_bg_slot(f"{task_id}-delegate"):
                await worker_fn(brief_path, round_idx, revision_path)
            return AntigravityResult(
                ok=True,
                mode="cli",
                status="completed",
                elapsed_s=time.perf_counter() - t0,
                detail=f"第 {round_idx} 轮黑板任务已通过后台 worker 派发完成。",
                output_dir=str(deliverables_dir),
            )

        # Collect all multi-page screenshots (page_*.jpg) from sibling inbox/ so Antigravity reads them directly
        page_imgs: list[Path] = []
        inbox_dir = brief_path.parent.parent / "inbox"
        if inbox_dir.is_dir():
            page_imgs = sorted(p for p in inbox_dir.glob("page_*.jpg") if p.is_file())
        pages_hint = ""
        if page_imgs:
            pages_hint = " 原始分页截图路径：" + "、".join(str(p) for p in page_imgs) + "。"

        isolation_prefix = "这是一个独立的无项目任务（请勿读取或修改任何无关代码仓库，仅读写指定任务目录）。"
        if revision_path is not None:
            prompt = (
                f"{isolation_prefix}"
                f"请阅读任务书 `{brief_path}` 与第 {round_idx - 1} 轮用户返修意见 `{revision_path}`，"
                f"{pages_hint}"
                f"按意见修改并保存成果至 `{deliverables_dir}`，完成后写出 `{done_path}`（round={round_idx}）。"
            )
        else:
            prompt = (
                f"{isolation_prefix}"
                f"请阅读任务书 `{brief_path}` 并分析 inbox/ 中的原始资料与截图，"
                f"{pages_hint}"
                f"完成后将全部成品写入 `{deliverables_dir}` 并写出 `{done_path}`（round={round_idx}）。"
            )

        selected_mode = mode.lower()
        if selected_mode == "auto":
            selected_mode = "cli" if self.find_agy_cli() else "window"

        if selected_mode == "cli":
            return await self.run_cli_task(
                task_id,
                prompt,
                workdir=workdir or brief_path.parent,
                timeout_seconds=timeout_seconds,
            )

        # Window mode: round 1 opens a fresh projectless Playground conversation;
        # round 2+ stays in the same conversation for iterative refinement.
        return await self.send_to_window(
            task_id,
            prompt,
            target_hwnd=target_hwnd,
            window_title_substr=window_title_substr,
            open_new_chat=(round_idx == 1),
            submit_after_paste=True,
            projectless=projectless,
        )
