"""DeskPilot Daemon Main Entrypoint (Layers 0-4 Wired Together).

Usage:
  Self-check mode:  python -X utf8 -B -s -E -m deskpilot.main --check
  Daemon mode:      python -X utf8 -B -s -E -m deskpilot.main [--config config.toml]
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

from deskpilot.config import (
    ConfigLoadError,
    DeskPilotConfig,
    PathsConfig,
    load_config,
    normalize_agent_name,
)
from deskpilot.core_bridge import DeskCore, default_dll_path

if TYPE_CHECKING:
    from deskpilot.gateway_feishu import IncomingMessage
    from deskpilot.scheduler import ProgressCardTracker, SubTaskSpec

logger = logging.getLogger("deskpilot")


_REPO_TARGET_PHRASES: tuple[str, ...] = (
    "deskpilot项目",
    "deskpilot仓库",
    "e:\\deskpilot",
    "e:/deskpilot",
    "当前项目",
    "这个仓库",
    "当前仓库",
    "本仓库",
)


_CANCEL_PENDING_EXACT: frozenset[str] = frozenset(
    {"取消", "算了", "别发了", "不用发了", "不发了", "停止", "中止", "中止任务", "取消任务"}
)

_MEDIA_REF_CUES: tuple[str, ...] = (
    "刚才",
    "刚刚",
    "上一轮",
    "那张",
    "那个",
    "下的图",
    "下载的",
    "再发",
    "重发",
    "截图",
    "图片",
    "把汉字删了",
    "只发图",
    "删掉文字",
    "去掉文字",
)

_IM_CONTROL_ONLY_PHRASES: tuple[str, ...] = (
    "把汉字删了",
    "把文字删了",
    "删掉文字",
    "去掉文字",
    "只发图",
    "只发图片",
    "现在再发一次",
    "再发一次",
    "重发一次",
    "重新发",
)

_FULLSCREEN_SCREENSHOT_HINTS: frozenset[str] = frozenset(
    {"", "桌面", "全屏", "屏幕", "当前画面", "当前屏幕", "system", "desktop", "screen", "fullscreen"}
)


def _start_parent_pid_watchdog(
    parent_pid: int,
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
) -> threading.Thread | None:
    """Watch parent UI PID on Windows via Win32 OpenProcess + WaitForSingleObject; exit cleanly if parent dies."""
    if int(parent_pid) <= 0 or sys.platform != "win32":
        return None

    def _watch() -> None:
        SYNCHRONIZE = 0x00100000
        INFINITE = 0xFFFFFFFF
        kernel32 = ctypes.windll.kernel32
        h_proc = kernel32.OpenProcess(SYNCHRONIZE, False, int(parent_pid))
        if h_proc:
            try:
                kernel32.WaitForSingleObject(h_proc, INFINITE)
            finally:
                kernel32.CloseHandle(h_proc)
        logger.info("[DaemonWatchdog] Parent PID %d exited; triggering daemon shutdown.", parent_pid)
        try:
            loop.call_soon_threadsafe(stop_event.set)
        except Exception:
            pass
        time.sleep(2.0)
        os._exit(0)

    t = threading.Thread(target=_watch, name="deskpilot-parent-watchdog", daemon=True)
    t.start()
    return t


def _is_deskpilot_daemon_cmdline(cmdline_list: list[str] | None) -> bool:
    if not cmdline_list:
        return False
    low = " ".join(cmdline_list).lower()
    if "--check" in low:
        return False
    if "deskpilot.main" not in low:
        return False
    return ("--ipc-port" in low) or ("-m deskpilot.main" in low)


def _terminate_orphan_process(proc: psutil.Process) -> None:
    try:
        logger.warning(
            "[DaemonPidfile] Terminating stale orphan DeskPilot daemon pid=%d",
            proc.pid,
        )
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        pass


def _acquire_daemon_pidfile(logs_dir: Path) -> Path:
    """Single-instance orphan cleanup for daemon mode: cleans both --ipc-port and bare -m deskpilot.main processes."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    pid_path = logs_dir / "daemon.pid"
    cur_pid = os.getpid()
    seen_pids: set[int] = {cur_pid}

    if pid_path.is_file():
        try:
            old_pid = int(pid_path.read_text(encoding="utf-8").strip())
        except Exception:
            old_pid = 0
        if old_pid > 0 and old_pid not in seen_pids:
            seen_pids.add(old_pid)
            try:
                proc = psutil.Process(old_pid)
                if _is_deskpilot_daemon_cmdline(proc.cmdline()):
                    _terminate_orphan_process(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                pass

    # Also scan for any stray bare `python.exe ... -m deskpilot.main` or `--ipc-port` daemon instances
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            pid = int(proc.info.get("pid") or 0)
            if pid <= 0 or pid in seen_pids:
                continue
            pname = (proc.info.get("name") or "").lower()
            if "python" not in pname:
                continue
            if _is_deskpilot_daemon_cmdline(proc.info.get("cmdline")):
                seen_pids.add(pid)
                _terminate_orphan_process(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue

    try:
        pid_path.write_text(str(cur_pid), encoding="utf-8")
    except OSError as exc:
        logger.debug("[DaemonPidfile] Failed writing %s: %s", pid_path, exc)
    return pid_path


def _release_daemon_pidfile(pid_path: Path | None) -> None:
    if pid_path is None or not pid_path.is_file():
        return
    try:
        recorded = int(pid_path.read_text(encoding="utf-8").strip())
        if recorded == os.getpid():
            pid_path.unlink(missing_ok=True)
    except Exception:
        pass


def _should_target_deskpilot_repo(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in _REPO_TARGET_PHRASES)


def _resolve_delegate_agent(spec: Any, default_agent: str) -> str:
    """Resolve effective delegate target: 'antigravity' | 'chatgpt_desktop' | 'chatgpt_web'."""
    params = getattr(spec, "params", {}) or {}
    intent = str(getattr(spec, "intent", "") or "").strip().lower()
    explicit_param = str(params.get("explicit_agent") or "").strip().lower()
    raw_combined = " ".join(
        str(x or "")
        for x in (
            getattr(spec, "raw_text", ""),
            params.get("prompt", ""),
            getattr(spec, "summary", ""),
        )
    ).lower()

    if intent == "antigravity" or explicit_param in ("antigravity", "agy") or any(
        k in raw_combined for k in ("antigravity", "agy")
    ):
        return "antigravity"

    if "网页版" in raw_combined and ("chatgpt" in raw_combined or "gpt" in raw_combined):
        return "chatgpt_web"

    if explicit_param in ("chatgpt", "gpt", "chatgpt_desktop") or any(
        k in raw_combined for k in ("chatgpt", "gpt")
    ):
        return "chatgpt_desktop"

    return normalize_agent_name(default_agent)


def _match_known_im_app(raw: str) -> str:
    """Return canonical IM app name only if raw matches a known IM client word."""
    low = (raw or "").strip().lower()
    if not low:
        return ""
    if any(k in low for k in ("微信", "wechat", "weixin")):
        return "微信"
    if "qq" in low:
        return "QQ"
    if any(k in low for k in ("飞书", "lark", "feishu")):
        return "飞书"
    return ""


def _configure_logging(level_name: str = "INFO") -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _query_process_vram_mb() -> str:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return "n/a"
        pid = os.getpid()
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0].isdigit() and int(parts[0]) == pid:
                return f"{int(float(parts[1]))} MB"
        return "0 MB"
    except Exception:
        return "n/a"


class DeskPilotApp:
    """Top-level async daemon coordinating all five architecture layers."""

    def __init__(self, config: DeskPilotConfig, *, event_bus: Any | None = None) -> None:
        from deskpilot.adapters.antigravity_ctl import AntigravityController
        from deskpilot.adapters.app_launcher import AppCatalog, AppLauncher
        from deskpilot.adapters.chatgpt_desktop import ChatGPTDesktopController
        from deskpilot.adapters.chatgpt_web import ChatGPTWebExecutor
        from deskpilot.adapters.im_messenger import IMMessenger
        from deskpilot.asr_local import LocalASR
        from deskpilot.blackboard import BlackboardPipeline
        from deskpilot.domain_executors import SystemDomainExecutor, WebEdgeExecutor
        from deskpilot.gateway_feishu import FeishuGateway
        from deskpilot.llm_deepseek import DeepSeekClient
        from deskpilot.scheduler import ConversationHistory, IntentSplitter, ResourceLockScheduler

        self.config = config
        self.event_bus = event_bus
        config.paths.ensure_output_dirs()
        self.core = DeskCore()
        self.asr = LocalASR(config.asr)
        self.llm = DeepSeekClient(config.deepseek, event_bus=self.event_bus) if config.deepseek.api_key else None
        self.gateway = FeishuGateway(
            config, on_message=self.handle_incoming_message, event_bus=self.event_bus
        )
        self.scheduler = ResourceLockScheduler(
            self.core,
            gateway=self.gateway,
            max_bg_concurrency=config.scheduler.max_bg_concurrency,
        )
        self.splitter = IntentSplitter(self.llm)
        self.history = ConversationHistory(max_turns=8)
        self.app_launcher = AppLauncher(
            self.core,
            self.scheduler,
            gateway=self.gateway,
            catalog=AppCatalog(custom_aliases=config.apps.aliases),
        )
        self.im_messenger = IMMessenger(
            self.core,
            self.scheduler,
            self.gateway,
            catalog=self.app_launcher.catalog,
            app_launcher=self.app_launcher,
        )
        self.antigravity = AntigravityController(
            self.core,
            self.scheduler,
            app_launcher=self.app_launcher,
            tasks_output_root=config.paths.resolved_antigravity_tasks_dir(),
        )
        # Active owner revision-feedback futures for Phase 4 multi-round blackboard review
        self._revision_waiters: dict[str, tuple[str, asyncio.Future[str]]] = {}
        self.blackboard_pipeline = BlackboardPipeline(
            self.core,
            self.scheduler,
            self.gateway,
            self.llm,
            self.antigravity,
            jobs_root=config.paths.resolved_jobs_dir(),
            app_launcher=self.app_launcher,
            deliverables_export_root=config.paths.resolved_deliverables_dir(),
            captures_dir=config.paths.resolved_captures_dir(),
            revision_feedback_waiter=self.await_revision_feedback,
        )
        self.system_executor = SystemDomainExecutor(
            self.core,
            self.scheduler,
            self.llm,
            self.blackboard_pipeline.stage_runner,
            gateway=self.gateway,
        )
        self.web_executor = WebEdgeExecutor(
            self.core,
            self.scheduler,
            self.blackboard_pipeline.stage_runner,
            self.app_launcher,
            deliverables_export_root=config.paths.resolved_deliverables_dir(),
        )
        self.chatgpt = ChatGPTWebExecutor(self.core, self.scheduler, self.gateway, self.blackboard_pipeline.stage_runner)
        self.chatgpt_desktop = ChatGPTDesktopController(
            self.core,
            self.scheduler,
            app_launcher=self.app_launcher,
        )
        self.blackboard_pipeline.chatgpt = self.chatgpt
        self.blackboard_pipeline.chatgpt_desktop = self.chatgpt_desktop
        self.blackboard_pipeline._default_agent_getter = lambda: self.config.agent.default_agent

    def set_default_agent(self, agent: str) -> str:
        canonical = normalize_agent_name(agent)
        self.config.agent.default_agent = canonical
        eb = getattr(self, "event_bus", None)
        if eb is not None:
            eb.emit(
                "service_state",
                component="agent",
                state="updated",
                default_agent=canonical,
                detail=f"默认委派智能体已切换为：{canonical}",
            )
        return canonical

    async def await_revision_feedback(self, owner_open_id: str, job_id: str, timeout_s: float = 600.0) -> str:
        """Suspend a Phase 4 review round until the owner replies with voice/text feedback."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        old = self._revision_waiters.get(owner_open_id)
        if old is not None and not old[1].done():
            old[1].cancel()
        self._revision_waiters[owner_open_id] = (job_id, fut)
        try:
            return await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            cur = self._revision_waiters.get(owner_open_id)
            if cur is not None and cur[1] is fut:
                self._revision_waiters.pop(owner_open_id, None)

    def _try_route_revision_feedback(self, owner_id: str, text: str) -> bool:
        """Route voice/text reply to a pending Phase 4 revision waiter while passing system commands."""
        waiter = self._revision_waiters.get(owner_id)
        if waiter is None or waiter[1].done():
            return False

        clean = text.strip()
        # Allow 0-token system commands to pass through without consuming revision feedback!
        if self.splitter.try_fast_split(clean) is not None:
            return False

        job_id, fut = waiter
        if clean in ("取消修改", "不改了", "停止修改"):
            fut.set_result("")
            logger.info("[DeskPilotApp] Revision cancelled by owner for job=%s", job_id)
            return True

        stripped = clean
        for prefix in ("修改：", "修改:", "返修：", "返修:"):
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix) :].strip()
                break
        fut.set_result(stripped)
        logger.info("[DeskPilotApp] Delivered revision feedback to job=%s (%d chars)", job_id, len(stripped))
        return True

    async def handle_incoming_message(self, msg: IncomingMessage) -> None:
        """Inbound Feishu event router: audio -> CPU ASR -> IntentSplitter -> concurrent scheduler."""
        owner_id = msg.sender_open_id or self.config.feishu.owner_open_id
        try:
            command_text = msg.text.strip()
            image_bytes = msg.binary_bytes if msg.msg_type in ("image", "post") else None

            if msg.msg_type == "audio":
                if not msg.binary_bytes:
                    await self.gateway.send_text_async(owner_id, "⚠️ 收到语音消息但音频下载为空，请重试。")
                    return
                asr_res = await self.asr.transcribe_bytes_async(msg.binary_bytes)
                command_text = asr_res.text.strip()
                eb = getattr(self, "event_bus", None)
                if eb is not None:
                    eb.emit(
                        "feishu_in",
                        source="feishu_audio",
                        msg_type="audio_transcript",
                        text=command_text,
                        transcribe_ms=round(float(asr_res.transcribe_ms), 1),
                    )
                await self.gateway.send_text_async(
                    owner_id,
                    f"🎙️ 语音识别（{asr_res.transcribe_ms:.0f} ms，0 MB 显存）：{command_text or '(空)'}",
                )
                if not command_text:
                    return
            elif msg.msg_type == "image" and not command_text:
                await self.gateway.send_text_async(
                    owner_id,
                    "🖼️ 已收到图片。建议在飞书使用图文混排说明要发给谁或要做什么，例如「把这张图发给微信里的张三」。",
                )
                return

            if not command_text:
                return

            # Live Steering: pure cancellation stops any pending approvals immediately
            clean_cmd = command_text.strip(" 。！!？?，,")
            if clean_cmd in _CANCEL_PENDING_EXACT:
                cleared = self.gateway.cancel_pending_approvals("cancelled_by_owner")
                reply_txt = (
                    f"⏹️ 已取消当前待确认任务（共 {len(cleared)} 项）。"
                    if cleared
                    else "⏹️ 当前没有待确认任务。"
                )
                if owner_id:
                    await self.gateway.send_text_async(owner_id, reply_txt)
                return

            # If a Phase 4 blackboard job is awaiting owner revision feedback, route voice/text directly
            if self._try_route_revision_feedback(owner_id, command_text):
                await self.gateway.send_text_async(owner_id, "📝 已收到修改意见，正在写入黑板并驱动新一轮 Antigravity 打磨…")
                return

            hist_obj = getattr(self, "history", None)
            sup_note = ""

            # Live Steering / Supersede: cancel pending approvals FIRST so superseded batch finishes add_turn()
            if (
                self.splitter.try_fast_split(command_text) is None
                and getattr(self.gateway, "pending_approval_count", 0) > 0
            ):
                superseded_list = self.gateway.cancel_pending_approvals("superseded")
                if superseded_list:
                    await asyncio.sleep(0.05)
                    sup_lines = [
                        f"- 已撤回待确认任务 {item['task_id']}：{item['summary'][:160]}"
                        for item in superseded_list
                    ]
                    sup_note = (
                        "【刚刚撤回改单的待确认任务（用户当前指令是对该任务的修改或替代）】\n"
                        + "\n".join(sup_lines)
                    )

            recent_hist = hist_obj.format_history() if hist_obj is not None else ""
            if sup_note:
                recent_hist = f"{recent_hist}\n\n{sup_note}".strip() if recent_hist else sup_note

            if recent_hist:
                subtasks = await self.splitter.split(
                    command_text, image_bytes=image_bytes, recent_history=recent_hist
                )
            else:
                subtasks = await self.splitter.split(command_text, image_bytes=image_bytes)
            # Clear stale idle-period takeover latch before starting a brand-new batch
            if not self.scheduler.active_tasks and not self.scheduler.is_seat_locked:
                await asyncio.to_thread(self.core.reset_human_takeover)
            _results, tracker = await self.scheduler.submit_batch(
                subtasks,
                self._execute_subtask,
                batch_title=f"⚡ DeskPilot 任务（{len(subtasks)} 项）",
                receive_id=owner_id,
            )
            if hist_obj is not None:
                hist_obj.add_turn(command_text, tracker.context_pool)
        except Exception as exc:
            logger.exception("[DeskPilotApp] Top-level message handling error: %s", exc)
            try:
                await self.gateway.send_text_async(owner_id, f"❌ 指令执行异常：{exc}")
            except Exception:
                pass

    async def submit_local_command(
        self,
        text: str,
        *,
        mirror_to_feishu: bool = True,
    ) -> list[Any]:
        """Run a command from the local desktop UI through the exact same splitter/scheduler pipeline."""
        command_text = (text or "").strip()
        if not command_text:
            return []

        eb = getattr(self, "event_bus", None)
        if eb is not None:
            eb.emit("feishu_in", source="desktop_ui", msg_type="text", text=command_text)

        owner_id = self.config.feishu.owner_open_id if mirror_to_feishu else ""
        can_send_feishu = bool(
            mirror_to_feishu
            and owner_id
            and (
                getattr(self.gateway, "_api_client", None) is not None
                or (self.config.feishu.app_id and self.config.feishu.app_secret)
            )
        )

        clean_cmd = command_text.strip(" 。！!？?，,")
        if clean_cmd in _CANCEL_PENDING_EXACT:
            cleared = self.gateway.cancel_pending_approvals("cancelled_by_owner")
            reply_txt = (
                f"⏹️ 已取消当前待确认任务（共 {len(cleared)} 项）。"
                if cleared
                else "⏹️ 当前没有待确认任务。"
            )
            if can_send_feishu:
                try:
                    await self.gateway.send_text_async(owner_id, reply_txt)
                except Exception:
                    if eb is not None:
                        eb.emit("feishu_out", msg_type="text", text=reply_txt, source="desktop_ui")
            elif eb is not None:
                eb.emit("feishu_out", msg_type="text", text=reply_txt, source="desktop_ui")
            return ["cancelled_pending"]

        if self._try_route_revision_feedback(owner_id or "local_desktop_owner", command_text):
            note = "📝 已收到修改意见，正在写入黑板并驱动新一轮 Antigravity 打磨…"
            if can_send_feishu:
                try:
                    await self.gateway.send_text_async(owner_id, note)
                except Exception:
                    if eb is not None:
                        eb.emit("feishu_out", msg_type="text", text=note, source="desktop_ui")
            elif eb is not None:
                eb.emit("feishu_out", msg_type="text", text=note, source="desktop_ui")
            return ["revision_routed"]

        hist_obj = getattr(self, "history", None)
        sup_note = ""
        if (
            self.splitter.try_fast_split(command_text) is None
            and getattr(self.gateway, "pending_approval_count", 0) > 0
        ):
            superseded_list = self.gateway.cancel_pending_approvals("superseded")
            if superseded_list:
                await asyncio.sleep(0.05)
                sup_lines = [
                    f"- 已撤回待确认任务 {item['task_id']}：{item['summary'][:160]}"
                    for item in superseded_list
                ]
                sup_note = (
                    "【刚刚撤回改单的待确认任务（用户当前指令是对该任务的修改或替代）】\n"
                    + "\n".join(sup_lines)
                )

        recent_hist = hist_obj.format_history() if hist_obj is not None else ""
        if sup_note:
            recent_hist = f"{recent_hist}\n\n{sup_note}".strip() if recent_hist else sup_note

        if recent_hist:
            subtasks = await self.splitter.split(command_text, recent_history=recent_hist)
        else:
            subtasks = await self.splitter.split(command_text)

        if not self.scheduler.active_tasks and not self.scheduler.is_seat_locked:
            await asyncio.to_thread(self.core.reset_human_takeover)

        prev_gw = self.scheduler.gateway
        prev_no_fs = getattr(self, "_local_no_feishu", False)
        if not can_send_feishu:
            self.scheduler.gateway = None
            self._local_no_feishu = True
        try:
            results, tracker = await self.scheduler.submit_batch(
                subtasks,
                self._execute_subtask,
                batch_title=f"⚡ DeskPilot 本地任务（{len(subtasks)} 项）",
                receive_id=(owner_id if can_send_feishu else None),
            )
        finally:
            self.scheduler.gateway = prev_gw
            self._local_no_feishu = prev_no_fs

        if hist_obj is not None:
            hist_obj.add_turn(command_text, tracker.context_pool)

        if not can_send_feishu and eb is not None:
            summary_txt = tracker.context_pool.format_upstream_context() or f"已完成 {len(subtasks)} 项本地任务。"
            eb.emit("feishu_out", msg_type="text", text=summary_txt, source="desktop_ui")

        return results

    async def _execute_subtask(self, spec: SubTaskSpec, tracker: ProgressCardTracker) -> Any:
        owner_id = "" if getattr(self, "_local_no_feishu", False) else self.config.feishu.owner_open_id
        hist_obj = getattr(self, "history", None)
        recent_hist = hist_obj.format_history() if hist_obj is not None else ""
        batch_upstream = tracker.context_pool.format_upstream_context()
        ctx_sections: list[str] = []
        if recent_hist:
            ctx_sections.append(f"【最近对话历史】\n{recent_hist}")
        if batch_upstream:
            ctx_sections.append(f"【本轮前置任务产物】\n{batch_upstream}")
        upstream_ctx = "\n\n".join(ctx_sections)
        upstream_files = tracker.context_pool.latest_files()
        hist_ref_files: list[Path] = []
        if not upstream_files and hist_obj is not None:
            ref_low = (spec.raw_text or spec.summary or "").lower()
            if any(k in ref_low for k in _MEDIA_REF_CUES):
                hist_ref_files = hist_obj.latest_files()
                upstream_files = list(hist_ref_files)

        if spec.intent == "screenshot":
            target_hwnd = 0
            target_hint = (spec.target or str(spec.params.get("target") or "")).strip()
            is_explicit_window = bool(target_hint) and (target_hint.lower() not in _FULLSCREEN_SCREENSHOT_HINTS)
            if is_explicit_window:
                try:
                    from deskpilot.stage_runner import _resolve_target_window

                    resolved_win = await asyncio.to_thread(
                        _resolve_target_window,
                        self.core,
                        target_hint,
                        strict_hint_only=True,
                    )
                    if resolved_win is not None and resolved_win.hwnd != 0:
                        target_hwnd = resolved_win.hwnd
                except Exception:
                    target_hwnd = 0

            if target_hwnd != 0:
                async with self.scheduler.acquire_desktop_seat(
                    f"{spec.task_id}-focus",
                    expected_hwnd=target_hwnd,
                    wait_settled_ms=260,
                    take_snapshot=False,
                ):
                    cap = await asyncio.to_thread(self.core.capture_screen, target_hwnd, None, "jpeg", 82)
            else:
                if is_explicit_window and owner_id:
                    await self.gateway.send_text_async(
                        owner_id,
                        f"⚠️ 未找到匹配「{target_hint}」的可见窗口，已改截当前全屏画面：",
                    )
                cap = await asyncio.to_thread(self.core.capture_screen, 0, None, "jpeg", 82)
            saved_path: Path | None = None
            try:
                cap_dir = self.config.paths.resolved_captures_dir()
                cap_dir.mkdir(parents=True, exist_ok=True)
                ts_scr = datetime.now().strftime("%Y%m%d_%H%M%S")
                saved_path = cap_dir / f"screen_{ts_scr}.jpg"
                saved_path.write_bytes(cap.data)
            except OSError as exc:
                logger.debug("[DeskPilotApp] Failed saving screenshot archive: %s", exc)
            if owner_id:
                await self.gateway.send_image_bytes_async(owner_id, cap.data)
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain=spec.domain,
                intent=spec.intent,
                summary=spec.summary,
                ok=True,
                output_note=f"已截取{'窗口「' + target_hint + '」' if target_hwnd else '桌面画面'}（{saved_path or '内存'}）",
                screenshot_path=saved_path,
                image_bytes=cap.data,
            )
            return cap

        if spec.intent == "status":
            status_txt = "📊 当前状态：\n" + self.scheduler.status_summary()
            if owner_id:
                await self.gateway.send_text_async(owner_id, status_txt)
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain="system",
                intent="status",
                summary=spec.summary,
                ok=True,
                output_note=status_txt,
            )
            return "status_sent"

        if spec.intent == "reset_takeover":
            await asyncio.to_thread(self.core.reset_human_takeover)
            rst_txt = "✅ 已复位真人物理让权标志，恢复自动调度。"
            if owner_id:
                await self.gateway.send_text_async(owner_id, rst_txt)
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain="system",
                intent="reset_takeover",
                summary=spec.summary,
                ok=True,
                output_note=rst_txt,
            )
            return "takeover_reset"

        # ---------------------------------------------------------------------
        # Domain 1: `system` -> General SystemDomainExecutor (zero business hooks)
        # ---------------------------------------------------------------------
        if spec.domain == "system" or spec.intent == "system_task":
            goal = str(spec.params.get("goal") or spec.raw_text or spec.summary)
            res = await self.system_executor.execute(
                spec.task_id,
                goal,
                upstream_context=upstream_ctx,
                receive_id=owner_id,
            )
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain="system",
                intent="system_task",
                summary=spec.summary,
                ok=res.ok,
                window_title=res.window_title,
                output_note=res.detail,
                extracted_texts=res.extracted_texts,
                files=res.files,
            )
            if owner_id and res.status != "superseded":
                icon = "⚙️" if res.ok else "⚠️"
                await self.gateway.send_text_async(owner_id, f"{icon} [系统] {res.detail}")
            return res

        # ---------------------------------------------------------------------
        # Domain 2: `web` -> General WebEdgeExecutor (Microsoft Edge container)
        # ---------------------------------------------------------------------
        if spec.domain == "web" or spec.intent == "web_task":
            goal = str(spec.params.get("goal") or spec.raw_text or spec.summary)
            url = str(spec.params.get("url") or "").strip()
            query = str(spec.params.get("query") or "").strip()
            res = await self.web_executor.execute(
                spec.task_id,
                goal,
                url=url,
                query=query,
                upstream_context=upstream_ctx,
                receive_id=owner_id,
            )
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain="web",
                intent="web_task",
                summary=spec.summary,
                ok=res.ok,
                window_title=res.window_title,
                output_note=res.detail,
                extracted_texts=res.extracted_texts,
                files=res.files,
            )
            if owner_id:
                icon = "🌐" if res.ok else "⚠️"
                msg_line = f"{icon} [网页-Edge] {res.detail}"
                if res.files:
                    msg_line += "\n📁 归档文件：" + "、".join(str(p) for p in res.files)
                await self.gateway.send_text_async(owner_id, msg_line)
            return res

        # ---------------------------------------------------------------------
        # Domain 3: `software` -> Preserves 3-Tier AppLauncher + IM + Antigravity + Blackboard
        # ---------------------------------------------------------------------
        if spec.intent == "launch_app":
            app_name = str(spec.params.get("app_name") or spec.target or spec.raw_text)
            res = await self.app_launcher.launch_and_watch(
                spec.task_id, app_name, receive_id=owner_id
            )
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain="software",
                intent=spec.intent,
                summary=spec.summary,
                ok=res.ok,
                window_title=res.ready_title,
                output_note=res.detail,
            )
            if not res.ok:
                await self.gateway.send_text_async(owner_id, f"⚠️ 启动「{app_name}」未就绪：{res.detail}")
            return res

        if spec.intent == "send_im":
            param_app = _match_known_im_app(str(spec.params.get("app") or ""))
            target_app = _match_known_im_app(spec.target)
            app_name = param_app or target_app or "微信"

            from deskpilot.adapters.im_messenger import IMSendResult
            from deskpilot.scheduler import _extract_im_recipient_and_body

            raw_rec, raw_body = _extract_im_recipient_and_body(spec.raw_text)
            recipient = str(spec.params.get("recipient") or "").strip()
            if not recipient and spec.target and not target_app:
                recipient = spec.target.strip()
            if not recipient:
                recipient = raw_rec

            if not recipient:
                reason = f"未明确识别「{app_name}」收件人，请补充联系人姓名后重试。"
                if owner_id:
                    await self.gateway.send_text_async(owner_id, f"⚠️ {app_name}消息未发出：{reason}")
                return IMSendResult(
                    ok=False,
                    status="error",
                    recipient="",
                    app_name=app_name,
                    reason=reason,
                )

            attach_files = upstream_files if ((spec.depends_on_prev or bool(hist_ref_files)) and upstream_files) else []
            attach_img = spec.image_bytes or (
                tracker.context_pool.latest_image_bytes() if (spec.depends_on_prev and not attach_files) else None
            )

            # Strict Control / Payload separation: NEVER leak control instructions ("把汉字删了/再发一次") as chat body!
            has_explicit_text_key = any(k in spec.params for k in ("text", "content", "message"))
            param_text = str(
                spec.params.get("text")
                or spec.params.get("content")
                or spec.params.get("message")
                or ""
            ).strip()
            if has_explicit_text_key:
                msg_text = param_text
            elif attach_files or attach_img:
                cand_body = raw_body.strip() if raw_rec else ""
                has_quoted_payload = any(q in cand_body for q in ('"', "'", "「", "」", "“", "”"))
                is_edit_control = (not has_quoted_payload) and any(
                    k in cand_body for k in ("删", "清空", "去掉", "只发", "再发", "重发")
                )
                if (
                    cand_body
                    and not is_edit_control
                    and not any(ctrl in cand_body for ctrl in _IM_CONTROL_ONLY_PHRASES)
                ):
                    msg_text = cand_body
                else:
                    msg_text = ""
            else:
                msg_text = raw_body or str(spec.params.get("instruction") or spec.raw_text).strip()

            res = await self.im_messenger.send_message(
                spec.task_id,
                app_name=app_name,
                recipient=recipient,
                text=msg_text,
                image_bytes=attach_img,
                file_paths=attach_files,
                receive_id=owner_id,
            )
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain="software",
                intent=spec.intent,
                summary=spec.summary,
                ok=res.ok,
                window_title=res.window_title,
                output_note=res.reason,
                files=attach_files,
            )
            if owner_id and res.status != "superseded":
                if not res.ok:
                    await self.gateway.send_text_async(
                        owner_id, f"⚠️ {res.app_name}消息未发出：{res.reason}"
                    )
                else:
                    await self.gateway.send_text_async(
                        owner_id, f"✅ 已向{res.app_name}「{res.recipient}」发送消息：{res.reason}"
                    )
                    if res.receipt_jpeg:
                        await self.gateway.send_image_bytes_async(owner_id, res.receipt_jpeg)
            return res

        if spec.intent in ("chatgpt", "delegate_agent", "antigravity"):
            default_ag = getattr(getattr(self.config, "agent", None), "default_agent", "antigravity")
            resolved_agent = _resolve_delegate_agent(spec, default_ag)

            if resolved_agent == "antigravity":
                prompt = str(spec.params.get("prompt") or spec.raw_text)
                mode = str(spec.params.get("mode") or "window").lower()
                if mode == "cli":
                    res = await self.antigravity.run_cli_task(spec.task_id, prompt)
                else:
                    raw_low = (spec.raw_text or prompt).lower()
                    continue_current = bool(spec.params.get("continue_task")) or any(
                        k in raw_low for k in ("当前对话", "继续当前", "在当前会话", "接着聊", "继续刚才")
                    )
                    targets_repo = _should_target_deskpilot_repo(spec.raw_text or prompt)
                    open_new = not continue_current
                    use_projectless = open_new and (not targets_repo)
                    res = await self.antigravity.send_to_window(
                        spec.task_id,
                        prompt,
                        image_bytes=spec.image_bytes,
                        open_new_chat=open_new,
                        projectless=use_projectless,
                        submit_after_paste=True,
                        context_files=upstream_files,
                        upstream_context=upstream_ctx,
                    )
                tracker.context_pool.record(
                    task_id=spec.task_id,
                    domain="software",
                    intent="antigravity",
                    summary=spec.summary,
                    ok=res.ok,
                    window_title=res.window_title,
                    output_note=res.detail,
                )
                msg_line = f"🤖 Antigravity：{res.detail}"
                if res.output_dir:
                    msg_line += f"\n📁 专属产出目录：`{res.output_dir}`"
                if owner_id:
                    await self.gateway.send_text_async(owner_id, msg_line)
                return res

            if resolved_agent == "chatgpt_desktop" and getattr(self, "chatgpt_desktop", None) is not None:
                prompt = str(spec.params.get("prompt") or spec.raw_text)
                continue_current = bool(spec.params.get("continue_task")) or any(
                    k in (spec.raw_text or prompt).lower() for k in ("当前对话", "继续当前", "继续刚才")
                )
                res = await self.chatgpt_desktop.send_to_window(
                    spec.task_id,
                    prompt,
                    image_bytes=spec.image_bytes,
                    open_new_chat=not continue_current,
                    submit_after_paste=True,
                    context_files=upstream_files,
                    upstream_context=upstream_ctx,
                )
                tracker.context_pool.record(
                    task_id=spec.task_id,
                    domain="software",
                    intent="chatgpt_desktop",
                    summary=spec.summary,
                    ok=res.ok,
                    window_title=res.window_title,
                    output_note=res.detail,
                )
                if owner_id:
                    icon = "🤖" if res.ok else "⚠️"
                    await self.gateway.send_text_async(owner_id, f"{icon} ChatGPT 桌面端：{res.detail}")
                return res

            # Fallback or explicit web ChatGPT (`chatgpt_web`)
            from deskpilot.adapters.chatgpt_web import ChatGPTResult
            from deskpilot.blackboard import IMAGE_SUFFIXES

            prompt = str(spec.params.get("prompt") or spec.raw_text)
            use_recent = spec.params.get("use_recent_files") or any(
                cue in prompt for cue in ("刚才那张图", "刚刚", "刚才下", "上一轮", "那张图")
            )
            if not upstream_files and use_recent and hist_obj is not None:
                upstream_files = hist_obj.latest_files()
            wants_image = any(cue in prompt for cue in ("图片", "那张图", "配图", "这张图"))
            if wants_image:
                upstream_files = [p for p in upstream_files if p.suffix.lower() in IMAGE_SUFFIXES]
            if use_recent and wants_image and not upstream_files and not spec.image_bytes:
                # Recover the most recent single-image browser archive after a daemon restart.
                root = self.config.paths.resolved_deliverables_dir()
                archives = sorted(p for p in root.glob("web_*") if p.is_dir() and any(p.iterdir()))
                if archives:
                    images = [p for p in archives[-1].iterdir() if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
                    if len(images) == 1:
                        upstream_files = images
            files = list(upstream_files)
            invalid_image = False
            if spec.image_bytes:
                from io import BytesIO
                from uuid import uuid4
                from PIL import Image

                dest = self.config.paths.resolved_captures_dir() / f"chatgpt_attachment_{uuid4().hex}.png"
                try:
                    with Image.open(BytesIO(spec.image_bytes)) as image:
                        image.save(dest, format="PNG")
                    files.append(dest)
                except (OSError, ValueError):
                    invalid_image = True
            if invalid_image:
                result = ChatGPTResult(False, "error", "飞书图片无法解码。")
            elif use_recent and not files and any(k in prompt for k in ("图", "附件", "文件")):
                result = ChatGPTResult(False, "error", "找不到本次指令引用的归档附件。")
            else:
                result = await self.chatgpt.execute(
                    spec.task_id, prompt, files=files, receive_id=owner_id,
                    continue_task=spec.params.get("continue_task") is True,
                )
            tracker.context_pool.record(
                task_id=spec.task_id, domain="software", intent=spec.intent, summary=spec.summary,
                ok=result.ok, output_note=result.reply or result.detail,
            )
            if owner_id:
                if result.ok:
                    for offset in range(0, len(result.reply), 5000):
                        await self.gateway.send_text_async(owner_id, result.reply[offset:offset + 5000])
                elif result.status != "human_handoff":
                    await self.gateway.send_text_async(owner_id, f"⚠️ ChatGPT 委派失败：{result.detail}")
            return result

        if spec.intent == "complex_job":
            goal = str(spec.params.get("goal") or spec.raw_text)
            res = await self.blackboard_pipeline.run_five_stage_job(
                spec.task_id,
                goal=goal,
                target_hwnd=0,
                receive_id=owner_id,
            )
            tracker.context_pool.record(
                task_id=spec.task_id,
                domain="software",
                intent=spec.intent,
                summary=spec.summary,
                ok=res.ok,
                output_note=res.reason,
                files=res.deliverables,
            )
            await self.gateway.send_text_async(
                owner_id,
                f"📋 复杂黑板任务结束（状态={res.status}，共 {res.rounds_completed} 轮）：{res.reason}",
            )
            return res

        res = await self.blackboard_pipeline.stage_runner.run_stage(
            spec.task_id,
            stage_goal=spec.raw_text or spec.summary,
            target_hwnd=0,
            extra_context=upstream_ctx,
            stop_on_red_light=False,
            receive_id=owner_id,
        )
        tracker.context_pool.record(
            task_id=spec.task_id,
            domain="software",
            intent=spec.intent,
            summary=spec.summary,
            ok=res.ok,
            window_title=res.window_title,
            output_note=res.reason,
            extracted_texts=res.extracted_texts,
        )
        if owner_id and res.status != "superseded":
            await self.gateway.send_text_async(
                owner_id,
                f"🖥️ 桌面任务「{spec.summary}」结束（状态={res.status}，步数={res.steps_taken}）：{res.reason}",
            )
        return res

    async def run_forever(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        install_signal_handlers: bool = True,
        start_feishu_ws: bool = True,
        ipc_port: int = 0,
        ipc_token: str | None = None,
        config_path: str | Path | None = None,
        parent_pid: int = 0,
    ) -> None:
        eb = getattr(self, "event_bus", None)
        if eb is not None:
            eb.emit("service_state", component="daemon", state="starting", detail="正在初始化 DeskCore 与飞书网关…")

        pidfile_path: Path | None = None
        if int(ipc_port) > 0:
            pidfile_path = _acquire_daemon_pidfile(Path("logs"))

        self.core.init(enable_takeover_hook=True)
        loop = asyncio.get_running_loop()
        active_stop = stop_event or asyncio.Event()
        if int(parent_pid) > 0:
            _start_parent_pid_watchdog(int(parent_pid), loop, active_stop)

        self.gateway.set_main_loop(loop)
        if start_feishu_ws:
            try:
                self.gateway.start_background(main_loop=loop)
            except Exception as exc:
                if eb is not None:
                    eb.emit("service_state", component="feishu_ws", state="error", detail=str(exc))
                _release_daemon_pidfile(pidfile_path)
                raise

        ipc_server = None
        detach_mirror = None
        if int(ipc_port) > 0:
            from deskpilot.ipc_server import LocalIpcServer
            from deskpilot.telemetry import RuntimeEventBus

            if self.event_bus is None:
                self.event_bus = RuntimeEventBus(max_events=500)
                self.gateway._event_bus = self.event_bus
                if self.llm is not None:
                    self.llm._event_bus = self.event_bus
                eb = self.event_bus
            ipc_server = LocalIpcServer(
                self,
                self.event_bus,
                port=int(ipc_port),
                auth_token=ipc_token,
                config_path=config_path,
                stop_event=active_stop,
            )
            await ipc_server.start()
        elif self.event_bus is not None:
            from deskpilot.ipc_server import attach_diagnostic_mirror

            detach_mirror = attach_diagnostic_mirror(self, self.event_bus)

        if install_signal_handlers:
            def _request_stop(*_args: object) -> None:
                loop.call_soon_threadsafe(active_stop.set)

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, _request_stop)
                except Exception:
                    pass

        vram_str = _query_process_vram_mb()
        logger.info("DeskPilot daemon running (VRAM=%s). Press Ctrl+C to stop.", vram_str)
        if eb is not None:
            eb.emit("service_state", component="daemon", state="running", detail=f"服务运行中（GPU 显存 {vram_str}）")
        try:
            await active_stop.wait()
        finally:
            if ipc_server is not None:
                await ipc_server.stop()
            if detach_mirror is not None:
                detach_mirror()
            self.gateway.stop()
            self.core.shutdown()
            _release_daemon_pidfile(pidfile_path)
            if eb is not None:
                eb.emit("service_state", component="daemon", state="stopped", detail="服务已优雅停止")
            logger.info("DeskPilot daemon stopped cleanly.")


def run_startup_check(config_path: str | None = None) -> int:
    print("=" * 68)
    print("DeskPilot Startup Self-Check (--check)")
    print("=" * 68)
    dll = default_dll_path()
    with DeskCore(dll) as core:
        wins = core.list_windows()
        tk = core.is_human_takeover()
        print(f"[OK] Native DLL: {dll} ({dll.stat().st_size / 1024:.1f} KB, windows={len(wins)}, takeover={tk.takeover})")

    try:
        cfg = load_config(config_path)
        out_root = cfg.paths.ensure_output_dirs()
        print(
            f"[OK] Config loaded: pairing_mode={cfg.is_pairing_mode}, "
            f"asr={cfg.asr.model_size}/{cfg.asr.device}/{cfg.asr.compute_type}, "
            f"deepseek_key={'set' if cfg.deepseek.api_key else 'empty'}"
        )
        print(f"[OK] Output directory ready: {out_root}")
    except ConfigLoadError as exc:
        out_root = PathsConfig().ensure_output_dirs()
        print(f"[WARN] Config not ready yet:\n{exc}")
        print(f"[OK] Output directory ready: {out_root}")

    agy_bin = shutil.which("agy")
    print(f"[INFO] agy CLI: {agy_bin or 'not found in PATH (window UIA mode available)'}")
    print(f"[OK] GPU VRAM check: {_query_process_vram_mb()}")
    print("=" * 68)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DeskPilot multi-task desktop agent daemon")
    parser.add_argument("--config", default=None, help="Path to config.toml")
    parser.add_argument("--check", action="store_true", help="Run non-blocking startup self-check and exit")
    parser.add_argument("--ipc-port", type=int, default=0, help="Enable loopback 127.0.0.1 WebSocket IPC on port (0=off)")
    parser.add_argument("--ipc-token-env", default="", help="Env var name holding IPC auth token")
    parser.add_argument("--parent-pid", type=int, default=0, help="Parent UI PID to watch; daemon exits if parent dies")
    args = parser.parse_args(argv)

    _configure_logging("INFO")
    if args.check:
        return run_startup_check(args.config)

    try:
        cfg = load_config(args.config)
        cfg.validate_feishu_credentials()
    except ConfigLoadError as exc:
        print(f"\n[配置错误]\n{exc}\n", file=sys.stderr)
        return 2

    ipc_tok = os.environ.get(args.ipc_token_env, "").strip() if args.ipc_token_env else None
    _configure_logging(cfg.feishu.log_level)
    app = DeskPilotApp(cfg)
    asyncio.run(
        app.run_forever(
            ipc_port=int(args.ipc_port),
            ipc_token=ipc_tok,
            config_path=args.config,
            parent_pid=int(args.parent_pid),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
