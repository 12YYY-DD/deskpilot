"""DeskPilot v2.0 Daemon Main Entrypoint (Devices + Computer-Use Harness + Golden Base).

Usage:
  Self-check mode:  python -X utf8 -B -s -E -m deskpilot.main --check
  Daemon mode:      python -X utf8 -B -s -E -m deskpilot.main [--ipc-port PORT --ipc-token-env ENV --parent-pid PID]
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
from uuid import uuid4

import psutil

from deskpilot.config import (
    ConfigLoadError,
    DEFAULT_CONFIG_PATH,
    DeskPilotConfig,
    PathsConfig,
    load_config,
    normalize_agent_name,
    normalize_permission_mode,
    update_permission_mode,
)
from deskpilot.core_bridge import DeskCore, default_dll_path
from deskpilot.devices.windows_desktop import WindowsDesktopDriver
from deskpilot.harness.agent_loop import CANCEL_COMMANDS, AgentRunResult, ComputerUseAgent
from deskpilot.harness.guardrail_middleware import GuardrailMiddleware
from deskpilot.harness.llm_client import HarnessLLMClient
from deskpilot.harness.memory import ConversationMemory
from deskpilot.harness.seat_lock import DesktopSeatScheduler

if TYPE_CHECKING:
    from deskpilot.gateway_feishu import IncomingMessage

logger = logging.getLogger("deskpilot")

_STATUS_EXACT: frozenset[str] = frozenset({"任务状态", "状态", "当前状态", "status", "查看状态"})
_RESET_TAKEOVER_EXACT: frozenset[str] = frozenset({"复位接管", "重置接管", "恢复自动", "解除接管", "reset"})
_PERMISSION_SHORTCUTS: dict[str, str] = {
    "完全访问": "full_access",
    "开启完全访问": "full_access",
    "自由模式": "full_access",
    "智能免批": "auto_approve",
    "开启智能免批": "auto_approve",
    "严格护栏": "strict",
    "开启严格护栏": "strict",
    "恢复护栏": "strict",
}
_PERMISSION_LABELS: dict[str, str] = {
    "strict": "🛡️ 严格护栏（全部合规硬停 + 红灯审批）",
    "auto_approve": "⚡ 智能免批（常规 UI 免批，保留合规硬停 + 高危 Shell 审批）",
    "full_access": "🔓 完全访问（跳过全部审批与启发式拦截，仅保留物理真人键鼠接管锁）",
}
_FULLSCREEN_SHOT_HINTS: frozenset[str] = frozenset(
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
    if "--check" in low or "deskpilot.main" not in low:
        return False
    return ("--ipc-port" in low) or ("-m deskpilot.main" in low)


def _terminate_orphan_process(proc: psutil.Process) -> None:
    try:
        logger.warning("[DaemonPidfile] Terminating stale orphan DeskPilot daemon pid=%d", proc.pid)
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        pass


def _acquire_daemon_pidfile(logs_dir: Path) -> Path:
    """Single-instance orphan cleanup: terminates stale --ipc-port and bare -m deskpilot.main processes."""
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

    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            pid = int(proc.info.get("pid") or 0)
            if pid <= 0 or pid in seen_pids:
                continue
            if "python" not in (proc.info.get("name") or "").lower():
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
        if int(pid_path.read_text(encoding="utf-8").strip()) == os.getpid():
            pid_path.unlink(missing_ok=True)
    except Exception:
        pass


def _configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _query_process_vram_mb() -> str:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return "n/a"
        my_pid = os.getpid()
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0].isdigit() and int(parts[0]) == my_pid:
                return f"{parts[1]} MB"
        return "0 MB"
    except Exception:
        return "n/a"


def _parse_fast_screenshot_target(text: str) -> str | None:
    """Return target hint (or '' for fullscreen) if `text` is a pure 0-token screenshot command, else None."""
    clean = (text or "").strip(" 。！!？?，,")
    if not clean:
        return None
    if clean.lower() in ("截屏", "截图", "截个屏", "截个图", "看看屏幕", "看看桌面", "screenshot", "截屏看看桌面", "截取桌面"):
        return ""
    for prefix in ("截取", "截屏", "截图"):
        if clean.startswith(prefix) and len(clean) <= 24:
            rest = clean[len(prefix) :].strip(" 一下的窗口画面")
            if not any(verb in rest for verb in ("发给", "发送", "然后", "再", "并", "帮我")):
                return rest
    return None


class DeskPilotApp:
    """DeskPilot v2.0 Orchestrator: Golden Base + WindowsDesktopDriver + ComputerUseAgent."""

    def __init__(self, config: DeskPilotConfig, *, event_bus: Any | None = None) -> None:
        from deskpilot.asr_local import LocalASR
        from deskpilot.gateway_feishu import FeishuGateway

        self.config = config
        self.event_bus = event_bus
        self.config.paths.ensure_output_dirs()

        self.core = DeskCore(default_dll_path())
        self.gateway = FeishuGateway(
            self.config,
            on_message=self.handle_incoming_message,
            event_bus=self.event_bus,
        )
        self.asr = LocalASR(self.config.asr)
        self.scheduler = DesktopSeatScheduler(self.core, gateway=self.gateway, max_bg_concurrency=4)
        self.history = ConversationMemory(max_turns=8)
        self.llm = HarnessLLMClient(self.config.deepseek, event_bus=self.event_bus)
        self.driver = WindowsDesktopDriver(self.core, self.scheduler)
        self.middleware = GuardrailMiddleware(
            self.core,
            self.gateway,
            permission_mode=self.config.agent.permission_mode,
        )

        self._active_agent: ComputerUseAgent | None = None
        self._active_task: asyncio.Task[AgentRunResult] | None = None
        self._config_path: Path | None = None
        self.step_mode: str = "auto"

    def set_permission_mode(self, mode: str, *, persist: bool = True) -> str:
        canonical = normalize_permission_mode(mode)
        self.config.agent.permission_mode = canonical
        self.middleware.permission_mode = canonical
        if persist:
            cfg_p = self._config_path or Path(os.environ.get("DESKPILOT_CONFIG", DEFAULT_CONFIG_PATH))
            if cfg_p.is_file():
                try:
                    update_permission_mode(canonical, cfg_p)
                except Exception as exc:
                    logger.warning("[DeskPilotApp] Failed persisting permission_mode: %s", exc)
        if self.event_bus is not None:
            self.event_bus.emit("agent_step", **self.get_agent_runtime_state())
        return canonical

    def set_step_mode(self, mode: str) -> str:
        norm = "step" if str(mode).strip().lower() == "step" else "auto"
        self.step_mode = norm
        if self._active_agent is not None and self._active_agent.is_running:
            self._active_agent.set_step_mode(norm)
        elif self.event_bus is not None:
            self.event_bus.emit("agent_step", **self.get_agent_runtime_state())
        return norm

    def control_active_agent(self, action: str) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        agent = self._active_agent
        if agent is None or not agent.is_running:
            return {"ok": False, "action": act, "detail": "当前没有运行中的专家任务", "state": self.get_agent_runtime_state()}
        if act == "pause":
            agent.request_pause()
        elif act == "resume":
            agent.request_resume()
        elif act == "step_once":
            agent.request_step_once()
        elif act == "stop":
            agent.request_stop()
        else:
            return {"ok": False, "action": act, "detail": f"未知控制动作：{act}", "state": agent.runtime_state()}
        return {"ok": True, "action": act, "state": agent.runtime_state()}

    def get_agent_runtime_state(self) -> dict[str, Any]:
        if self._active_agent is not None and self._active_agent.is_running:
            return self._active_agent.runtime_state()
        return {
            "run_id": "",
            "state": "idle",
            "step": 0,
            "no_progress_streak": 0,
            "pause_threshold": 4,
            "tier": "flash",
            "model": "",
            "thought": "",
            "next_tool": "",
            "next_args_brief": "",
            "last_result_brief": "",
            "effect_mad": None,
            "step_mode": self.step_mode,
            "permission_mode": self.config.agent.permission_mode,
        }

    def set_default_agent(self, default_agent: str) -> str:
        canonical = normalize_agent_name(default_agent)
        self.config.agent.default_agent = canonical
        if self.event_bus is not None:
            self.event_bus.emit(
                "service_state",
                component="agent_selector",
                state="updated",
                default_agent=canonical,
                detail=f"默认委派智能体已切换为 {canonical}",
            )
        return canonical

    async def _reply(self, owner_id: str, text: str, *, can_send_feishu: bool = True, source: str = "v2_harness") -> None:
        if can_send_feishu and owner_id:
            try:
                await self.gateway.send_text_async(owner_id, text)
                return
            except Exception:
                pass
        if self.event_bus is not None:
            self.event_bus.emit("feishu_out", msg_type="text", text=text, source=source)

    async def _run_fast_screenshot(self, target_hint: str, owner_id: str, *, can_send_feishu: bool = True) -> Path | None:
        is_explicit = bool(target_hint) and (target_hint.lower() not in _FULLSCREEN_SHOT_HINTS)
        target_hwnd = 0
        if is_explicit:
            wins = await asyncio.to_thread(self.core.list_windows)
            matched = self.driver.find_window_strict(wins, target_hint)
            if matched is not None and matched.hwnd != 0:
                target_hwnd = matched.hwnd

        if target_hwnd != 0:
            async with self.scheduler.acquire_desktop_seat(
                "fast-shot-focus", expected_hwnd=target_hwnd, wait_settled_ms=260, take_snapshot=False
            ):
                cap = await asyncio.to_thread(self.core.capture_screen, target_hwnd, None, "jpeg", 82)
        else:
            if is_explicit:
                await self._reply(
                    owner_id,
                    f"⚠️ 未找到匹配「{target_hint}」的可见窗口，已改截当前全屏画面：",
                    can_send_feishu=can_send_feishu,
                )
            cap = await asyncio.to_thread(self.core.capture_screen, 0, None, "jpeg", 82)

        saved_path: Path | None = None
        try:
            cap_dir = self.config.paths.resolved_captures_dir()
            cap_dir.mkdir(parents=True, exist_ok=True)
            saved_path = cap_dir / f"screen_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
            saved_path.write_bytes(cap.data)
        except OSError as exc:
            logger.debug("[DeskPilotApp] Failed archiving screenshot: %s", exc)

        if can_send_feishu and owner_id:
            await self.gateway.send_image_bytes_async(owner_id, cap.data)
        elif self.event_bus is not None:
            self.event_bus.emit(
                "feishu_out",
                msg_type="image",
                text=f"🖼️ 已截屏（{saved_path or '内存'}）",
                source="desktop_ui",
            )
        return saved_path

    def _spawn_agent_run(
        self,
        goal: str,
        *,
        owner_id: str,
        can_send_feishu: bool,
        initial_files: list[Path] | None = None,
    ) -> asyncio.Task[AgentRunResult]:
        # Sync driver/middleware references in case tests swapped app.core / app.gateway / app.llm
        self.driver.core = self.core
        self.driver.scheduler = self.scheduler
        self.middleware.core = self.core
        self.middleware.gateway = self.gateway if can_send_feishu else None

        agent = ComputerUseAgent(
            self.driver,
            self.llm,
            self.middleware,
            gateway=(self.gateway if can_send_feishu else None),
            event_bus=self.event_bus,
            deliverables_root=self.config.paths.resolved_deliverables_dir(),
            logs_root=self.config.paths.resolved_logs_dir(),
            step_mode=self.step_mode,
        )
        self._active_agent = agent

        async def _runner() -> AgentRunResult:
            if not self.scheduler.active_tasks and not self.scheduler.is_seat_locked:
                try:
                    await asyncio.to_thread(self.core.reset_human_takeover)
                except Exception:
                    pass
            try:
                res = await agent.run(
                    goal,
                    owner_id=(owner_id if can_send_feishu else ""),
                    default_agent=self.config.agent.default_agent,
                    recent_history=self.history.format_history(),
                    initial_files=initial_files,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("[DeskPilotApp] ComputerUseAgent crashed unexpectedly: %s", exc)
                self.history.add_turn(goal, f"[error] {exc}")
                await self._reply(
                    owner_id,
                    f"❌ 专家循环执行异常：{exc}",
                    can_send_feishu=can_send_feishu,
                )
                return AgentRunResult(
                    ok=False,
                    status="error",
                    run_id="crashed",
                    summary=str(exc),
                )

            self.history.add_turn(
                goal,
                f"[{res.status}] {res.summary}",
                files=res.deliverables,
                steerings=res.steerings,
            )
            if not res.ok and res.status not in ("human_handoff", "cancelled"):
                await self._reply(
                    owner_id,
                    f"⚠️ 任务结束（status={res.status}，步数={res.steps_taken}）：{res.summary}",
                    can_send_feishu=can_send_feishu,
                )
            return res

        task = asyncio.create_task(_runner())
        self._active_task = task
        return task

    async def _dispatch_command(
        self,
        command_text: str,
        *,
        owner_id: str,
        can_send_feishu: bool,
        image_bytes: bytes | None = None,
        source: str = "feishu",
    ) -> list[Any]:
        clean = command_text.strip(" 。！!？?，,")

        # 1. Cancel / Stop (works both mid-run and idle)
        if clean in CANCEL_COMMANDS:
            if self._active_agent is not None and self._active_agent.is_running:
                self._active_agent.inject_steering(command_text)
                await self._reply(owner_id, "⏹️ 已中止当前运行中的任务并取消挂起审批。", can_send_feishu=can_send_feishu, source=source)
                return ["cancelled"]
            cleared = self.gateway.cancel_pending_approvals("cancelled_by_owner")
            msg = f"⏹️ 已取消当前待确认任务（共 {len(cleared)} 项）。" if cleared else "⏹️ 当前没有运行中或待确认任务。"
            await self._reply(owner_id, msg, can_send_feishu=can_send_feishu, source=source)
            return ["cancelled_pending"]

        # 2. 0-Token Fast Commands (status / reset_takeover / screenshot)
        if clean.lower() in _STATUS_EXACT:
            if not self.scheduler.active_tasks and not self.scheduler.is_seat_locked:
                try:
                    await asyncio.to_thread(self.core.reset_human_takeover)
                except Exception:
                    pass
            running_note = "\n- 专家循环：运行中" if (self._active_agent and self._active_agent.is_running) else "\n- 专家循环：空闲"
            status_txt = "📊 当前状态：\n" + self.scheduler.status_summary() + running_note
            self.history.add_turn(command_text, status_txt)
            await self._reply(owner_id, status_txt, can_send_feishu=can_send_feishu, source=source)
            return ["status_sent"]

        if clean.lower() in _RESET_TAKEOVER_EXACT:
            await asyncio.to_thread(self.core.reset_human_takeover)
            rst_txt = "✅ 已复位真人物理让权标志，恢复自动调度。"
            self.history.add_turn(command_text, rst_txt)
            await self._reply(owner_id, rst_txt, can_send_feishu=can_send_feishu, source=source)
            return ["takeover_reset"]

        if clean in _PERMISSION_SHORTCUTS:
            canonical_perm = self.set_permission_mode(_PERMISSION_SHORTCUTS[clean])
            perm_txt = f"🔐 访问权限模式已切换为：{_PERMISSION_LABELS[canonical_perm]}"
            self.history.add_turn(command_text, perm_txt)
            await self._reply(owner_id, perm_txt, can_send_feishu=can_send_feishu, source=source)
            return [f"permission_{canonical_perm}"]

        shot_hint = _parse_fast_screenshot_target(command_text)
        if shot_hint is not None and image_bytes is None:
            saved = await self._run_fast_screenshot(shot_hint, owner_id, can_send_feishu=can_send_feishu)
            self.history.add_turn(command_text, f"已截屏({saved or '内存'})", files=([saved] if saved else ()))
            return ["screenshot_sent"]

        # 3. Active ComputerUseAgent running -> Live Steering 2.0 injection (non-blocking!)
        if self._active_agent is not None and self._active_agent.is_running:
            self._active_agent.inject_steering(command_text)
            await self._reply(
                owner_id,
                f"📝 已实时注入中途修改指令（已静默撤回旧待确认动作）：{command_text[:120]}",
                can_send_feishu=can_send_feishu,
                source=source,
            )
            return ["steered"]

        # 4. Save inbound image if any and spawn new ComputerUseAgent background run
        init_files: list[Path] = []
        if image_bytes:
            cap_dir = self.config.paths.resolved_captures_dir()
            cap_dir.mkdir(parents=True, exist_ok=True)
            img_path = cap_dir / f"inbound_{uuid4().hex[:8]}.png"
            img_path.write_bytes(image_bytes)
            init_files.append(img_path)

        self._spawn_agent_run(
            command_text,
            owner_id=owner_id,
            can_send_feishu=can_send_feishu,
            initial_files=init_files,
        )
        await self._reply(
            owner_id,
            f"🚀 DeskPilot v2.0 已接单执行（中途可随时发消息纠偏或发「取消」中止）：{command_text[:120]}",
            can_send_feishu=can_send_feishu,
            source=source,
        )
        return ["agent_started"]

    async def handle_incoming_message(self, msg: IncomingMessage) -> None:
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
                if self.event_bus is not None:
                    self.event_bus.emit(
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
                    "🖼️ 已收到图片。建议在飞书使用图文混排说明要做什么，例如「把这张图发给张三」。",
                )
                return

            if not command_text:
                return

            await self._dispatch_command(
                command_text,
                owner_id=owner_id,
                can_send_feishu=True,
                image_bytes=image_bytes,
                source="feishu",
            )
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
        command_text = (text or "").strip()
        if not command_text:
            return []
        if self.event_bus is not None:
            self.event_bus.emit("feishu_in", source="desktop_ui", msg_type="text", text=command_text)

        owner_id = self.config.feishu.owner_open_id if mirror_to_feishu else ""
        can_send_feishu = bool(
            mirror_to_feishu
            and owner_id
            and (
                getattr(self.gateway, "_api_client", None) is not None
                or (self.config.feishu.app_id and self.config.feishu.app_secret)
            )
        )
        return await self._dispatch_command(
            command_text,
            owner_id=owner_id,
            can_send_feishu=can_send_feishu,
            source="desktop_ui",
        )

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
        if config_path:
            self._config_path = Path(config_path)
        eb = self.event_bus
        if eb is not None:
            eb.emit("service_state", component="daemon", state="starting", detail="正在初始化 DeskPilot v2.0…")

        pidfile_path: Path | None = None
        if int(ipc_port) > 0:
            pidfile_path = _acquire_daemon_pidfile(self.config.paths.resolved_logs_dir())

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
        logger.info("DeskPilot v2.0 daemon running (VRAM=%s). Press Ctrl+C to stop.", vram_str)
        if eb is not None:
            eb.emit("service_state", component="daemon", state="running", detail=f"v2.0 运行中（GPU 显存 {vram_str}）")
        try:
            await active_stop.wait()
        finally:
            if self._active_task is not None and not self._active_task.done():
                if self._active_agent is not None:
                    self._active_agent.inject_steering("取消")
                self._active_task.cancel()
            if ipc_server is not None:
                await ipc_server.stop()
            if detach_mirror is not None:
                detach_mirror()
            self.gateway.stop()
            self.core.shutdown()
            _release_daemon_pidfile(pidfile_path)
            if eb is not None:
                eb.emit("service_state", component="daemon", state="stopped", detail="服务已优雅停止")
            logger.info("DeskPilot v2.0 daemon stopped cleanly.")


def run_startup_check(config_path: str | None = None) -> int:
    print("=" * 68)
    print("DeskPilot v2.0 Startup Self-Check (--check)")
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
    print(f"[INFO] agy CLI: {agy_bin or 'not found in PATH (v2 Computer-Use Harness ready)'}")
    print(f"[OK] GPU VRAM check: {_query_process_vram_mb()}")
    print("=" * 68)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DeskPilot v2.0 general computer-use daemon")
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
