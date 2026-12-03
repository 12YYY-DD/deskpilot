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

import asyncio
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
    parse_error: str = ""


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


_NON_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({400, 401, 403, 404, 422})
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
_RETRYABLE_EXC_NAMES: frozenset[str] = frozenset(
    {
        "APITimeoutError",
        "APIConnectionError",
        "RateLimitError",
        "InternalServerError",
        "ReadTimeout",
        "ConnectTimeout",
        "ConnectError",
        "RemoteProtocolError",
    }
)


def _is_retryable_llm_error(exc: Exception) -> bool:
    """Return True only for transient network/timeout/rate-limit/5xx errors; never retry 400/401/403."""
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
    if isinstance(status_code, int):
        if status_code in _NON_RETRYABLE_STATUS_CODES:
            return False
        if status_code in _RETRYABLE_STATUS_CODES:
            return True

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError)):
        return True

    cls_name = type(exc).__name__
    if cls_name in _RETRYABLE_EXC_NAMES:
        return True

    err_low = str(exc).lower()
    if any(tok in err_low for tok in ("400", "401", "403", "invalid_api_key", "unauthorized", "forbidden")):
        return False
    if any(
        tok in err_low
        for tok in (
            "timeout",
            "timed out",
            "rate limit",
            "429",
            "502",
            "503",
            "504",
            "connection reset",
            "temporarily unavailable",
            "overloaded",
        )
    ):
        return True
    return False


class HarnessLLMClient:
    """Dual-tier (flash / pro) multimodal tool-calling client."""

    def __init__(
        self,
        config: DeepSeekConfig,
        *,
        client: Any | None = None,
        event_bus: Any | None = None,
        max_retries: int = 2,
        retry_base_delay: float = 0.6,
    ) -> None:
        self.config = config
        self._event_bus = event_bus
        self.max_retries = max(0, int(max_retries))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        if client is not None:
            self._client = client
        else:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(
                api_key=config.api_key or "EMPTY",
                base_url=config.base_url,
                timeout=config.timeout_seconds,
            )

    async def _create_with_retry(self, req_kwargs: dict[str, Any]) -> Any:
        attempt = 0
        while True:
            try:
                return await self._client.chat.completions.create(**req_kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt >= self.max_retries or not _is_retryable_llm_error(exc):
                    raise
                delay = self.retry_base_delay * (2**attempt)
                attempt += 1
                logger.warning(
                    "[HarnessLLM] Transient LLM error on attempt %d/%d (%s); retrying in %.2fs",
                    attempt,
                    self.max_retries,
                    exc,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)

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
            resp = await self._create_with_retry(kwargs)
        except asyncio.CancelledError:
            raise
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
                resp = await self._create_with_retry(fb_kwargs)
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
            parse_err = ""
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            elif raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
                parsed_args = {}
            else:
                raw_str = str(raw_args)
                try:
                    loaded = json.loads(raw_str)
                except json.JSONDecodeError as exc:
                    parsed_args = {}
                    parse_err = f"JSON 解析失败：{exc.msg}（raw={raw_str[:200]}）"
                else:
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                    else:
                        parsed_args = {}
                        parse_err = f"工具参数必须是 JSON 对象（dict），实际类型为 {type(loaded).__name__}（raw={raw_str[:200]}）"
            calls.append(
                LLMToolCall(
                    id=str(getattr(tc, "id", "") or f"call_{idx}"),
                    name=fname,
                    arguments=parsed_args,
                    parse_error=parse_err,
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
