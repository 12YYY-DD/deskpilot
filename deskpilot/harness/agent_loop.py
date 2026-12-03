"""Core v2.0 General Computer-Use Agent Loop (`ComputerUseAgent`, Phase 8A.2).

Key architectural mechanisms:
1. True Multi-Turn OpenAI Tool-Calling History: recent 8 steps are encoded as authentic
   `assistant(tool_calls) -> tool(tool_call_id)` pairs (up to 3500 chars each), with raw
   `image_url` attached ONLY for the 2 most recent frames.
2. Progress-Driven Loop (replaces rigid 25-step cutoff): safety ceiling `safety_max_steps=80`,
   auto-escalates to `deepseek-v4-pro` after 2 stagnant/repeated/error steps, and auto-pauses
   into `paused_no_progress` after `no_progress_pause_threshold=4` consecutive stagnant steps
   (waiting for owner resume / step_once / stop / Live Steering without killing the session).
3. Real-Time Pause / Single-Step Gate / Stop Controls: emits `agent_step` events before each
   tool execution and cleanly suspends in `waiting_step` or `paused` mode without holding SeatLock.
4. Pinned Working Memory Anchor & 4D Diagnostic Trace (`logs/v2_runs/<run_id>/`).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from PIL import Image, ImageDraw

from deskpilot.devices.base import DeviceDriver, ObservationFrame, ToolExecResult, format_uia_brief
from deskpilot.harness.guardrail_middleware import GuardrailMiddleware
from deskpilot.harness.llm_client import HarnessLLMClient, compress_image_to_data_url

if TYPE_CHECKING:
    from deskpilot.gateway_feishu import FeishuGateway

logger = logging.getLogger(__name__)

IMAGE_SUFFIXES: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"})
CANCEL_COMMANDS: frozenset[str] = frozenset(
    {"取消", "算了", "别发了", "不用发了", "不发了", "停止", "中止", "中止任务", "取消任务"}
)
_REPEATED_WARNING = (
    "\n⚠️ 检测到重复相同操作且无新进展，严禁再次重复，请立刻进入下一步或换策略！"
)
_CURSOR_NAV_KEYS: frozenset[str] = frozenset(
    {"end", "home", "up", "down", "left", "right", "tab", "pageup", "pagedown", "ctrl+end", "ctrl+home"}
)


@dataclass(slots=True)
class AgentRunResult:
    ok: bool
    status: str  # "finished" | "human_handoff" | "cancelled" | "max_steps" | "error"
    run_id: str
    summary: str
    steps_taken: int = 0
    flash_calls: int = 0
    pro_calls: int = 0
    stagnant_steps: int = 0
    steering_count: int = 0
    deliverables: list[Path] = field(default_factory=list)
    steerings: list[str] = field(default_factory=list)
    trace_dir: Path | None = None


@dataclass(slots=True)
class _StepRecord:
    step: int
    tool_call_id: str
    thought: str
    tool: str
    args: dict[str, Any]
    args_brief: str
    ok: bool
    effect_mad: float | None
    result_full: str
    jpeg_bytes: bytes = b""
    call_sig: str = ""
    output_hash: str = ""
    mapped_px: tuple[int, int] | None = None
    local_mad: float | None = None


def _harness_meta_tool_schemas() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "finish",
                "description": (
                    "当任务已彻底完成且交付物已落盘验证后调用。deliverable_paths 填入本次生成的真实本地文件绝对路径，系统会自动回传给主人。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string", "description": "面向主人的简明完成总结"},
                        "deliverable_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "本次生成的真实本地文件路径列表（如图片、文档、导出文件）",
                        },
                    },
                    "required": ["summary"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "request_human_handoff",
                "description": "遇到密码登录、验证码、扫码确认、手机二次确认或无法绕过的风控界面时主动调用，0点击停机交由主人接管。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reason": {"type": "string", "description": "需要人工介入的具体原因"},
                    },
                    "required": ["reason"],
                },
            },
        },
    ]


def _draw_click_crosshair(jpeg_bytes: bytes, px: int, py: int, obs: ObservationFrame) -> bytes:
    if not jpeg_bytes:
        return b""
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            canvas = img.convert("RGB")
            w, h = canvas.size
            lx = max(0, min(w - 1, int(round((px - obs.origin_x) * (w / float(max(1, obs.width)))))))
            ly = max(0, min(h - 1, int(round((py - obs.origin_y) * (h / float(max(1, obs.height)))))))
            draw = ImageDraw.Draw(canvas)
            r = 18
            draw.ellipse((lx - r, ly - r, lx + r, ly + r), outline=(239, 68, 68), width=3)
            draw.line((lx - 26, ly, lx + 26, ly), fill=(239, 68, 68), width=3)
            draw.line((lx, ly - 26, lx, ly + 26), fill=(239, 68, 68), width=3)
            out = io.BytesIO()
            canvas.save(out, format="JPEG", quality=85)
            return out.getvalue()
    except Exception:
        return jpeg_bytes


def _canonical_call_sig(tool_name: str, args: dict[str, Any]) -> str:
    try:
        canon = json.dumps(args, sort_keys=True, ensure_ascii=False)
    except Exception:
        canon = str(args)
    return f"{tool_name}:{canon}"


def _short_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", errors="ignore")).hexdigest()[:16]


class ComputerUseAgent:
    """Progress-driven multimodal Tool-Calling expert agent with live pause/step controls."""

    def __init__(
        self,
        driver: DeviceDriver,
        llm: HarnessLLMClient,
        middleware: GuardrailMiddleware,
        *,
        gateway: FeishuGateway | None = None,
        event_bus: Any | None = None,
        deliverables_root: Path | None = None,
        logs_root: Path | None = None,
        safety_max_steps: int = 80,
        max_steps: int | None = None,
        no_progress_pause_threshold: int = 4,
        step_mode: str = "auto",
    ) -> None:
        self.driver = driver
        self.llm = llm
        self.middleware = middleware
        self.gateway = gateway
        self.event_bus = event_bus
        self.deliverables_root = Path(deliverables_root or Path("outputs") / "deliverables")
        self.logs_root = Path(logs_root or Path("logs"))
        effective_max = safety_max_steps if max_steps is None else max_steps
        self.safety_max_steps = max(1, min(int(effective_max), 200))
        self.no_progress_pause_threshold = max(2, int(no_progress_pause_threshold))

        self._step_mode: str = "step" if str(step_mode).strip().lower() == "step" else "auto"
        self._steering_queue: asyncio.Queue[str] = asyncio.Queue()
        self._cancel_requested = False
        self._pause_requested = False
        self._running = False
        self._gate_event = asyncio.Event()
        self._gate_decision = ""

        self._runtime_state: dict[str, Any] = {
            "run_id": "",
            "state": "idle",
            "step": 0,
            "no_progress_streak": 0,
            "pause_threshold": self.no_progress_pause_threshold,
            "tier": "flash",
            "model": "",
            "thought": "",
            "next_tool": "",
            "next_args_brief": "",
            "last_result_brief": "",
            "effect_mad": None,
            "step_mode": self._step_mode,
            "permission_mode": str(getattr(self.middleware, "permission_mode", "strict")),
        }

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def step_mode(self) -> str:
        return self._step_mode

    def runtime_state(self) -> dict[str, Any]:
        return dict(self._runtime_state)

    def set_step_mode(self, mode: str) -> str:
        norm = "step" if str(mode).strip().lower() == "step" else "auto"
        self._step_mode = norm
        self._runtime_state["step_mode"] = norm
        if norm == "auto" and self._runtime_state.get("state") == "waiting_step":
            self.request_resume()
        else:
            self._emit_agent_step()
        return norm

    def request_pause(self) -> None:
        self._pause_requested = True

    def request_resume(self) -> None:
        self._pause_requested = False
        self._gate_decision = "resume"
        self._gate_event.set()

    def request_step_once(self) -> None:
        self._gate_decision = "step_once"
        self._gate_event.set()

    def request_stop(self) -> None:
        self._cancel_requested = True
        self._pause_requested = False
        if self.gateway is not None:
            self.gateway.cancel_pending_approvals("cancelled_by_owner")
        self._gate_decision = "stop"
        self._gate_event.set()

    def inject_steering(self, text: str) -> str:
        clean = (text or "").strip()
        if not clean:
            return "ignored"
        stripped = clean.strip(" 。！!？?，,")
        if stripped in CANCEL_COMMANDS:
            self.request_stop()
            self._steering_queue.put_nowait(f"__CANCEL__:{clean}")
            return "cancelled"

        if self.gateway is not None:
            self.gateway.cancel_pending_approvals("superseded")
        self._steering_queue.put_nowait(clean)
        self._pause_requested = False
        self._gate_decision = "steering"
        self._gate_event.set()
        self._emit_agent_step(last_result_brief=f"📝 已收到实时纠偏，即将转向：{clean[:120]}")
        return "steered"

    def _emit_agent_step(self, **updates: Any) -> None:
        self._runtime_state.update(updates)
        self._runtime_state["step_mode"] = self._step_mode
        self._runtime_state["permission_mode"] = str(getattr(self.middleware, "permission_mode", "strict"))
        if self.event_bus is not None:
            self.event_bus.emit("agent_step", **self._runtime_state)

    async def _wait_for_gate(self, wait_state: str) -> str:
        if self._cancel_requested:
            return "stop"
        if wait_state != "waiting_step" and not self._steering_queue.empty():
            return "steering"
        self._gate_event.clear()
        self._gate_decision = ""
        self._emit_agent_step(state=wait_state)
        await self._gate_event.wait()
        dec = self._gate_decision
        self._gate_event.clear()
        return dec

    def _drain_steerings(self) -> list[str]:
        items: list[str] = []
        while True:
            try:
                items.append(self._steering_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return items

    def _is_no_progress(
        self,
        *,
        tool_name: str,
        args: dict[str, Any],
        call_sig: str,
        output_hash: str,
        res: ToolExecResult,
        prev_record: _StepRecord | None,
    ) -> tuple[bool, bool]:
        """Return (stagnant, repeated_same_call_or_output)."""
        if not res.ok:
            return True, False
        repeated = False
        if prev_record is not None:
            if call_sig and prev_record.call_sig == call_sig:
                repeated = True
            elif (
                tool_name in ("run_shell", "read_text_file")
                and output_hash
                and prev_record.tool == tool_name
                and prev_record.output_hash == output_hash
            ):
                repeated = True
        if repeated:
            return True, True

        if tool_name == "keyboard_hotkey":
            combo = "+".join(str(k).strip().lower() for k in (args.get("keys") or []) if str(k).strip())
            if combo in _CURSOR_NAV_KEYS:
                return False, False
            if res.effect_mad is not None and res.effect_mad < 0.5:
                return True, False
            return False, False

        if tool_name == "mouse_click":
            if res.local_mad is not None and res.local_mad >= 0.4:
                return False, False
            if prev_record is None or prev_record.tool != "mouse_click":
                return False, False
            if (res.effect_mad is not None and res.effect_mad < 0.5) and (res.local_mad or 0.0) < 0.4:
                return True, False
            return False, False

        if tool_name in ("mouse_scroll", "mouse_drag", "keyboard_input", "paste_files", "wait"):
            if res.effect_mad is not None and res.effect_mad < 0.5:
                return True, False
        return False, False

    def _build_system_prompt(
        self,
        *,
        goal: str,
        steerings: list[str],
        run_deliverables_dir: Path,
        default_agent: str,
        recent_history: str,
    ) -> str:
        steer_block = (
            "\n".join(f"- {idx}. {s}" for idx, s in enumerate(steerings, start=1))
            if steerings
            else "（暂无）"
        )
        hist_block = f"\n【近期历史摘要】\n{recent_history}\n" if recent_history else ""
        return (
            "你是 DeskPilot v2.0 通用电子设备操作专家。你通过观察屏幕画面与调用纯粹原子工具，像真人一样自然完成任意软件任务。\n\n"
            "=== 置顶工作记忆锚点（最高优先级，始终遵守）===\n"
            f"【原始目标】{goal}\n"
            f"【主人中途修改/纠偏要求（最新优先，覆盖旧要求）】\n{steer_block}\n"
            f"【本轮专属产出目录】{run_deliverables_dir}\n"
            f"【当前默认偏好智能体】{default_agent}\n"
            f"{hist_block}\n"
            "=== 核心操作规范 ===\n"
            "1. 坐标系：所有鼠标工具的 x、y 均为当前观察画面的 0..1000 归一化坐标（左上角 0,0，右下角 1000,1000）。\n"
            "2. 读长文件：读取本地文本/Markdown/JSON/代码文件时优先用 read_text_file(path, offset, max_chars) 分页读取，不要用 run_shell 反复截断重读。\n"
            "3. 判生效与防循环：每次点击/输入都会返回 effect_mad；严禁重复执行完全相同的命令或点击无效坐标。\n"
            "4. 编辑器定位与输入：在编辑器/文档追加或写入文字时，优先直接调用 keyboard_input(text=..., x=..., y=...) 一步定位并输入，或在点击/Ctrl+End 定位光标后立即调用 keyboard_input 写入；放光标/移动光标的全屏 effect_mad 天然接近 0，切勿因 effect_mad 很小而反复原地重点击。\n"
            "5. 等待加载：看到「正在进入/加载中」等过渡态时调用 wait(seconds=1.5)，不要急躁乱点。\n"
            "6. 安全底线：遇到密码输入框、扫码登录、手机确认、图形/滑块验证码或监考界面，立即调用 request_human_handoff。\n"
            "7. 交付核验：所有需保存/导出的产出文件优先存放在【本轮专属产出目录】内，完成时调用 finish(summary, deliverable_paths=[...])。\n"
        )

    def _build_messages(
        self,
        *,
        system_prompt: str,
        records: list[_StepRecord],
        current_obs: ObservationFrame,
        fresh_steerings: list[str],
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]

        # 1. Always place an opening `user` message right after `system` when `records` is non-empty
        #    so every turn strictly obeys: system -> user -> (assistant(tool_calls) -> tool)* -> user
        if len(records) > 8:
            older_lines = []
            for r in records[:-8]:
                mad_s = f"mad={r.effect_mad}" if r.effect_mad is not None else "mad=n/a"
                older_lines.append(
                    f"Step {r.step}: {r.tool}({r.args_brief}) -> {'OK' if r.ok else 'ERR'} ({mad_s}) | {r.result_full[:180]}"
                )
            messages.append(
                {
                    "role": "user",
                    "content": "【更早步骤压缩摘要】\n" + "\n".join(older_lines),
                }
            )
        elif records:
            messages.append(
                {
                    "role": "user",
                    "content": "请按系统工作记忆锚点中的目标与最新要求继续执行。",
                }
            )

        # 2. Authentic OpenAI multi-turn `assistant(tool_calls) -> tool(tool_call_id)` for recent 8 steps
        recent_records = records[-8:]
        for r in recent_records:
            if r.tool:
                messages.append(
                    {
                        "role": "assistant",
                        "content": r.thought or "",
                        "tool_calls": [
                            {
                                "id": r.tool_call_id,
                                "type": "function",
                                "function": {
                                    "name": r.tool,
                                    "arguments": json.dumps(r.args, ensure_ascii=False),
                                },
                            }
                        ],
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": r.tool_call_id,
                        "content": r.result_full[:6500],
                    }
                )
            else:
                messages.append({"role": "assistant", "content": r.thought or ""})
                messages.append({"role": "user", "content": r.result_full[:400]})

        # 3. Sliding 2-frame visual window: attach previous frame (if any) + current frame
        user_parts: list[dict[str, Any]] = []
        if recent_records and recent_records[-1].jpeg_bytes:
            prev_url = compress_image_to_data_url(recent_records[-1].jpeg_bytes, max_side=1280, quality=80)
            if prev_url:
                user_parts.append({"type": "text", "text": f"【上一帧画面（Step {recent_records[-1].step} 执行前）】"})
                user_parts.append({"type": "image_url", "image_url": {"url": prev_url}})

        uia_brief = format_uia_brief(current_obs.uia_elements, current_obs, limit=40)
        cur_text = (
            f"【当前最新画面】scope={current_obs.scope} | 窗口={current_obs.window_title} | "
            f"分辨率={current_obs.width}x{current_obs.height} | UIA控件数={len(current_obs.uia_elements)}\n"
            f"【当前可见 UIA 控件及归一化坐标】\n{uia_brief}"
        )
        if fresh_steerings:
            cur_text += (
                "\n\n🚨【主人刚刚发来最新实时修改/纠偏指令，请立即按此转向执行】：\n"
                + "\n".join(f"> {s}" for s in fresh_steerings)
            )
        user_parts.append({"type": "text", "text": cur_text})
        cur_url = compress_image_to_data_url(current_obs.jpeg_bytes, max_side=1280, quality=80)
        if cur_url:
            user_parts.append({"type": "image_url", "image_url": {"url": cur_url}})
        messages.append({"role": "user", "content": user_parts})
        return messages

    async def _deliver_verified_artifacts(
        self,
        summary: str,
        raw_paths: list[str],
        owner_id: str,
    ) -> list[Path]:
        verified: list[Path] = []
        seen: set[str] = set()
        for raw in raw_paths:
            p = Path(str(raw).strip())
            key = str(p).lower()
            if p.is_file() and key not in seen:
                seen.add(key)
                verified.append(p)

        text_out = f"✅ 任务完成：{summary}"
        if verified:
            text_out += "\n📎 已核验交付产物：" + "、".join(p.name for p in verified)

        if self.gateway is not None and owner_id:
            try:
                await self.gateway.send_text_async(owner_id, text_out)
                for p in verified:
                    if p.suffix.lower() in IMAGE_SUFFIXES:
                        await self.gateway.send_image_bytes_async(owner_id, p.read_bytes())
                    else:
                        await self.gateway.send_file_path_async(owner_id, p)
            except Exception as exc:
                logger.warning("[ComputerUseAgent] Delivering artifacts to Feishu failed: %s", exc)
        elif self.event_bus is not None:
            self.event_bus.emit(
                "feishu_out",
                msg_type="text",
                text=text_out,
                source="v2_harness",
                deliverables=[str(p) for p in verified],
            )
        return verified

    async def _notify_pause(self, owner_id: str, text: str) -> None:
        if self.gateway is not None and owner_id:
            try:
                await self.gateway.send_text_async(owner_id, text)
                return
            except Exception:
                pass
        if self.event_bus is not None:
            self.event_bus.emit("feishu_out", msg_type="text", text=text, source="v2_harness")

    async def run(
        self,
        goal: str,
        *,
        owner_id: str = "",
        default_agent: str = "antigravity",
        recent_history: str = "",
        initial_files: list[Path] | None = None,
    ) -> AgentRunResult:
        ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_id = f"run_{ts_str}_{uuid4().hex[:6]}"
        run_deliverables_dir = self.deliverables_root / run_id
        run_deliverables_dir.mkdir(parents=True, exist_ok=True)
        trace_dir = self.logs_root / "v2_runs" / run_id
        trace_dir.mkdir(parents=True, exist_ok=True)
        trace_file = trace_dir / "trace.jsonl"

        self._cancel_requested = False
        self._pause_requested = False
        self._running = True
        self._gate_event.clear()
        self._drain_steerings()

        all_tools = self.driver.tool_schemas() + _harness_meta_tool_schemas()
        steerings: list[str] = []
        records: list[_StepRecord] = []
        no_progress_streak = 0
        flash_calls = 0
        pro_calls = 0
        stagnant_steps = 0
        steps_taken = 0
        last_result_brief = ""
        final_status = "max_steps"
        final_summary = f"达到安全防爆上限（{self.safety_max_steps} 步），任务未显式完结。"
        verified_deliverables: list[Path] = []

        if initial_files:
            goal = f"{goal}\n（附带本地输入文件：{', '.join(str(p) for p in initial_files)}）"

        def _append_trace(record: dict[str, Any]) -> None:
            try:
                with trace_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass

        self._emit_agent_step(
            run_id=run_id,
            state="running",
            step=0,
            no_progress_streak=0,
            pause_threshold=self.no_progress_pause_threshold,
            tier="flash",
            model="",
            thought="正在观察初始画面…",
            next_tool="",
            next_args_brief="",
            last_result_brief="",
            effect_mad=None,
        )

        try:
            current_obs = await self.driver.observe_screen(scope="full", include_uia=True)

            for step_idx in range(1, self.safety_max_steps + 1):
                steps_taken = step_idx
                step_t0 = time.perf_counter()

                # 1. Drain Live Steering mailbox
                raw_inbox = self._drain_steerings()
                fresh_steerings: list[str] = []
                for item in raw_inbox:
                    if item.startswith("__CANCEL__:"):
                        self._cancel_requested = True
                    else:
                        fresh_steerings.append(item)
                        steerings.append(item)
                        no_progress_streak = 0

                if self._cancel_requested:
                    final_status = "cancelled"
                    final_summary = "主人已取消当前任务。"
                    break

                # Save step observation image for 4D diagnosis
                try:
                    if current_obs.jpeg_bytes:
                        (trace_dir / f"step_{step_idx:02d}.jpg").write_bytes(current_obs.jpeg_bytes)
                except OSError:
                    pass

                # 2. Fast vs Slow cognitive tier routing
                escalation_reason = ""
                if fresh_steerings:
                    escalation_reason = "live_steering"
                elif no_progress_streak >= 2:
                    escalation_reason = f"no_progress_{no_progress_streak}"

                tier = "pro" if escalation_reason else "flash"
                sys_prompt = self._build_system_prompt(
                    goal=goal,
                    steerings=steerings,
                    run_deliverables_dir=run_deliverables_dir,
                    default_agent=default_agent,
                    recent_history=recent_history,
                )
                msgs = self._build_messages(
                    system_prompt=sys_prompt,
                    records=records,
                    current_obs=current_obs,
                    fresh_steerings=fresh_steerings,
                )

                llm_resp = await self.llm.complete_with_tools(msgs, all_tools, tier=tier)
                if llm_resp.tier == "pro":
                    pro_calls += 1
                else:
                    flash_calls += 1

                if self._cancel_requested:
                    final_status = "cancelled"
                    final_summary = "主人已停止当前任务。"
                    break

                # Preempt stale LLM tool call if owner injected a Live Steering message while LLM was thinking!
                if not self._steering_queue.empty():
                    no_progress_streak = 0
                    continue

                if not llm_resp.tool_calls:
                    no_progress_streak += 1
                    stagnant_steps += 1
                    last_result_brief = f"模型未调用工具：{llm_resp.thought[:160]}"
                    self._emit_agent_step(
                        state="running",
                        step=step_idx,
                        no_progress_streak=no_progress_streak,
                        tier=llm_resp.tier,
                        model=llm_resp.model,
                        thought=llm_resp.thought[:300],
                        next_tool="",
                        next_args_brief="",
                        last_result_brief=last_result_brief,
                        effect_mad=None,
                    )
                    _append_trace(
                        {
                            "step": step_idx,
                            "scope": current_obs.scope,
                            "model_tier": llm_resp.tier,
                            "escalation_reason": escalation_reason,
                            "thought": llm_resp.thought[:300],
                            "tool": "",
                            "args": {},
                            "mapped_px": None,
                            "guardrail_verdict": "none",
                            "effect_mad": None,
                            "stagnant": True,
                            "steering_injected": fresh_steerings,
                            "elapsed_ms": round((time.perf_counter() - step_t0) * 1000.0, 1),
                        }
                    )
                    records.append(
                        _StepRecord(
                            step=step_idx,
                            tool_call_id=f"no_tool_{step_idx}",
                            thought=llm_resp.thought,
                            tool="",
                            args={},
                            args_brief="",
                            ok=False,
                            effect_mad=None,
                            result_full="未调用任何工具。请调用设备原子工具、finish 或 request_human_handoff。",
                            jpeg_bytes=current_obs.jpeg_bytes,
                        )
                    )
                    if no_progress_streak >= self.no_progress_pause_threshold:
                        if not self._steering_queue.empty():
                            no_progress_streak = 0
                            continue
                        await self._notify_pause(
                            owner_id,
                            f"⏸️ 连续 {no_progress_streak} 步无进展已自动暂停，请发提示纠偏或点击「继续 / 单步放行 / 停止任务」。",
                        )
                        dec = await self._wait_for_gate("paused_no_progress")
                        if dec == "stop" or self._cancel_requested:
                            final_status = "cancelled"
                            final_summary = "主人已停止暂停中的任务。"
                            break
                        if dec == "step_once":
                            self._pause_requested = True
                        no_progress_streak = 0
                    continue

                tc = llm_resp.tool_calls[0]
                tname = tc.name
                targs = tc.arguments
                args_brief = json.dumps(targs, ensure_ascii=False)[:140]

                # Emit pre-execution `agent_step` so Qt6 panel shows real-time thought & next tool BEFORE acting!
                self._emit_agent_step(
                    state="running",
                    step=step_idx,
                    no_progress_streak=no_progress_streak,
                    tier=llm_resp.tier,
                    model=llm_resp.model,
                    thought=llm_resp.thought[:300],
                    next_tool=tname,
                    next_args_brief=args_brief,
                    last_result_brief=last_result_brief,
                    effect_mad=(records[-1].effect_mad if records else None),
                )

                # Pause / Single-Step Gate BEFORE tool execution (never holds SeatLock)
                if self._step_mode == "step" or self._pause_requested:
                    gate_state = "waiting_step" if self._step_mode == "step" else "paused"
                    dec = await self._wait_for_gate(gate_state)
                    if dec == "stop" or self._cancel_requested:
                        final_status = "cancelled"
                        final_summary = "主人已停止当前任务。"
                        break
                    if dec == "steering":
                        continue
                    self._emit_agent_step(state="running")

                # 3. Harness Meta-Tools (`finish`, `request_human_handoff`)
                if tname == "finish":
                    fin_sum = str(targs.get("summary") or llm_resp.thought or "任务已完成").strip()
                    raw_delivs = targs.get("deliverable_paths") or []
                    if not isinstance(raw_delivs, list):
                        raw_delivs = []
                    verified_deliverables = await self._deliver_verified_artifacts(
                        fin_sum, [str(x) for x in raw_delivs], owner_id
                    )
                    final_status = "finished"
                    final_summary = fin_sum
                    _append_trace(
                        {
                            "step": step_idx,
                            "scope": current_obs.scope,
                            "model_tier": llm_resp.tier,
                            "escalation_reason": escalation_reason,
                            "thought": llm_resp.thought[:300],
                            "tool": "finish",
                            "args": targs,
                            "mapped_px": None,
                            "guardrail_verdict": "green_light",
                            "effect_mad": None,
                            "stagnant": False,
                            "steering_injected": fresh_steerings,
                            "elapsed_ms": round((time.perf_counter() - step_t0) * 1000.0, 1),
                        }
                    )
                    break

                if tname == "request_human_handoff":
                    h_reason = str(targs.get("reason") or "需要主人人工接管").strip()
                    await self.middleware._push_handoff_alert(h_reason, current_obs, owner_id)
                    final_status = "human_handoff"
                    final_summary = h_reason
                    _append_trace(
                        {
                            "step": step_idx,
                            "scope": current_obs.scope,
                            "model_tier": llm_resp.tier,
                            "escalation_reason": escalation_reason,
                            "thought": llm_resp.thought[:300],
                            "tool": "request_human_handoff",
                            "args": targs,
                            "mapped_px": None,
                            "guardrail_verdict": "human_handoff",
                            "effect_mad": None,
                            "stagnant": False,
                            "steering_injected": fresh_steerings,
                            "elapsed_ms": round((time.perf_counter() - step_t0) * 1000.0, 1),
                        }
                    )
                    break

                # 4. Layer 4 GuardrailMiddleware check BEFORE executing device tool
                mv = await self.middleware.check_before_tool(
                    run_id,
                    step_idx,
                    tname,
                    targs,
                    current_obs,
                    owner_id=owner_id,
                )
                if not mv.allowed:
                    _append_trace(
                        {
                            "step": step_idx,
                            "scope": current_obs.scope,
                            "model_tier": llm_resp.tier,
                            "escalation_reason": escalation_reason,
                            "thought": llm_resp.thought[:300],
                            "tool": tname,
                            "args": targs,
                            "mapped_px": None,
                            "guardrail_verdict": mv.status,
                            "effect_mad": None,
                            "stagnant": False,
                            "steering_injected": fresh_steerings,
                            "elapsed_ms": round((time.perf_counter() - step_t0) * 1000.0, 1),
                        }
                    )
                    if mv.status == "superseded":
                        records.append(
                            _StepRecord(
                                step=step_idx,
                                tool_call_id=tc.id,
                                thought=llm_resp.thought,
                                tool=tname,
                                args=targs,
                                args_brief=args_brief,
                                ok=False,
                                effect_mad=None,
                                result_full=mv.reason,
                                jpeg_bytes=current_obs.jpeg_bytes,
                            )
                        )
                        continue
                    if mv.status == "human_handoff":
                        final_status = "human_handoff"
                        final_summary = mv.reason
                        break
                    final_status = "cancelled"
                    final_summary = mv.reason
                    break

                # 5. Execute atomic device tool
                prev_obs = current_obs
                try:
                    res: ToolExecResult = await self.driver.execute_tool(tname, targs)
                except Exception as exc:
                    res = ToolExecResult(ok=False, summary=f"工具执行异常：{exc}")

                if res.mapped_px is not None and prev_obs.jpeg_bytes:
                    try:
                        cross_jpg = _draw_click_crosshair(
                            prev_obs.jpeg_bytes, res.mapped_px[0], res.mapped_px[1], prev_obs
                        )
                        if cross_jpg:
                            (trace_dir / f"step_{step_idx:02d}_click.jpg").write_bytes(cross_jpg)
                    except OSError:
                        pass

                call_sig = _canonical_call_sig(tname, targs)
                out_hash = _short_hash(res.summary) if tname in ("run_shell", "read_text_file") else ""
                prev_rec = records[-1] if records else None
                stagnant, repeated = self._is_no_progress(
                    tool_name=tname,
                    args=targs,
                    call_sig=call_sig,
                    output_hash=out_hash,
                    res=res,
                    prev_record=prev_rec,
                )

                result_text = res.summary[:6400]
                if repeated:
                    result_text += _REPEATED_WARNING

                if stagnant:
                    no_progress_streak += 1
                    stagnant_steps += 1
                else:
                    no_progress_streak = 0

                last_result_brief = result_text[:200]
                _append_trace(
                    {
                        "step": step_idx,
                        "scope": prev_obs.scope,
                        "model_tier": llm_resp.tier,
                        "escalation_reason": escalation_reason,
                        "thought": llm_resp.thought[:300],
                        "tool": tname,
                        "args": targs,
                        "mapped_px": list(res.mapped_px) if res.mapped_px else None,
                        "guardrail_verdict": mv.status,
                        "effect_mad": res.effect_mad,
                        "local_mad": res.local_mad,
                        "stagnant": stagnant,
                        "steering_injected": fresh_steerings,
                        "elapsed_ms": round((time.perf_counter() - step_t0) * 1000.0, 1),
                    }
                )

                records.append(
                    _StepRecord(
                        step=step_idx,
                        tool_call_id=tc.id,
                        thought=llm_resp.thought,
                        tool=tname,
                        args=targs,
                        args_brief=args_brief,
                        ok=res.ok,
                        effect_mad=res.effect_mad,
                        result_full=result_text,
                        jpeg_bytes=prev_obs.jpeg_bytes,
                        call_sig=call_sig,
                        output_hash=out_hash,
                        mapped_px=res.mapped_px,
                        local_mad=res.local_mad,
                    )
                )

                if res.observation is not None:
                    current_obs = res.observation

                # 6. Progress-driven auto-pause (after reaching threshold, pause instead of killing!)
                if no_progress_streak >= self.no_progress_pause_threshold:
                    if not self._steering_queue.empty():
                        no_progress_streak = 0
                        continue
                    await self._notify_pause(
                        owner_id,
                        (
                            f"⏸️ 连续无进展（{no_progress_streak}/{self.no_progress_pause_threshold}）已自动暂停，"
                            "请发提示纠偏，或在桌面端点击「继续 / 单步放行 / 停止任务」。"
                        ),
                    )
                    dec = await self._wait_for_gate("paused_no_progress")
                    if dec == "stop" or self._cancel_requested:
                        final_status = "cancelled"
                        final_summary = "主人已停止无进展暂停中的任务。"
                        break
                    if dec == "step_once":
                        self._pause_requested = True
                    no_progress_streak = 0

        finally:
            self._running = False
            self._emit_agent_step(
                state="idle",
                no_progress_streak=0,
                next_tool="",
                next_args_brief="",
                last_result_brief=final_summary[:200],
            )
            summary_payload = {
                "run_id": run_id,
                "goal": goal,
                "status": final_status,
                "summary": final_summary,
                "steps_taken": steps_taken,
                "flash_calls": flash_calls,
                "pro_calls": pro_calls,
                "stagnant_steps": stagnant_steps,
                "steering_count": len(steerings),
                "steerings": steerings,
                "deliverables": [str(p) for p in verified_deliverables],
                "deliverables_dir": str(run_deliverables_dir),
            }
            try:
                (trace_dir / "summary.json").write_text(
                    json.dumps(summary_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except OSError:
                pass

        return AgentRunResult(
            ok=(final_status == "finished"),
            status=final_status,
            run_id=run_id,
            summary=final_summary,
            steps_taken=steps_taken,
            flash_calls=flash_calls,
            pro_calls=pro_calls,
            stagnant_steps=stagnant_steps,
            steering_count=len(steerings),
            deliverables=verified_deliverables,
            steerings=steerings,
            trace_dir=trace_dir,
        )
