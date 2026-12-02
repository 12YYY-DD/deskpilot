"""Layer 2: DeepSeek Three-Tier Async LLM Client (reasoner / chat / flash).

Design invariants:
1. Tier 1 (`plan_or_reason` -> `deepseek-reasoner`):
   - NEVER sends `temperature` or `top_p` (DeepSeek R1 rejects or ignores sampling params).
   - Strictly strips `reasoning_content` from all input history messages to prevent HTTP 400.
2. Tier 2 (`step_action` & `split_intents` -> `deepseek-chat`):
   - Uses a fixed, concise constant system prompt to maximize DeepSeek automatic KV prefix cache hits.
   - Outputs structured JSON action decisions directly referencing Layer 1 UIA element IDs.
3. Tier 3 (`inspect_image` -> `flash_model` / optional vision endpoint):
   - Compresses images via Pillow (longest side <= 1280 px, JPEG quality 78) to base64 Data URL.
   - Gracefully degrades if the remote model/endpoint does not support `image_url` or fails,
     returning a structured fallback hint instead of crashing the calling task.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import ntpath
import re
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from openai import AsyncOpenAI
from PIL import Image

from deskpilot.config import DeepSeekConfig
from deskpilot.core_bridge import UIElement

logger = logging.getLogger(__name__)

# Fixed concise system prompt for Layer 2 step_action to maximize DeepSeek KV prefix cache hit rate
STEP_ACTION_SYSTEM_PROMPT = (
    "你是 DeskPilot 桌面执行员。每步你会同时看到当前活跃窗口的 UIA 控件列表与带 C++ [id] 框及 0.1~0.9 坐标标尺网格的实时截图，请输出严格 JSON 单步动作。\n"
    "允许的 action.type：\n"
    "- 左手键鼠：click, right_click, double_click, set_slider, drag, scroll, clear_input, paste_text, paste_files, key, hotkey, capture_window, wait\n"
    "  paste_text 支持可选字段 \"replace\":true，先 Ctrl+A 全选输入框原有文字，再原子粘贴覆盖，适用于另存为文件名框或地址栏。\n"
    "- 右手受控终端：shell（PowerShell 命令，受第 4 层红绿灯守门）\n"
    "- 控制流：done, handoff\n"
    "规则：\n"
    "1. 始终以实时截图的真实几何画面为准（当 UIA 名称与画面图标不符、或网页图片/自绘控件不在 UIA 列表中时，直接依据截图决策）。\n"
    "2. 所有鼠标动作（click / right_click / double_click / scroll）均统一支持 element_id 或截图上的 0.1~0.9 比例坐标（rx, ry）；"
    "drag 支持 (rx1, ry1, rx2, ry2) 或像素坐标 (x1, y1, x2, y2)；set_slider 支持 element_id 与 percent(0~100)；paste_files 支持 paths 数组。\n"
    "3. 右键菜单中点击目标菜单项。系统「另存为」(#32770) 对话框若有补充上下文指定的下载/保存目录，严禁直接回车保存到默认旧文件夹。"
    "保留原文件名扩展名（如 .jpg/.png/.pdf），先对「文件名:」Edit 执行 "
    '{"type":"paste_text","element_id":<文件名Edit的id>,"text":"<专属目录绝对路径>\\\\<文件名>","replace":true}。'
    "没有 element_id 时改用文件名框截图比例坐标 rx, ry。下一步核对框内完整路径后再按 {\"type\":\"key\",\"key\":\"enter\"} 或点击「保存(S)」。\n"
    "4. 输入覆盖铁律：凡用户指令含删除/删了/去掉/清空/重写/改成/替换等修正语义时，必须先用 clear_input 或 paste_text(..., replace=true) 彻底清空目标输入框已有内容再按最新完整目标重新输入，严禁在旧草稿上追加！\n"
    "5. 严禁按 win/lwin/rwin/meta 键唤起开始菜单！若提示上一动作后画面无变化，严禁重复相同无效动作，必须立刻临场换招（改点比例坐标、右键、快捷键或 shell）。\n"
    "5. 禁止自行绕过登录/扫码/验证码/考试监考，遇此类页面立刻返回 {\"done\":false,\"action\":{\"type\":\"handoff\",\"reason\":\"...\"}}。\n"
    "6. 涉及发送/提交/删除/付款或高危 shell 命令时正常输出目标，由第 4 层红绿灯护栏拦截审批。\n"
    "7. 输出严格 JSON：{\"thought\":\"...\",\"done\":false,\"action\":{\"type\":\"click\",\"element_id\":1,\"target_name\":\"...\"}}。"
)

INTENT_SPLITTER_SYSTEM_PROMPT = (
    "你是 DeskPilot 顶层三域意图拆解器。将用户一句口语指令拆解为按顺序或并发执行的子事件 JSON 数组。\n"
    "输出格式：{\"tasks\":[{\"domain\":\"system|web|software\","
    "\"intent\":\"system_task|web_task|launch_app|send_im|chatgpt|antigravity|delegate_agent|complex_job|screenshot|gui_task\","
    "\"target\":\"目标应用或联系人\",\"summary\":\"简短中文描述\",\"depends_on_prev\":false,\"params\":{}}]}。\n"
    "规则：\n"
    "1. domain=\"system\"（intent=\"system_task\"）：任何电脑系统层面的查询、修改或恢复（音量、静音、屏幕亮度、蓝牙、Wi-Fi、夜间/节能/深色模式、声音输出设备、系统设置、快捷设置面板，以及「调回来/恢复刚才/撤销刚才」等跨轮还原指令）。\n"
    "2. domain=\"web\"（intent=\"web_task\"，target=\"Microsoft Edge\"）：任何网站访问、网页搜索、在线看视频、网页下载资源或保存图片到本地（params 可选含 url/query/goal）。"
    "【同域连续动作聚合铁律】同一浏览器内连续完成的动作（如「去网页看视频并且把视频下载到本地」「去搜风景图并下载到本地」）必须合并为单个 web_task 事件，严禁切碎！\n"
    "3. domain=\"software\"：本地桌面软件与游戏操控（launch_app、send_im、antigravity、gui_task、complex_job）：\n"
    "   - send_im 示例：{\"domain\":\"software\",\"intent\":\"send_im\",\"target\":\"微信\",\"summary\":\"在微信给小高同学发消息\",\"depends_on_prev\":false,\"params\":{\"app\":\"微信\",\"recipient\":\"小高同学\",\"text\":\"...\"}}；"
    "若用户仅发图片/文件、或要求「把汉字删了/只发图/清空文字」，params.text 必须输出空字符串 \"\"（严禁把控制指令原话填进 text）；凡含删除/清空/重写/修改语义时，应结合上下文输出干净的最终目标。\n"
    "   - launch_app 的 params 含 app_name；若紧接着操作刚打开的应用（如「打开网易云并播放音乐」「打开记事本并截图」），后续任务必须设 \"depends_on_prev\":true；\n"
    "   - antigravity 的 params 含 prompt/mode(cli|window)。\n"
    "   - 普通智能体委派（让智能体、交给 GPT、让 ChatGPT）使用 domain=software, intent=chatgpt, target=ChatGPT，params.prompt 为任务正文，默认开启独立新对话。仅用户明确要求继续已委派任务时设置 params.continue_task=true。仅明确点名 Antigravity/AGY 才使用 antigravity。\n"
    "   - 先在 Edge 下载图片再交给 ChatGPT 时，分成 web_task 与依赖前一步的 chatgpt，后一步使用实际归档附件。\n"
    "4. 跨事件顺序依赖：凡有先后顺序或产物传递（如「调音量 -> 去网页看视频并下载 -> 上传给 Antigravity 新对话」或「下载后发微信」），后续事件必须设 \"depends_on_prev\":true。\n"
    "5. 教务黑板边界：仅「学习通/超星/课程作业/实验报告/论文/逐一截图 + Antigravity 求解或回填」合并为单个 complex_job（domain=\"software\"）；"
    "普通的「网页搜索/看视频/下载文件 + 上传给 Antigravity 或微信」必须按 [web] -> [software] 拆入事件队列。若提供最近对话历史，请结合历史解析跨轮指代。仅输出合法 JSON。"
)


def _flash_thinking_kwargs(model_name: str) -> dict[str, Any]:
    """Disable thinking chain on deepseek-flash for sub-second JSON / vision calls."""
    if (model_name or "").strip().lower() == "deepseek-flash":
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    return {}


@dataclass(slots=True)
class ReasonerResult:
    content: str
    reasoning_content: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    elapsed_ms: float = 0.0


@dataclass(slots=True)
class StepActionResult:
    thought: str
    action: dict[str, Any]
    done: bool
    raw_text: str
    model: str
    elapsed_ms: float = 0.0


@dataclass(slots=True)
class VisionResult:
    ok: bool
    text: str
    model: str
    degraded: bool = False
    error: str = ""
    fallback_hint: str = ""
    width: int = 0
    height: int = 0
    compressed_bytes: int = 0
    elapsed_ms: float = 0.0


def sanitize_reasoner_messages(messages: Sequence[dict[str, Any]]) -> list[dict[str, str]]:
    """Strip `reasoning_content` and any non-standard fields for `deepseek-reasoner` compliance."""
    cleaned: list[dict[str, str]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "user") or "user").strip()
        if role not in ("system", "user", "assistant"):
            role = "user"
        content = msg.get("content", "")
        if isinstance(content, list):
            # Flatten text blocks if caller passed structured content
            parts = [str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("text")]
            content_str = "\n".join(parts)
        else:
            content_str = str(content or "")
        cleaned.append({"role": role, "content": content_str})
    return cleaned


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse JSON object from LLM response, stripping optional markdown code fences."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Fallback: locate outermost {...}
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


def compress_image_to_jpeg_data_url(
    image_bytes: bytes,
    *,
    max_side: int = 1280,
    quality: int = 78,
) -> tuple[str, int, int, int]:
    """Resize image proportionally (longest side <= max_side) and encode as JPEG Data URL."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        longest = max(w, h)
        if longest > max_side and max_side > 0:
            scale = float(max_side) / float(longest)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
            w, h = rgb.size

        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=int(quality), optimize=True)
        jpeg_bytes = out.getvalue()

    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    return (f"data:image/jpeg;base64,{b64}", w, h, len(jpeg_bytes))


def format_uia_elements_for_prompt(elements: Sequence[UIElement], max_items: int = 120) -> str:
    """Compact deterministic rendering of Layer 1 UIA elements for token efficiency."""
    lines: list[str] = []
    if max_items <= 0:
        return "(无可见控件)"
    if len(elements) > max_items:
        priority_roles = ("Edit", "ComboBox", "Button", "MenuItem", "SplitButton")
        # Reserve space for dialog controls at the end, then fill from the original list.
        priority = [i for i, el in enumerate(elements) if el.role in priority_roles]
        keep = set(priority[-max_items:])
        for i in range(len(elements)):
            if len(keep) == max_items:
                break
            keep.add(i)
        elements = [elements[i] for i in sorted(keep)]
    for el in elements:
        name = el.name.replace("\n", " ")[:60]
        val = el.value.replace("\n", " ")
        if el.role not in ("Edit", "ComboBox") or not ntpath.isabs(val):
            val = val[:40]
        x1, y1, x2, y2 = el.rect
        seg = f"[{el.id}] {el.role} name={name!r}"
        if val:
            seg += f" value={val!r}"
        if not el.enabled:
            seg += " (disabled)"
        seg += f" rect=[{x1},{y1},{x2},{y2}]"
        lines.append(seg)
    return "\n".join(lines) if lines else "(无可见控件)"


class DeepSeekClient:
    """Three-tier async DeepSeek client (`reasoner` / `chat` / `flash`)."""

    def __init__(
        self,
        config: DeepSeekConfig | None = None,
        *,
        client: Any | None = None,
        vision_client: Any | None = None,
        event_bus: Any | None = None,
    ) -> None:
        self.config = config or DeepSeekConfig()
        self._client = client
        self._vision_client = vision_client
        self._event_bus = event_bus

    def update_models(
        self,
        *,
        reasoner_model: str | None = None,
        chat_model: str | None = None,
        flash_model: str | None = None,
    ) -> None:
        if reasoner_model is not None and reasoner_model.strip():
            self.config.reasoner_model = reasoner_model.strip()
        if chat_model is not None and chat_model.strip():
            self.config.chat_model = chat_model.strip()
        if flash_model is not None and flash_model.strip():
            self.config.flash_model = flash_model.strip()

    @staticmethod
    def _extract_usage(resp: Any) -> tuple[int, int]:
        usage_obj = getattr(resp, "usage", None)
        if usage_obj is None:
            return (0, 0)
        return (
            int(getattr(usage_obj, "prompt_tokens", 0) or 0),
            int(getattr(usage_obj, "completion_tokens", 0) or 0),
        )

    def _emit_model_call(self, tier: str, model: str, elapsed_ms: float, resp: Any) -> None:
        if self._event_bus is None:
            return
        ptok, ctok = self._extract_usage(resp)
        try:
            self._event_bus.emit(
                "model_call",
                tier=tier,
                model=model,
                elapsed_ms=round(float(elapsed_ms), 1),
                prompt_tokens=ptok,
                completion_tokens=ctok,
            )
        except Exception:
            pass

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self.config.api_key:
            raise RuntimeError("DeepSeek API Key 未配置，请在 config.toml 的 [deepseek] 中填写 api_key。")
        self._client = AsyncOpenAI(
            api_key=self.config.api_key,
            base_url=self.config.base_url,
            timeout=self.config.timeout_seconds,
        )
        return self._client

    def _get_vision_client(self) -> Any:
        if self._vision_client is not None:
            return self._vision_client
        v_key = self.config.resolved_vision_api_key
        v_url = self.config.resolved_vision_base_url
        if not v_key:
            raise RuntimeError("DeepSeek / Vision API Key 未配置。")
        if v_key == self.config.api_key and v_url == self.config.base_url and self._client is not None:
            self._vision_client = self._client
            return self._vision_client
        self._vision_client = AsyncOpenAI(
            api_key=v_key,
            base_url=v_url,
            timeout=self.config.timeout_seconds,
        )
        return self._vision_client

    async def plan_or_reason(
        self,
        messages_or_prompt: str | Sequence[dict[str, Any]],
        *,
        system_prompt: str | None = None,
        max_tokens: int = 4096,
    ) -> ReasonerResult:
        """Tier 1 (`deepseek-reasoner`): deep planning & synthesis.

        Enforces: NO `temperature`/`top_p` kwargs and strips `reasoning_content` from all messages.
        """
        t0 = time.perf_counter()
        raw_msgs: list[dict[str, Any]] = []
        if system_prompt:
            raw_msgs.append({"role": "system", "content": system_prompt})
        if isinstance(messages_or_prompt, str):
            raw_msgs.append({"role": "user", "content": messages_or_prompt})
        else:
            raw_msgs.extend(messages_or_prompt)

        clean_msgs = sanitize_reasoner_messages(raw_msgs)
        client = self._get_client()

        # Deliberately omit temperature & top_p for DeepSeek R1 compatibility
        resp = await client.chat.completions.create(
            model=self.config.reasoner_model,
            messages=clean_msgs,
            max_tokens=max_tokens,
        )
        choice = resp.choices[0].message
        content = str(getattr(choice, "content", "") or "")
        reasoning = str(getattr(choice, "reasoning_content", "") or "")
        usage_obj = getattr(resp, "usage", None)
        usage: dict[str, int] = {}
        if usage_obj is not None:
            usage = {
                "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
            }
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self._emit_model_call("reasoner", self.config.reasoner_model, elapsed_ms, resp)
        return ReasonerResult(
            content=content,
            reasoning_content=reasoning,
            model=self.config.reasoner_model,
            usage=usage,
            elapsed_ms=elapsed_ms,
        )

    async def step_action(
        self,
        goal: str,
        elements: Sequence[UIElement],
        *,
        window_title: str = "",
        history: Sequence[dict[str, Any]] | None = None,
        extra_context: str = "",
        image_bytes: bytes | None = None,
        max_tokens: int = 512,
    ) -> StepActionResult:
        """Tier 2 (`deepseek-flash`): single-RPC native multimodal JSON action selection."""
        t0 = time.perf_counter()
        base_messages: list[dict[str, Any]] = [{"role": "system", "content": STEP_ACTION_SYSTEM_PROMPT}]
        if history:
            for h in history[-6:]:
                base_messages.append(
                    {"role": str(h.get("role", "user")), "content": str(h.get("content", ""))}
                )

        uia_text = format_uia_elements_for_prompt(elements)
        user_body = f"当前阶段目标：{goal}\n当前窗口标题：{window_title}\n"
        if extra_context:
            user_body += f"补充上下文：{extra_context}\n"
        user_body += f"可见 UIA 控件列表：\n{uia_text}\n请输出下一步严格 JSON 动作。"

        resp = None
        model_used = self.config.chat_model
        can_use_vision = bool(
            image_bytes
            and (self.config.resolved_vision_api_key or self._vision_client is not None)
        )
        if can_use_vision and image_bytes is not None:
            try:
                data_url, _w, _h, _comp_len = compress_image_to_jpeg_data_url(
                    image_bytes, max_side=1360, quality=82
                )
                vision_messages = [
                    *base_messages,
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": user_body},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    },
                ]
                vclient = self._get_vision_client()
                model_used = self.config.flash_model or self.config.chat_model
                resp = await vclient.chat.completions.create(
                    model=model_used,
                    messages=vision_messages,
                    temperature=0.1,
                    max_tokens=max_tokens,
                    response_format={"type": "json_object"},
                    **_flash_thinking_kwargs(model_used),
                )
            except Exception as exc:
                logger.warning(
                    "[DeepSeek step_action] Multimodal image_url call failed, retrying text-only: %s",
                    exc,
                )
                resp = None

        if resp is None:
            text_messages = [*base_messages, {"role": "user", "content": user_body}]
            client = self._get_client()
            model_used = self.config.chat_model
            resp = await client.chat.completions.create(
                model=model_used,
                messages=text_messages,
                temperature=0.1,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                **_flash_thinking_kwargs(model_used),
            )

        raw_text = str(getattr(resp.choices[0].message, "content", "") or "")
        parsed = extract_json_object(raw_text)
        action = parsed.get("action") if isinstance(parsed.get("action"), dict) else {}
        done = bool(parsed.get("done", False)) or (action.get("type") == "done")
        thought = str(parsed.get("thought", "") or "")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self._emit_model_call("step_action", model_used, elapsed_ms, resp)
        return StepActionResult(
            thought=thought,
            action=action,
            done=done,
            raw_text=raw_text,
            model=model_used,
            elapsed_ms=elapsed_ms,
        )

    async def split_intents(
        self,
        user_text: str,
        *,
        has_image: bool = False,
        recent_history: str = "",
        max_tokens: int = 512,
    ) -> list[dict[str, Any]]:
        """Tier 2 (`deepseek-flash`): split a compound user sentence into ordered/concurrent sub-tasks."""
        t0 = time.perf_counter()
        client = self._get_client()
        prompt = f"用户指令：{user_text}\n是否附带图片：{'是' if has_image else '否'}"
        if recent_history:
            prompt = (
                f"最近多轮对话与执行历史（供解析「调回来/恢复刚才/刚才下载的文件」等跨轮指代）：\n"
                f"{recent_history}\n\n{prompt}"
            )
        resp = await client.chat.completions.create(
            model=self.config.chat_model,
            messages=[
                {"role": "system", "content": INTENT_SPLITTER_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.0,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            **_flash_thinking_kwargs(self.config.chat_model),
        )
        self._emit_model_call("splitter", self.config.chat_model, (time.perf_counter() - t0) * 1000.0, resp)
        raw_text = str(getattr(resp.choices[0].message, "content", "") or "")
        parsed = extract_json_object(raw_text)
        tasks = parsed.get("tasks")
        if isinstance(tasks, list):
            return [t for t in tasks if isinstance(t, dict)]
        return []

    async def inspect_image(
        self,
        image_bytes: bytes,
        question: str,
        *,
        max_side: int = 1280,
        quality: int = 78,
        max_tokens: int = 1024,
    ) -> VisionResult:
        """Tier 3 (`flash_model`): on-demand multimodal vision reader with graceful degradation."""
        t0 = time.perf_counter()
        data_url, w, h, comp_len = compress_image_to_jpeg_data_url(
            image_bytes, max_side=max_side, quality=quality
        )
        try:
            vclient = self._get_vision_client()
            resp = await vclient.chat.completions.create(
                model=self.config.flash_model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": question},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                max_tokens=max_tokens,
                **_flash_thinking_kwargs(self.config.flash_model),
            )
            text = str(getattr(resp.choices[0].message, "content", "") or "").strip()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._emit_model_call("vision", self.config.flash_model, elapsed_ms, resp)
            return VisionResult(
                ok=True,
                text=text,
                model=self.config.flash_model,
                degraded=False,
                width=w,
                height=h,
                compressed_bytes=comp_len,
                elapsed_ms=elapsed_ms,
            )
        except Exception as exc:
            logger.warning("[DeepSeek Vision] inspect_image degraded gracefully: %s", exc)
            return VisionResult(
                ok=False,
                text="",
                model=self.config.flash_model,
                degraded=True,
                error=str(exc),
                fallback_hint=(
                    f"视觉模型 '{self.config.flash_model}' 当前不可用或接口不支持 image_url，"
                    "已安全降级为纯 UIA 文本观察模式，未中断主任务。"
                ),
                width=w,
                height=h,
                compressed_bytes=comp_len,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
