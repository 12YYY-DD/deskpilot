"""Async DeepSeek account balance reader with graceful degradation for relay endpoints.

Security invariant:
- Injects `Authorization: Bearer ...` strictly in outbound HTTP headers; NEVER prints,
  logs, or returns the API key or request headers.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass(slots=True)
class BalanceItem:
    currency: str
    total_balance: str
    granted_balance: str = "0.00"
    topped_up_balance: str = "0.00"


@dataclass(slots=True)
class BalanceSnapshot:
    ok: bool
    supported: bool
    is_available: bool = False
    items: list[BalanceItem] = field(default_factory=list)
    summary_text: str = ""
    error: str = ""
    checked_at: str = ""


def _resolve_balance_url(base_url: str) -> str:
    clean = (base_url or "https://api.deepseek.com").strip().rstrip("/")
    if not clean:
        clean = "https://api.deepseek.com"
    if clean.lower().endswith("/v1"):
        clean = clean[:-3]
    return f"{clean}/user/balance"


async def fetch_deepseek_balance(
    base_url: str,
    api_key: str,
    *,
    timeout_s: float = 8.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BalanceSnapshot:
    """Query DeepSeek `GET /user/balance` without ever raising unhandled exceptions to the UI."""
    now_str = time.strftime("%H:%M:%S")
    key = (api_key or "").strip()
    if not key:
        return BalanceSnapshot(
            ok=False,
            supported=False,
            summary_text="未配置 API Key",
            error="未配置 deepseek.api_key",
            checked_at=now_str,
        )

    url = _resolve_balance_url(base_url)
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    }

    try:
        client_kwargs: dict[str, Any] = {"timeout": float(timeout_s)}
        if transport is not None:
            client_kwargs["transport"] = transport
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(url, headers=headers)
    except Exception as exc:
        return BalanceSnapshot(
            ok=False,
            supported=False,
            summary_text="余额查询暂不可用（网络或中转接口超时）",
            error=type(exc).__name__,
            checked_at=now_str,
        )

    if resp.status_code in (404, 405, 501):
        return BalanceSnapshot(
            ok=False,
            supported=False,
            summary_text="当前接口不支持 /user/balance（可能为中转站）",
            error=f"HTTP {resp.status_code}",
            checked_at=now_str,
        )

    if resp.status_code != 200:
        return BalanceSnapshot(
            ok=False,
            supported=False,
            summary_text=f"余额查询返回 HTTP {resp.status_code}",
            error=f"HTTP {resp.status_code}",
            checked_at=now_str,
        )

    try:
        data = resp.json()
    except Exception:
        return BalanceSnapshot(
            ok=False,
            supported=False,
            summary_text="当前接口返回非标准余额 JSON（不支持余额查询）",
            error="invalid_json",
            checked_at=now_str,
        )

    if not isinstance(data, dict) or not isinstance(data.get("balance_infos"), list):
        return BalanceSnapshot(
            ok=False,
            supported=False,
            summary_text="接口响应缺少 balance_infos 字段（非官方余额接口）",
            error="missing_balance_infos",
            checked_at=now_str,
        )

    is_available = bool(data.get("is_available", False))
    items: list[BalanceItem] = []
    parts: list[str] = []
    for raw in data.get("balance_infos", []):
        if not isinstance(raw, dict):
            continue
        cur = str(raw.get("currency") or "CNY").strip()
        total = str(raw.get("total_balance") or "0.00").strip()
        granted = str(raw.get("granted_balance") or "0.00").strip()
        topped = str(raw.get("topped_up_balance") or "0.00").strip()
        items.append(
            BalanceItem(
                currency=cur,
                total_balance=total,
                granted_balance=granted,
                topped_up_balance=topped,
            )
        )
        parts.append(f"{cur} {total}（充值 {topped} / 赠送 {granted}）")

    summary = " | ".join(parts) if parts else ("账户可用（无明细）" if is_available else "余额不足")
    return BalanceSnapshot(
        ok=True,
        supported=True,
        is_available=is_available,
        items=items,
        summary_text=summary,
        checked_at=now_str,
    )
