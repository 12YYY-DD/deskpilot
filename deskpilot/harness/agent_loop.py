"""Core v2.0 General Computer-Use Agent Loop (`ComputerUseAgent`).

Key architectural mechanisms:
1. Pinned Working Memory Anchor: original goal, latest mid-run owner steerings, per-run deliverable
   directory (`outputs/deliverables/run_<ts>_<id>/`), and default agent preference are ALWAYS pinned
   at the top of every turn's prompt.
2. Sliding 2-Frame Visual Window: keeps raw `image_url` ONLY for the 2 most recent visual frames;
   older steps are compressed into crisp one-line action + effect_mad + result summaries.
3. Fast / Slow Cognitive Escalation: defaults to `flash`; automatically escalates to `pro`
   (`deepseek-v4-pro`) on 2 consecutive stagnant steps (`effect_mad < 0.8`), 2 consecutive tool
   errors, or fresh mid-run Live Steering; drops back to `flash` once unstuck.
4. Live Steering 2.0 Mailbox: owner messages arriving mid-run cancel pending approvals silently
   (`superseded`) and inject directly into the next turn; cancel commands stop cleanly.
5. 4-Dimensional Diagnostic Trace (`logs/v2_runs/<run_id>/`): writes `trace.jsonl`, `step_XX.jpg`,
   click crosshair `step_XX_click.jpg`, and `summary.json` for zero-guesswork post-run diagnosis.
"""

from __future__ import annotations

import asyncio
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
class _StepDigest:
    step: int
    tool: str
    args_brief: str
    ok: bool
    effect_mad: float | None
    result_brief: str
    jpeg_bytes: bytes = b""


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
    """Draw a high-visibility red crosshair at real screen pixel (px, py) on the observation image."""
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


class ComputerUseAgent:
    """General multimodal Tool-Calling expert agent with live steering and 4D trace diagnostics."""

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
        max_steps: int = 25,
    ) -> None:
        self.driver = driver
        self.llm = llm
        self.middleware = middleware
        self.gateway = gateway
        self.event_bus = event_bus
        self.deliverables_root = Path(deliverables_root or Path("outputs") / "deliverables")
        self.logs_root = Path(logs_root or Path("logs"))
        self.max_steps = max(1, min(int(max_steps), 40))

        self._steering_queue: asyncio.Queue[str] = asyncio.Queue()
        self._cancel_requested = False
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def inject_steering(self, text: str) -> str:
        """Inject a mid-run owner message (or cancellation) into the active agent loop."""
        clean = (text or "").strip()
        if not clean:
            return "ignored"
        stripped = clean.strip(" 。！!？?，,")
        if stripped in CANCEL_COMMANDS:
            self._cancel_requested = True
            if self.gateway is not None:
                self.gateway.cancel_pending_approvals("cancelled_by_owner")
            self._steering_queue.put_nowait(f"__CANCEL__:{clean}")
            return "cancelled"

        if self.gateway is not None:
            self.gateway.cancel_pending_approvals("superseded")
        self._steering_queue.put_nowait(clean)
        return "steered"

    def _drain_steerings(self) -> list[str]:
        items: list[str] = []
        while True:
            try:
                items.append(self._steering_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return items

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
            "2. 观察优先：默认使用 observe_screen(scope='full') 看全屏，避免漏看新弹窗；需要放大细节时可用 scope='window'。\n"
            "3. 判生效：每次点击/输入后工具都会返回 effect_mad（画面变化度）。若 effect_mad < 0.8 说明操作可能未命中或界面无反应，切勿机械重复同一坐标，应换坐标、快捷键或 run_shell。\n"
            "4. 等待加载：看到「正在进入/加载中」等过渡态时调用 wait(seconds=1.5)，不要急躁乱点。\n"
            "5. 安全底线：遇到密码输入框、扫码登录、手机确认、图形/滑块验证码或监考界面，立即调用 request_human_handoff，严禁尝试绕过。\n"
            "6. 交付核验：所有需保存/导出的产出文件优先存放在【本轮专属产出目录】内，完成时调用 finish(summary, deliverable_paths=[...]) 回传真实文件。\n"
        )

    def _build_messages(
        self,
        *,
        system_prompt: str,
        digests: list[_StepDigest],
        current_obs: ObservationFrame,
        fresh_steerings: list[str],
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]

        # Compress older steps (all except the most recent 1 step, since current_obs is frame #2)
        if len(digests) > 1:
            older_lines = []
            for d in digests[:-1]:
                mad_s = f"mad={d.effect_mad}" if d.effect_mad is not None else "mad=n/a"
                older_lines.append(
                    f"Step {d.step}: {d.tool}({d.args_brief}) -> {'OK' if d.ok else 'ERR'} ({mad_s}) | {d.result_brief[:200]}"
                )
            messages.append(
                {
                    "role": "user",
                    "content": "【更早步骤压缩摘要】\n" + "\n".join(older_lines),
                }
            )

        # Sliding 2-frame visual window: previous step frame (if available) + current frame
        if digests:
            last_d = digests[-1]
            prev_content: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": (
                        f"【上一步执行结果】Step {last_d.step}: {last_d.tool}({last_d.args_brief}) -> "
                        f"{'OK' if last_d.ok else 'ERR'} (effect_mad={last_d.effect_mad})\n{last_d.result_brief}"
                    ),
                }
            ]
            if last_d.jpeg_bytes:
                url_prev = compress_image_to_data_url(last_d.jpeg_bytes, max_side=1280, quality=80)
                if url_prev:
                    prev_content.append({"type": "image_url", "image_url": {"url": url_prev}})
            messages.append({"role": "user", "content": prev_content})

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
        cur_content: list[dict[str, Any]] = [{"type": "text", "text": cur_text}]
        cur_url = compress_image_to_data_url(current_obs.jpeg_bytes, max_side=1280, quality=80)
        if cur_url:
            cur_content.append({"type": "image_url", "image_url": {"url": cur_url}})
        messages.append({"role": "user", "content": cur_content})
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
        self._running = True
        self._drain_steerings()

        all_tools = self.driver.tool_schemas() + _harness_meta_tool_schemas()
        steerings: list[str] = []
        digests: list[_StepDigest] = []
        consecutive_stagnant = 0
        consecutive_errors = 0
        flash_calls = 0
        pro_calls = 0
        stagnant_steps = 0
        steps_taken = 0
        final_status = "max_steps"
        final_summary = f"达到最大步数上限（{self.max_steps} 步），任务未显式完结。"
        verified_deliverables: list[Path] = []

        if initial_files:
            goal = f"{goal}\n（附带本地输入文件：{', '.join(str(p) for p in initial_files)}）"

        def _append_trace(record: dict[str, Any]) -> None:
            try:
                with trace_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass

        try:
            current_obs = await self.driver.observe_screen(scope="full", include_uia=True)

            for step_idx in range(1, self.max_steps + 1):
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

                # 2. Decide Fast vs Slow cognitive tier
                escalation_reason = ""
                if fresh_steerings:
                    escalation_reason = "live_steering"
                elif consecutive_stagnant >= 2:
                    escalation_reason = f"stagnant_{consecutive_stagnant}"
                elif consecutive_errors >= 2:
                    escalation_reason = f"tool_errors_{consecutive_errors}"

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
                    digests=digests,
                    current_obs=current_obs,
                    fresh_steerings=fresh_steerings,
                )

                llm_resp = await self.llm.complete_with_tools(msgs, all_tools, tier=tier)
                if llm_resp.tier == "pro":
                    pro_calls += 1
                else:
                    flash_calls += 1

                if not llm_resp.tool_calls:
                    consecutive_errors += 1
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
                            "stagnant": False,
                            "steering_injected": fresh_steerings,
                            "elapsed_ms": round((time.perf_counter() - step_t0) * 1000.0, 1),
                        }
                    )
                    digests.append(
                        _StepDigest(
                            step=step_idx,
                            tool="no_tool",
                            args_brief="",
                            ok=False,
                            effect_mad=None,
                            result_brief=f"模型未调用工具：{llm_resp.thought[:120]}",
                            jpeg_bytes=current_obs.jpeg_bytes,
                        )
                    )
                    continue

                tc = llm_resp.tool_calls[0]
                tname = tc.name
                targs = tc.arguments

                # 3. Handle Harness Meta-Tools (`finish`, `request_human_handoff`)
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
                        # Live steering cancelled pending approval -> continue loop so next turn reads steering!
                        digests.append(
                            _StepDigest(
                                step=step_idx,
                                tool=tname,
                                args_brief=json.dumps(targs, ensure_ascii=False)[:80],
                                ok=False,
                                effect_mad=None,
                                result_brief=mv.reason,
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

                # Save red crosshair click diagnostic image
                if res.mapped_px is not None and prev_obs.jpeg_bytes:
                    try:
                        cross_jpg = _draw_click_crosshair(
                            prev_obs.jpeg_bytes, res.mapped_px[0], res.mapped_px[1], prev_obs
                        )
                        if cross_jpg:
                            (trace_dir / f"step_{step_idx:02d}_click.jpg").write_bytes(cross_jpg)
                    except OSError:
                        pass

                stagnant = res.effect_mad is not None and res.effect_mad < 0.8
                if stagnant:
                    consecutive_stagnant += 1
                    stagnant_steps += 1
                elif res.effect_mad is not None:
                    consecutive_stagnant = 0

                if not res.ok:
                    consecutive_errors += 1
                else:
                    consecutive_errors = 0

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
                        "stagnant": stagnant,
                        "steering_injected": fresh_steerings,
                        "elapsed_ms": round((time.perf_counter() - step_t0) * 1000.0, 1),
                    }
                )

                digests.append(
                    _StepDigest(
                        step=step_idx,
                        tool=tname,
                        args_brief=json.dumps(targs, ensure_ascii=False)[:80],
                        ok=res.ok,
                        effect_mad=res.effect_mad,
                        result_brief=res.summary[:1400],
                        jpeg_bytes=prev_obs.jpeg_bytes,
                    )
                )

                if res.observation is not None:
                    current_obs = res.observation

        finally:
            self._running = False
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
