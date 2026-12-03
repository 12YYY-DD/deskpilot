"""Multimodal OpenAI-compatible Tool-Calling LLM client for DeskPilot v2.0 Harness.

Features:
- Fast tier (`flash` / `deepseek-flash`): disables verbose reasoning chain for sub-second reactions.
- Slow/Escalation tier (`pro` / `deepseek-v4-pro`): full deep thinking, strictly strips historical
  `reasoning_content` and omits unsupported `temperature`/`top_p` parameters.
- Primary path: native OpenAI `tools=[...]` + `tool_choice="auto"` + compressed JPEG `image_url`
  (max_side=1280, quality=80). Automatically degrades to JSON tool-call parsing if an upstream
  relay rejects `tools`.
- Emits `model_call` telemetry events to `RuntimeEventBus` and supports `update_models()` hot-reload.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from deskpilot.config import DeepSeekConfig

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LLMToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class LLMTurnResponse:
    tier: str
    model: str
    thought: str
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    elapsed_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    raw_content: str = ""


def compress_image_to_data_url(jpeg_bytes: bytes, *, max_side: int = 1280, quality: int = 80) -> str:
    """Resize image on CPU (0 MB VRAM) so longest side <= max_side and encode as JPEG data URL."""
    if not jpeg_bytes:
        return ""
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                rgb = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
    except Exception:
        data = jpeg_bytes
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _sanitize_messages_for_pro(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip historical `reasoning_content` to avoid DeepSeek V4 Pro / Reasoner 400 errors."""
    cleaned: list[dict[str, Any]] = []
    for m in messages:
        copy = {k: v for k, v in m.items() if k != "reasoning_content"}
        cleaned.append(copy)
    return cleaned


def _parse_json_fallback_tool_calls(content: str) -> tuple[str, list[LLMToolCall]]:
    """Graceful fallback when an upstream relay rejects native `tools=` and replies with JSON."""
    text = (content or "").strip()
    if not text:
        return "", []
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    raw_json = fenced.group(1) if fenced else ""
    if not raw_json:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            raw_json = text[start : end + 1]
    if not raw_json:
        return text, []
    try:
        obj = json.loads(raw_json)
    except json.JSONDecodeError:
        return text, []
    thought = str(obj.get("thought") or "")
    calls: list[LLMToolCall] = []
    if isinstance(obj.get("tool"), str) and obj["tool"].strip():
        args = obj.get("args") if isinstance(obj.get("args"), dict) else {}
        calls.append(LLMToolCall(id="fallback_call_1", name=obj["tool"].strip(), arguments=args))
    elif isinstance(obj.get("tool_calls"), list):
        for idx, item in enumerate(obj["tool_calls"], start=1):
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                calls.append(LLMToolCall(id=f"fallback_call_{idx}", name=item["name"].strip(), arguments=args))
    return thought, calls


class HarnessLLMClient:
    """Dual-tier (flash / pro) multimodal tool-calling client."""

    def __init__(
        self,
        config: DeepSeekConfig,
        *,
        client: Any | None = None,
        event_bus: Any | None = None,
    ) -> None:
        self.config = config
        self._event_bus = event_bus
        if client is not None:
            self._client = client
        else:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(
                api_key=config.api_key or "EMPTY",
                base_url=config.base_url,
                timeout=config.timeout_seconds,
            )

    def update_models(
        self,
        *,
        reasoner_model: str | None = None,
        chat_model: str | None = None,
        flash_model: str | None = None,
    ) -> None:
        if reasoner_model:
            self.config.reasoner_model = reasoner_model.strip()
        if chat_model:
            self.config.chat_model = chat_model.strip()
        if flash_model:
            self.config.flash_model = flash_model.strip()

    def _model_for_tier(self, tier: str) -> str:
        if tier == "pro":
            return self.config.reasoner_model or "deepseek-v4-pro"
        return self.config.flash_model or self.config.chat_model or "deepseek-flash"

    async def complete_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        tier: str = "flash",
    ) -> LLMTurnResponse:
        model = self._model_for_tier(tier)
        is_pro = tier == "pro" or any(k in model.lower() for k in ("reasoner", "v4-pro", "r1"))
        sanitized_msgs = _sanitize_messages_for_pro(messages) if is_pro else list(messages)

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": sanitized_msgs,
            "tools": tools,
            "tool_choice": "auto",
            "max_tokens": 4096 if is_pro else 1024,
        }
        if not is_pro:
            kwargs["temperature"] = 0.1
            if "flash" in model.lower():
                kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

        t0 = time.perf_counter()
        used_fallback = False
        try:
            resp = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            err_low = str(exc).lower()
            # Graceful degrade if upstream relay rejects `tools` or `extra_body`
            if any(k in err_low for k in ("tools", "tool_choice", "function", "extra_body", "thinking")):
                logger.warning("[HarnessLLM] Native tools/extra_body rejected (%s); retrying JSON fallback.", exc)
                used_fallback = True
                tool_lines: list[str] = []
                for t in tools:
                    fn = t.get("function") if isinstance(t, dict) else None
                    if not isinstance(fn, dict):
                        continue
                    fname = str(fn.get("name") or "")
                    params_obj = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
                    req = params_obj.get("required") or []
                    props = list((params_obj.get("properties") or {}).keys())
                    req_s = f"必填={req}" if req else "无必填"
                    tool_lines.append(f"- {fname}({', '.join(props)}) [{req_s}]")
                tool_catalog_txt = "\n".join(tool_lines)
                fb_msgs = list(sanitized_msgs)
                fb_msgs.append(
                    {
                        "role": "system",
                        "content": (
                            "当前接口不支持原生 tools 参数，请严格输出单个 JSON 对象："
                            '{"thought":"简短思考","tool":"工具名","args":{...}}\n'
                            f"可用工具清单：\n{tool_catalog_txt}"
                        ),
                    }
                )
                fb_kwargs: dict[str, Any] = {
                    "model": model,
                    "messages": fb_msgs,
                    "max_tokens": 4096 if is_pro else 1024,
                }
                if not is_pro:
                    fb_kwargs["temperature"] = 0.1
                resp = await self._client.chat.completions.create(**fb_kwargs)
            else:
                raise

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        choice = resp.choices[0]
        msg = choice.message
        content = (getattr(msg, "content", None) or "").strip()
        usage = getattr(resp, "usage", None)
        p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        c_tok = int(getattr(usage, "completion_tokens", 0) or 0)

        calls: list[LLMToolCall] = []
        raw_tcs = getattr(msg, "tool_calls", None) or []
        for idx, tc in enumerate(raw_tcs, start=1):
            fn = getattr(tc, "function", None)
            if fn is None:
                continue
            fname = str(getattr(fn, "name", "") or "").strip()
            raw_args = getattr(fn, "arguments", "{}")
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            else:
                try:
                    parsed_args = json.loads(str(raw_args or "{}"))
                except json.JSONDecodeError:
                    parsed_args = {}
            if not isinstance(parsed_args, dict):
                parsed_args = {}
            calls.append(
                LLMToolCall(
                    id=str(getattr(tc, "id", "") or f"call_{idx}"),
                    name=fname,
                    arguments=parsed_args,
                )
            )

        thought = content
        if not calls and (used_fallback or ("{" in content and "}" in content)):
            fb_thought, fb_calls = _parse_json_fallback_tool_calls(content)
            if fb_calls:
                thought = fb_thought or content
                calls = fb_calls

        eb = self._event_bus
        if eb is not None:
            eb.emit(
                "model_call",
                tier=("reasoner" if is_pro else "flash"),
                model=model,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=p_tok + c_tok,
                elapsed_ms=round(elapsed_ms, 1),
            )

        return LLMTurnResponse(
            tier=("pro" if is_pro else "flash"),
            model=model,
            thought=thought,
            tool_calls=calls,
            elapsed_ms=round(elapsed_ms, 1),
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            raw_content=content,
        )
