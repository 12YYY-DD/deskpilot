"""Layers 3 & 4: Zero-Business-Hook General Domain Executors (`system` & `web`).

Design principles:
- NEVER hardcode per-feature business hooks or per-site scripts.
- Expose small, well-bounded, guardrail-protected general primitives:
  1. `SystemDomainExecutor` (`domain == "system"`):
     - `set_volume`        : Native Win32 CoreAudio scalar/delta/mute primitive.
     - `powershell`        : Guardrail-audited PowerShell execution under `CAP_BG` (0 ms seat lock);
                             RED_LIGHT commands (shutdown/restart/delete/kill/format) MUST get
                             owner Feishu card approval before running.
     - `open_ms_settings`  : Launch `ms-settings:*` URI, lock `SystemSettings.exe`, optionally drive UIA.
     - `open_quick_settings`: Open Win+A Quick Settings flyout and drive UIA / `set_slider`.
  2. `WebEdgeExecutor` (`domain == "web"`):
     - Strictly binds `Microsoft Edge` (`msedge.exe`) via explicit executable/URI launch and
       `allowed_processes=("msedge.exe",)` process whitelist (0 mis-clicks on unrelated apps).
     - Snapshots `Downloads` before execution; detects `.crdownload`/`.part`/`.tmp` or newly landed
       files and waits inside `CAP_BG` (0 ms seat lock) before archiving into `outputs/deliverables/`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence
from urllib.parse import quote_plus

from deskpilot.core_bridge import DeskCore
from deskpilot.gateway_feishu import FeishuGateway
from deskpilot.guardrails import RiskLevel, evaluate_action
from deskpilot.llm_deepseek import DeepSeekClient, _flash_thinking_kwargs, extract_json_object
from deskpilot.scheduler import ResourceLockScheduler
from deskpilot.stage_runner import (
    ShellApprovalRequest,
    StageRunner,
    _resolve_target_window,
    run_approved_shell,
    run_powershell_utf8,
)

logger = logging.getLogger(__name__)

PARTIAL_DOWNLOAD_SUFFIXES = frozenset({".crdownload", ".part", ".tmp", ".download"})

SYSTEM_PRIMITIVE_PLANNER_PROMPT = (
    "你是 DeskPilot 系统域通用执行规划器。根据用户的 Windows 系统级目标，自主选择最简洁的通用底层原语，输出严格 JSON。\n"
    "可用原语（每次返回 1 步，最多 4 步）：\n"
    "1. {\"done\":false,\"primitive\":\"set_volume\",\"level\":0..100,\"delta\":-100..100,\"mute\":false,\"summary\":\"...\"}\n"
    "   （level/delta/mute 均可选，按需传入；执行后会自动返回真实前后读数 volume: before% -> after%）\n"
    "2. {\"done\":false,\"primitive\":\"powershell\",\"command\":\"...\",\"summary\":\"...\"}\n"
    "   （通用 PowerShell 命令，例如用 WmiMonitorBrightness / WmiMonitorBrightnessMethods 调屏幕亮度、查硬件/网络、切深浅色主题、powercfg 等；严禁使用交互式阻塞命令）\n"
    "3. {\"done\":false,\"primitive\":\"open_ms_settings\",\"uri\":\"ms-settings:...\",\"ui_goal\":\"可选的设置页面内操作目标\",\"summary\":\"...\"}\n"
    "4. {\"done\":false,\"primitive\":\"open_quick_settings\",\"ui_goal\":\"在任务栏快捷设置面板中完成的操作目标\",\"summary\":\"...\"}\n"
    "5. {\"done\":true,\"summary\":\"已完成说明\"}\n"
    "通用查改验与还原准则：\n"
    "- 音量/静音优先用 set_volume；可单行无弹窗完成的系统查询或亮度/电源/主题调节优先用 powershell；需要图形开关/滑块时用 open_ms_settings 或 open_quick_settings。\n"
    "- 通过 powershell 修改任何系统状态（如亮度、电源、主题等）时，必须在同一条命令中先读取原值、执行修改、再读取新值并打印 before -> after（如 `brightness: 100 -> 60`），确认改变后再返回 done: true。\n"
    "- 遇到「调回来 / 恢复刚才 / 撤销刚才」时，直接查阅前置上下文中的最近对话历史原值（如 `volume: 42% -> 5%`、`brightness: 100 -> 60`），逐项原路设回并核验，严禁嘴上假汇报而不实际执行修改原语！仅输出合法 JSON。"
)

_URL_IN_TEXT_RE = re.compile(r"(https?://[^\s，,。；;\"'<>]+)", re.IGNORECASE)
_VOLUME_NUM_RE = re.compile(r"(?:音量|声音)[^0-9]{0,6}(\d{1,3})")


@dataclass(slots=True)
class DomainExecResult:
    ok: bool
    domain: str
    status: str  # "completed" | "cancelled" | "human_handoff" | "error"
    summary: str = ""
    detail: str = ""
    window_title: str = ""
    resolved_hwnd: int = 0
    files: list[Path] = field(default_factory=list)
    extracted_texts: list[str] = field(default_factory=list)
    primitive_used: str = ""
    stdout: str = ""


def _default_start_uri(uri: str) -> None:
    if hasattr(os, "startfile"):
        os.startfile(uri)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["cmd", "/c", "start", "", uri])


def _default_run_powershell(command: str, timeout_s: float = 10.0) -> tuple[int, str, str]:
    return run_powershell_utf8(command, timeout_s=timeout_s)


def _find_edge_executable() -> str | None:
    found = shutil.which("msedge") or shutil.which("msedge.exe")
    if found:
        return found
    for cand in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(cand).is_file():
            return cand
    return None


def _default_open_in_edge(url: str, *, new_window: bool = False) -> None:
    edge_exe = _find_edge_executable()
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if edge_exe:
        subprocess.Popen(
            [edge_exe, *(["--new-window"] if new_window else []), url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        return
    if new_window:
        raise RuntimeError("找不到 msedge.exe，无法为委派创建独立窗口。")
    edge_uri = url if url.lower().startswith("microsoft-edge:") else f"microsoft-edge:{url}"
    _default_start_uri(edge_uri)


def _offline_volume_fallback_plan(goal: str) -> dict[str, Any] | None:
    """Minimal offline numeric volume fallback when no LLM/planner is configured."""
    low = (goal or "").lower()
    if "取消静音" in low or "解除静音" in low:
        return {"done": False, "primitive": "set_volume", "mute": False, "summary": "取消系统静音"}
    if "静音" in low:
        return {"done": False, "primitive": "set_volume", "mute": True, "summary": "开启系统静音"}
    m = _VOLUME_NUM_RE.search(goal or "")
    if m:
        lvl = max(0, min(100, int(m.group(1))))
        return {"done": False, "primitive": "set_volume", "level": lvl, "summary": f"将系统音量调整为 {lvl}%"}
    return None


class SystemDomainExecutor:
    """General `domain == 'system'` executor powered by 4 guardrail-protected primitives."""

    def __init__(
        self,
        core: DeskCore,
        scheduler: ResourceLockScheduler,
        llm: DeepSeekClient | None,
        stage_runner: StageRunner,
        *,
        gateway: FeishuGateway | None = None,
        planner_fn: Callable[[str, list[dict[str, str]]], Awaitable[dict[str, Any]]] | None = None,
        start_uri_fn: Callable[[str], None] | None = None,
        ps_runner_fn: Callable[[str, float], tuple[int, str, str]] | None = None,
        max_steps: int = 4,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self.llm = llm
        self.stage_runner = stage_runner
        self.gateway = gateway
        self._planner_fn = planner_fn
        self._start_uri_fn = start_uri_fn or _default_start_uri
        self._ps_runner_fn = ps_runner_fn or _default_run_powershell
        self.max_steps = max(1, min(int(max_steps), 6))

    @staticmethod
    def _attach_factual_traces(summary: str, history: Sequence[dict[str, str]]) -> str:
        """Preserve real before->after traces from set_volume / powershell in returned detail for ConversationHistory."""
        traces: list[str] = []
        for h in history:
            out = str(h.get("output") or h.get("stdout") or "").strip()
            if out and out not in summary and out not in traces:
                traces.append(out[:160])
        if not traces:
            return summary
        return f"{summary}（{'; '.join(traces)}）"

    async def _plan_next_primitive(
        self,
        goal: str,
        history: list[dict[str, str]],
        upstream_context: str = "",
    ) -> dict[str, Any]:
        if self._planner_fn is not None:
            return await self._planner_fn(goal, list(history))

        if self.llm is None:
            if not history:
                fb = _offline_volume_fallback_plan(goal)
                if fb is not None:
                    return fb
            return {"done": True, "summary": "离线模式已完成。"}

        client = self.llm._get_client()
        model = self.llm.config.chat_model
        user_lines = [f"系统目标：{goal}"]
        if upstream_context:
            user_lines.append(f"前置上下文：\n{upstream_context}")
        if history:
            user_lines.append("已执行历史：" + json.dumps(history, ensure_ascii=False))
        for token_budget in (512, 2048):
            resp = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": SYSTEM_PRIMITIVE_PLANNER_PROMPT},
                    {"role": "user", "content": "\n".join(user_lines)},
                ],
                temperature=0.0,
                max_tokens=token_budget,
                response_format={"type": "json_object"},
                **_flash_thinking_kwargs(model),
            )
            choice = resp.choices[0] if resp.choices else None
            raw_text = str(getattr(getattr(choice, "message", None), "content", "") or "")
            plan = extract_json_object(raw_text)
            primitive = str(plan.get("primitive") or "").strip().lower()
            if primitive in ("set_volume", "powershell", "open_ms_settings", "open_quick_settings"):
                return plan
            if plan.get("done") is True and not primitive:
                return plan
            logger.warning(
                "[SystemDomainExecutor] Planner returned no usable action (finish_reason=%s, content_chars=%d, max_tokens=%d).",
                getattr(choice, "finish_reason", None), len(raw_text), token_budget,
            )
            user_lines.append("请重新输出单步 JSON，只包含可用原语与参数，或在确已完成时返回 done=true。")
        return {}

    async def execute(
        self,
        task_id: str,
        goal: str,
        *,
        upstream_context: str = "",
        receive_id: str | None = None,
        approval_timeout_s: float = 300.0,
    ) -> DomainExecResult:
        history: list[dict[str, str]] = []
        last_primitive = ""
        last_stdout = ""
        last_summary = ""
        last_hwnd = 0
        last_title = ""

        for step_idx in range(1, self.max_steps + 1):
            plan = await self._plan_next_primitive(goal, history, upstream_context=upstream_context)
            if not plan:
                if history:
                    return DomainExecResult(
                        ok=True,
                        domain="system",
                        status="completed",
                        summary=last_summary or goal,
                        detail=last_summary or "系统操作已执行。",
                        window_title=last_title,
                        resolved_hwnd=last_hwnd,
                        primitive_used=last_primitive,
                        stdout=last_stdout,
                    )
                return DomainExecResult(
                    ok=False,
                    domain="system",
                    status="error",
                    summary=goal,
                    detail="系统域规划器未能生成有效原语指令。",
                )

            if bool(plan.get("done", False)) and not plan.get("primitive"):
                final_sum = self._attach_factual_traces(
                    str(plan.get("summary") or last_summary or "系统任务已完成。"), history
                )
                return DomainExecResult(
                    ok=True,
                    domain="system",
                    status="completed",
                    summary=final_sum,
                    detail=final_sum,
                    window_title=last_title,
                    resolved_hwnd=last_hwnd,
                    primitive_used=last_primitive,
                    stdout=last_stdout,
                )

            prim = str(plan.get("primitive") or "").strip().lower()
            step_sum = str(plan.get("summary") or goal).strip()
            last_primitive = prim

            # -----------------------------------------------------------------
            # Primitive 1: Native Win32 CoreAudio `set_volume`
            # -----------------------------------------------------------------
            if prim == "set_volume":
                lvl = plan.get("level")
                dlt = plan.get("delta")
                mute = plan.get("mute")
                try:
                    vol_trace = await asyncio.to_thread(
                        self.core.set_volume,
                        (int(lvl) if lvl is not None else None),
                        delta=(int(dlt) if dlt is not None else None),
                        mute=(bool(mute) if mute is not None else None),
                    )
                except Exception as exc:
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="error",
                        summary=step_sum,
                        detail=f"原生音量控制失败：{exc}",
                        primitive_used=prim,
                    )
                vol_out = str(vol_trace or "").strip()
                if vol_out:
                    last_stdout = vol_out
                last_summary = (step_sum or "已调整系统音量") + (f"（{vol_out}）" if vol_out else "")
                history.append(
                    {
                        "step": str(step_idx),
                        "primitive": prim,
                        "result": "ok",
                        "output": vol_out,
                        "summary": last_summary,
                    }
                )
                if self.llm is None and self._planner_fn is None:
                    return DomainExecResult(
                        ok=True,
                        domain="system",
                        status="completed",
                        summary=last_summary,
                        detail=last_summary,
                        primitive_used=prim,
                        stdout=last_stdout,
                    )
                continue

            # -----------------------------------------------------------------
            # Primitive 2: Guardrail-Audited `powershell` under CAP_BG (0 ms seat lock)
            # -----------------------------------------------------------------
            if prim == "powershell":
                cmd = str(plan.get("command") or "").strip()
                if not cmd:
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="error",
                        summary=step_sum,
                        detail="PowerShell 原语缺少 command 参数。",
                        primitive_used=prim,
                    )

                verdict = evaluate_action({"type": "shell", "command": cmd}, action_intent=step_sum)
                if verdict.level == RiskLevel.HUMAN_HANDOFF_GATE:
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="human_handoff",
                        summary=step_sum,
                        detail=verdict.reason,
                        primitive_used=prim,
                    )

                try:
                    if verdict.level == RiskLevel.RED_LIGHT:
                        def current_shell_request() -> ShellApprovalRequest:
                            command = str(plan.get("command") or "").strip()
                            if str(plan.get("primitive") or "").strip().lower() != "powershell":
                                command = ""
                            intent = str(plan.get("summary") or goal).strip()
                            return ShellApprovalRequest(command, goal, intent, last_hwnd, last_title)

                        execution, reason = await run_approved_shell(
                            self.core, self.scheduler, self.gateway, f"sys-ps-{task_id}-{step_idx}",
                            current_shell_request, verdict, self._ps_runner_fn,
                            receive_id=receive_id, approval_timeout_s=approval_timeout_s,
                        )
                        if execution is None:
                            st_code = "superseded" if reason == "__SUPERSEDED__" else "cancelled"
                            st_msg = "已被新指令替代，旧高危命令审批已静默撤回。" if st_code == "superseded" else reason
                            return DomainExecResult(
                                ok=False, domain="system", status=st_code, summary=step_sum,
                                detail=st_msg, primitive_used=prim,
                            )
                        rc, stdout, stderr = execution
                    else:
                        async with self.scheduler.acquire_bg_slot(f"{task_id}-ps-{step_idx}"):
                            rc, stdout, stderr = await asyncio.to_thread(self._ps_runner_fn, cmd, 10.0)
                except Exception as exc:
                    return DomainExecResult(
                        ok=False, domain="system", status="error", summary=step_sum,
                        detail=f"PowerShell 执行异常：{exc}", primitive_used=prim,
                    )

                last_stdout = stdout
                if rc != 0:
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="error",
                        summary=step_sum,
                        detail=f"PowerShell 返回错误码 {rc}：{stderr or stdout or '未知错误'}",
                        primitive_used=prim,
                        stdout=stdout,
                    )
                last_summary = step_sum + (f"（输出：{stdout[:160]}）" if stdout else "")
                history.append(
                    {
                        "step": str(step_idx),
                        "primitive": prim,
                        "result": "ok",
                        "output": stdout[:240],
                        "stdout": stdout[:200],
                    }
                )
                continue

            # -----------------------------------------------------------------
            # Primitive 3: `open_ms_settings` -> lock SystemSettings.exe -> optional UIA stage
            # -----------------------------------------------------------------
            if prim == "open_ms_settings":
                uri = str(plan.get("uri") or "").strip()
                ui_goal = str(plan.get("ui_goal") or "").strip()
                if not uri.lower().startswith("ms-settings:"):
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="error",
                        summary=step_sum,
                        detail=f"非法系统设置 URI（必须以 ms-settings: 开头）：{uri}",
                        primitive_used=prim,
                    )
                try:
                    await asyncio.to_thread(self._start_uri_fn, uri)
                except Exception as exc:
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="error",
                        summary=step_sum,
                        detail=f"拉起系统设置失败：{exc}",
                        primitive_used=prim,
                    )

                settings_hwnd = 0
                async with self.scheduler.acquire_bg_slot(f"{task_id}-settings-watch"):
                    deadline = time.monotonic() + 6.0
                    while time.monotonic() <= deadline:
                        win = await asyncio.to_thread(
                            _resolve_target_window,
                            self.core,
                            "设置",
                            allowed_processes=("systemsettings.exe",),
                        )
                        if win is not None:
                            settings_hwnd = win.hwnd
                            last_hwnd = win.hwnd
                            last_title = win.title
                            break
                        await asyncio.sleep(0.25)

                if ui_goal:
                    if settings_hwnd == 0:
                        return DomainExecResult(
                            ok=False,
                            domain="system",
                            status="error",
                            summary=step_sum,
                            detail=f"已拉起 {uri}，但未能锁定 SystemSettings.exe 窗口。",
                            primitive_used=prim,
                        )
                    st_res = await self.stage_runner.run_stage(
                        f"{task_id}-settings-ui",
                        stage_goal=ui_goal,
                        target_hwnd=settings_hwnd,
                        allowed_processes=("systemsettings.exe",),
                        max_steps=6,
                        stop_on_red_light=False,
                        receive_id=receive_id,
                    )
                    last_title = st_res.window_title or last_title
                    if st_res.status == "human_handoff":
                        return DomainExecResult(
                            ok=False,
                            domain="system",
                            status="human_handoff",
                            summary=step_sum,
                            detail=st_res.reason,
                            window_title=last_title,
                            resolved_hwnd=settings_hwnd,
                            primitive_used=prim,
                        )
                    if not st_res.ok:
                        return DomainExecResult(
                            ok=False,
                            domain="system",
                            status="error",
                            summary=step_sum,
                            detail=st_res.reason,
                            window_title=last_title,
                            resolved_hwnd=settings_hwnd,
                            primitive_used=prim,
                        )
                    last_summary = st_res.reason or step_sum
                else:
                    last_summary = step_sum or f"已打开系统设置 {uri}"
                history.append({"step": str(step_idx), "primitive": prim, "result": "ok", "summary": last_summary})
                continue

            # -----------------------------------------------------------------
            # Primitive 4: `open_quick_settings` (Win+A flyout -> StageRunner UIA + set_slider)
            # -----------------------------------------------------------------
            if prim == "open_quick_settings":
                ui_goal = str(plan.get("ui_goal") or goal).strip()
                async with self.scheduler.acquire_desktop_seat(f"{task_id}-qs-open", expected_hwnd=0):
                    await asyncio.to_thread(self.core.hotkey, ["win", "a"], False)
                await asyncio.sleep(0.45)

                st_res = await self.stage_runner.run_stage(
                    f"{task_id}-qs-ui",
                    stage_goal=ui_goal,
                    target_hwnd=0,
                    allowed_processes=("shellexperiencehost.exe", "systemsettings.exe"),
                    max_steps=6,
                    stop_on_red_light=False,
                    receive_id=receive_id,
                )
                last_hwnd = st_res.resolved_hwnd
                last_title = st_res.window_title
                if st_res.status == "human_handoff":
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="human_handoff",
                        summary=step_sum,
                        detail=st_res.reason,
                        window_title=last_title,
                        resolved_hwnd=last_hwnd,
                        primitive_used=prim,
                    )
                if not st_res.ok:
                    return DomainExecResult(
                        ok=False,
                        domain="system",
                        status="error",
                        summary=step_sum,
                        detail=st_res.reason,
                        window_title=last_title,
                        resolved_hwnd=last_hwnd,
                        primitive_used=prim,
                    )
                last_summary = st_res.reason or step_sum
                history.append({"step": str(step_idx), "primitive": prim, "result": "ok", "summary": last_summary})
                continue

            return DomainExecResult(
                ok=False,
                domain="system",
                status="error",
                summary=step_sum,
                detail=f"未知系统域原语：{prim}",
                primitive_used=prim,
            )

        final_detail = self._attach_factual_traces(last_summary or goal or "系统任务执行完成。", history)
        return DomainExecResult(
            ok=True,
            domain="system",
            status="completed",
            summary=final_detail,
            detail=final_detail,
            window_title=last_title,
            resolved_hwnd=last_hwnd,
            primitive_used=last_primitive,
            stdout=last_stdout,
        )


class WebEdgeExecutor:
    """General `domain == 'web'` executor strictly bound to Microsoft Edge (`msedge.exe`)."""

    def __init__(
        self,
        core: DeskCore,
        scheduler: ResourceLockScheduler,
        stage_runner: StageRunner,
        app_launcher: Any | None = None,
        *,
        deliverables_export_root: Path | None = None,
        downloads_dir: Path | None = None,
        edge_open_fn: Callable[[str], None] | None = None,
        download_wait_timeout_s: float = 45.0,
        download_poll_interval_s: float = 0.4,
    ) -> None:
        self.core = core
        self.scheduler = scheduler
        self.stage_runner = stage_runner
        self.app_launcher = app_launcher
        self.deliverables_export_root = (
            Path(deliverables_export_root) if deliverables_export_root is not None else None
        )
        if downloads_dir is not None:
            self.downloads_dir = Path(downloads_dir)
            self.watch_dirs: list[Path] = [self.downloads_dir]
        else:
            home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
            self.downloads_dir = home / "Downloads"
            self.watch_dirs = [home / "Downloads", home / "Pictures", home / "Desktop"]
        self._edge_open_fn = edge_open_fn or _default_open_in_edge
        self.download_wait_timeout_s = float(download_wait_timeout_s)
        self.download_poll_interval_s = float(download_poll_interval_s)

    def _snapshot_downloads(self, dirs: Sequence[Path] | None = None) -> dict[str, tuple[int, float]]:
        snap: dict[str, tuple[int, float]] = {}
        for watch_dir in self.watch_dirs if dirs is None else dirs:
            if not watch_dir.is_dir():
                continue
            for f in watch_dir.iterdir():
                try:
                    if f.is_file():
                        st = f.stat()
                        snap[str(f)] = (int(st.st_size), float(st.st_mtime))
                except OSError:
                    continue
        return snap

    def _inspect_download_delta(
        self,
        before: dict[str, tuple[int, float]],
        dirs: Sequence[Path] | None = None,
    ) -> tuple[list[Path], list[Path]]:
        """Return (new_or_updated_completed_files, active_partial_files) across watch_dirs."""
        completed: list[Path] = []
        partials: list[Path] = []
        for watch_dir in self.watch_dirs if dirs is None else dirs:
            if not watch_dir.is_dir():
                continue
            for f in sorted(watch_dir.iterdir()):
                try:
                    if not f.is_file():
                        continue
                    st = f.stat()
                    prev = before.get(str(f))
                    is_new = prev is None or st.st_mtime > prev[1] + 1e-4 or st.st_size != prev[0]
                    if not is_new:
                        continue
                    if f.suffix.lower() in PARTIAL_DOWNLOAD_SUFFIXES:
                        partials.append(f)
                    elif st.st_size > 0:
                        completed.append(f)
                except OSError:
                    continue
        return completed, partials

    async def _ensure_edge_window(
        self,
        task_id: str,
        *,
        initial_url: str = "",
    ) -> tuple[int, str]:
        if initial_url:
            try:
                await asyncio.to_thread(self._edge_open_fn, initial_url)
            except Exception as exc:
                return 0, f"启动 Microsoft Edge 打开链接失败：{exc}"
            async with self.scheduler.acquire_bg_slot(f"{task_id}-edge-url-watch"):
                deadline = time.monotonic() + 8.0
                while time.monotonic() <= deadline:
                    win = await asyncio.to_thread(
                        _resolve_target_window,
                        self.core,
                        "Edge",
                        allowed_processes=("msedge.exe",),
                    )
                    if win is not None:
                        return win.hwnd, ""
                    await asyncio.sleep(0.25)
            return 0, "已尝试在 Microsoft Edge 中打开页面，但超时未检测到 msedge.exe 主窗口。"

        existing = await asyncio.to_thread(
            _resolve_target_window,
            self.core,
            "Edge",
            allowed_processes=("msedge.exe",),
        )
        if existing is not None:
            return existing.hwnd, ""

        if self.app_launcher is not None:
            lres = await self.app_launcher.launch_and_watch(
                f"{task_id}-wake-edge", "Edge", notify_feishu=False
            )
            if lres.ok and int(lres.ready_hwnd) != 0:
                return int(lres.ready_hwnd), ""
            return 0, lres.detail or "未能唤醒 Microsoft Edge 窗口。"

        return 0, "未找到运行中的 Microsoft Edge 窗口且未配置 AppLauncher。"

    async def execute(
        self,
        task_id: str,
        goal: str,
        *,
        url: str = "",
        query: str = "",
        upstream_context: str = "",
        receive_id: str | None = None,
        max_steps: int = 12,
    ) -> DomainExecResult:
        export_dir = None
        if self.deliverables_export_root is not None:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            export_dir = (self.deliverables_export_root / f"web_{ts}_{task_id}").resolve()
            export_dir.mkdir(parents=True)

        try:
            active_watch_dirs = ([export_dir] if export_dir is not None else []) + [
                d for d in self.watch_dirs if export_dir is None or d.resolve() != export_dir
            ]
            before_dl = self._snapshot_downloads(active_watch_dirs)

            initial_url = (url or "").strip()
            if not initial_url:
                m_url = _URL_IN_TEXT_RE.search(goal or "")
                if m_url:
                    initial_url = m_url.group(1).strip()
            if not initial_url and (query or "").strip():
                initial_url = f"https://www.bing.com/search?q={quote_plus(query.strip())}"

            edge_hwnd, edge_err = await self._ensure_edge_window(task_id, initial_url=initial_url)
            if edge_hwnd == 0:
                return DomainExecResult(
                    ok=False,
                    domain="web",
                    status="error",
                    summary=goal,
                    detail=edge_err,
                    primitive_used="edge_launch",
                )

            target_save_dir = export_dir or self.downloads_dir.resolve()
            extra_parts = [
                "当前运行在 Microsoft Edge 浏览器容器内（已严格白名单锁定 msedge.exe）。",
                f"本次网页下载专属落盘目录：{target_save_dir}",
                "若右键选择「将图像另存为/另存为」后出现系统保存对话框，严禁直接按 Enter 存进默认旧文件夹。"
                '请对「文件名:」输入框用 paste_text（"replace": true）覆盖写入完整绝对路径 '
                f"{target_save_dir}\\<带扩展名的文件名>，保留原默认扩展名（例如 {target_save_dir}\\scenery.jpg）。"
                "下一步确认框内完整路径后再按 Enter 保存。",
                "若页面下载按钮已触发浏览器后台下载且未弹出另存为对话框，即可返回 done，系统会监测落盘并归档。",
            ]
            if upstream_context:
                extra_parts.append(f"前置任务上下文：\n{upstream_context}")

            st_res = await self.stage_runner.run_stage(
                f"{task_id}-web",
                stage_goal=goal,
                target_hwnd=edge_hwnd,
                extra_context="\n".join(extra_parts),
                allowed_processes=("msedge.exe",),
                max_steps=max_steps,
                stop_on_red_light=False,
                receive_id=receive_id,
            )

            if st_res.status == "human_handoff":
                return DomainExecResult(
                    ok=False,
                    domain="web",
                    status="human_handoff",
                    summary=goal,
                    detail=st_res.reason,
                    window_title=st_res.window_title,
                    resolved_hwnd=edge_hwnd,
                    primitive_used="edge_stage",
                )

            # Monitor watch_dirs in CAP_BG (0 ms DesktopSeatLock) if partial downloads exist or goal requested download
            completed, partials = self._inspect_download_delta(before_dl, active_watch_dirs)
            wants_download = any(k in (goal or "").lower() for k in ("下载", "保存", "download"))
            if partials or (wants_download and not completed):
                async with self.scheduler.acquire_bg_slot(f"{task_id}-dl-watch"):
                    deadline = time.monotonic() + max(0.5, self.download_wait_timeout_s)
                    prev_sizes: dict[str, int] = {}
                    stable_ticks = 0
                    while time.monotonic() <= deadline:
                        completed, partials = self._inspect_download_delta(before_dl, active_watch_dirs)
                        if completed and not partials:
                            cur_sizes = {str(p): p.stat().st_size for p in completed if p.is_file()}
                            if cur_sizes and cur_sizes == prev_sizes:
                                stable_ticks += 1
                                if stable_ticks >= 1:
                                    break
                            else:
                                prev_sizes = cur_sizes
                                stable_ticks = 0
                        else:
                            prev_sizes = {}
                            stable_ticks = 0
                        await asyncio.sleep(self.download_poll_interval_s)

            # Archive landed files into outputs/deliverables/web_<ts>_<task_id>/
            archived_files: list[Path] = []
            for src in completed:
                if export_dir is None or src.parent.resolve() == export_dir:
                    archived_files.append(src)
                    continue
                try:
                    dst = export_dir / src.name
                    suffix_index = 1
                    while dst.exists():
                        dst = export_dir / f"{src.stem}_{suffix_index}{src.suffix}"
                        suffix_index += 1
                    shutil.copy2(src, dst)
                    archived_files.append(dst)
                except OSError as exc:
                    logger.warning("[WebEdgeExecutor] Failed archiving %s: %s", src, exc)
                    archived_files.append(src)

            if not st_res.ok and not archived_files:
                return DomainExecResult(
                    ok=False,
                    domain="web",
                    status="error",
                    summary=goal,
                    detail=st_res.reason,
                    window_title=st_res.window_title,
                    resolved_hwnd=edge_hwnd,
                    primitive_used="edge_stage",
                )

            detail_msg = st_res.reason or "Microsoft Edge 网页任务已完成。"
            if archived_files:
                names = "、".join(p.name for p in archived_files)
                detail_msg += f"（已下载并归档：{names}）"

            return DomainExecResult(
                ok=True,
                domain="web",
                status="completed",
                summary=goal,
                detail=detail_msg,
                window_title=st_res.window_title,
                resolved_hwnd=edge_hwnd,
                files=archived_files,
                extracted_texts=list(st_res.extracted_texts),
                primitive_used="edge_stage",
            )
        finally:
            if export_dir is not None and export_dir.is_dir() and not any(export_dir.iterdir()):
                export_dir.rmdir()
