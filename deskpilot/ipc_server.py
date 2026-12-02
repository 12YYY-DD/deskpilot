"""Layer 0 Local C/S IPC Server (Facade + Command + Observer, Protocol v1).

Security & architecture invariants:
- Binds STRICTLY to `127.0.0.1` (loopback-only; never exposed on LAN/WAN).
- Every session requires a per-process random `auth_token` (passed via handshake query
  `?token=...` or first JSON frame `{"type":"auth","token":"..."}`). Unauthenticated
  connections are closed immediately (code 4001). Token is NEVER written to disk or logs.
- All outbound WebSocket payloads and on-disk diagnostic mirrors (`logs/ui_state_snapshot.json`,
  `logs/ui_events.jsonl`) pass through `sanitize_payload()` for 100% secret redaction.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse

from websockets.asyncio.server import Server, ServerConnection, serve

from deskpilot.config import (
    DEFAULT_CONFIG_PATH,
    normalize_agent_name,
    normalize_permission_mode,
    update_deepseek_models,
    update_default_agent,
    update_permission_mode,
)
from deskpilot.telemetry import RuntimeEvent, RuntimeEventBus, sanitize_payload
from deskpilot.ui.balance import fetch_deepseek_balance

logger = logging.getLogger("deskpilot.ipc")

IPC_PROTOCOL_VERSION = "v1"
MAX_EVENT_LOG_BYTES = 2 * 1024 * 1024  # 2 MB auto-rotation ceiling


class DiagnosticMirror:
    """Writes sanitized read-only diagnostic mirrors into `logs/` for review & live debugging."""

    def __init__(self, logs_dir: Path, *, max_event_bytes: int = MAX_EVENT_LOG_BYTES) -> None:
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_path = self.logs_dir / "ui_state_snapshot.json"
        self.events_path = self.logs_dir / "ui_events.jsonl"
        self.max_event_bytes = max(4096, int(max_event_bytes))

    def append_event(self, ev: RuntimeEvent) -> None:
        record = sanitize_payload(
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "seq": ev.seq,
                "kind": ev.kind,
                "time": ev.time_str,
                "ts": ev.timestamp,
                "payload": ev.payload,
            }
        )
        line = json.dumps(record, ensure_ascii=False) + "\n"
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            if self.events_path.is_file() and self.events_path.stat().st_size >= self.max_event_bytes:
                rotated = self.logs_dir / "ui_events.1.jsonl"
                try:
                    os.replace(self.events_path, rotated)
                except OSError:
                    self.events_path.write_text("", encoding="utf-8")
            with self.events_path.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError as exc:
            logger.debug("[IPC Mirror] append_event failed: %s", exc)

    def write_snapshot(self, snapshot: dict[str, Any]) -> None:
        safe = sanitize_payload(snapshot)
        payload = json.dumps(safe, ensure_ascii=False, indent=2)
        tmp = self.snapshot_path.with_suffix(".json.tmp")
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.snapshot_path)
        except OSError as exc:
            logger.debug("[IPC Mirror] write_snapshot failed: %s", exc)
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


class LocalIpcServer:
    """Loopback-only WebSocket Facade exposing DeskPilotApp commands & live event stream."""

    def __init__(
        self,
        app: Any,
        event_bus: RuntimeEventBus,
        *,
        host: str = "127.0.0.1",
        port: int = 18765,
        auth_token: str | None = None,
        config_path: str | Path | None = None,
        logs_dir: Path | None = None,
        stop_event: asyncio.Event | None = None,
        on_restart: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError("LocalIpcServer strictly binds 127.0.0.1 only.")
        self.app = app
        self.event_bus = event_bus
        self.host = "127.0.0.1"
        self.requested_port = int(port)
        self.auth_token = (auth_token or "").strip() or secrets.token_urlsafe(32)
        self.config_path = Path(config_path) if config_path else Path(
            os.environ.get("DESKPILOT_CONFIG", DEFAULT_CONFIG_PATH)
        )
        resolved_logs = logs_dir or app.config.paths.resolved_logs_dir()
        self.mirror = DiagnosticMirror(resolved_logs)
        self._stop_event = stop_event
        self._on_restart = on_restart

        self._server: Server | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clients: set[ServerConnection] = set()
        self._client_locks: dict[ServerConnection, asyncio.Lock] = {}
        self._unsub: Callable[[], None] | None = None
        self._service_state: str = "running"
        self._feishu_ws_state: str = "stopped"
        self._pending_approval: dict[str, Any] | None = None
        self._balance_cache: dict[str, Any] = {
            "ok": False,
            "supported": True,
            "summary_text": "等待刷新",
            "checked_at": "",
            "items": [],
        }
        self._vram_mb: str = "0 MB"
        self._agent_runtime: dict[str, Any] = (
            dict(app.get_agent_runtime_state())
            if hasattr(app, "get_agent_runtime_state")
            else {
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
                "step_mode": "auto",
                "permission_mode": getattr(getattr(app.config, "agent", None), "permission_mode", "strict"),
            }
        )

        # Command Registry (Command Pattern)
        self._commands: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
            "get_snapshot": self._cmd_get_snapshot,
            "send_command": self._cmd_send_command,
            "approve_card": self._cmd_approve_card,
            "set_default_agent": self._cmd_set_default_agent,
            "update_models": self._cmd_update_models,
            "refresh_balance": self._cmd_refresh_balance,
            "reset_takeover": self._cmd_reset_takeover,
            "clear_history": self._cmd_clear_history,
            "screenshot": self._cmd_screenshot,
            "agent_control": self._cmd_agent_control,
            "set_step_mode": self._cmd_set_step_mode,
            "set_permission_mode": self._cmd_set_permission_mode,
            "service_restart": self._cmd_service_restart,
            "service_stop": self._cmd_service_stop,
        }

    @property
    def bound_port(self) -> int:
        if self._server is not None and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.requested_port

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.bound_port}"

    async def start(self) -> int:
        self._loop = asyncio.get_running_loop()
        self._unsub = self.event_bus.subscribe(self._on_bus_event)
        self._server = await serve(
            self._handle_connection,
            self.host,
            self.requested_port,
        )
        self.mirror.write_snapshot(self.build_snapshot())
        logger.info("[IPC] LocalIpcServer listening on %s (protocol=%s)", self.ws_url, IPC_PROTOCOL_VERSION)
        return self.bound_port

    async def stop(self) -> None:
        if self._unsub is not None:
            try:
                self._unsub()
            except Exception:
                pass
            self._unsub = None
        clients = list(self._clients)
        self._clients.clear()
        for ws in clients:
            try:
                await asyncio.wait_for(ws.close(1001, "Server shutting down"), timeout=0.25)
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=0.25)
            except Exception:
                pass
            self._server = None
        self.mirror.write_snapshot(self.build_snapshot())

    # -------------------------------------------------------------------------
    # Observer: RuntimeEventBus -> Mirror + Connected Clients
    # -------------------------------------------------------------------------

    def _on_bus_event(self, ev: RuntimeEvent) -> None:
        p = ev.payload
        if ev.kind == "service_state":
            comp = str(p.get("component") or "daemon")
            st = str(p.get("state") or "")
            if comp == "daemon" and st:
                self._service_state = st
            elif comp == "feishu_ws" and st:
                self._feishu_ws_state = st
        elif ev.kind == "approval_pending":
            self._pending_approval = dict(p)
        elif ev.kind == "approval_cleared":
            cleared_tid = str(p.get("task_id") or "")
            if self._pending_approval and (
                not cleared_tid or self._pending_approval.get("task_id") == cleared_tid
            ):
                self._pending_approval = None
        elif ev.kind == "feishu_in" and p.get("msg_type") == "card_action":
            if self._pending_approval and self._pending_approval.get("task_id") == p.get("task_id"):
                self._pending_approval = None
        elif ev.kind == "agent_step":
            self._agent_runtime = dict(p)

        self.mirror.append_event(ev)

        frame = json.dumps(
            sanitize_payload(
                {
                    "type": "event",
                    "protocol": IPC_PROTOCOL_VERSION,
                    "seq": ev.seq,
                    "kind": ev.kind,
                    "time": ev.time_str,
                    "ts": ev.timestamp,
                    "payload": ev.payload,
                }
            ),
            ensure_ascii=False,
        )
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._schedule_broadcast, frame)

    def _schedule_broadcast(self, frame: str) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        self._loop.create_task(self._broadcast_and_sync(frame))

    async def _send_locked(self, ws: ServerConnection, text: str) -> None:
        lock = self._client_locks.get(ws)
        if lock is not None:
            async with lock:
                await ws.send(text)
        else:
            await ws.send(text)

    async def _broadcast_and_sync(self, frame: str) -> None:
        if self._clients:
            dead: list[ServerConnection] = []
            for ws in list(self._clients):
                try:
                    await self._send_locked(ws, frame)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self._clients.discard(ws)
                self._client_locks.pop(ws, None)
        self.mirror.write_snapshot(self.build_snapshot())

    # -------------------------------------------------------------------------
    # Connection Auth & JSON-RPC Dispatch
    # -------------------------------------------------------------------------

    def _verify_token(self, candidate: str) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate.strip(), self.auth_token)

    async def _authenticate(self, ws: ServerConnection) -> bool:
        req = getattr(ws, "request", None)
        req_path = str(getattr(req, "path", "") or "")
        if req_path:
            qs = parse_qs(urlparse(req_path).query)
            if "token" in qs:
                tok = (qs.get("token") or [""])[0]
                return self._verify_token(tok)

        # Allow first-frame auth when query token was omitted
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
            msg = json.loads(raw) if isinstance(raw, str) else {}
            if isinstance(msg, dict) and msg.get("type") == "auth":
                if self._verify_token(str(msg.get("token") or "")):
                    await ws.send(
                        json.dumps({"type": "auth_ok", "protocol": IPC_PROTOCOL_VERSION}, ensure_ascii=False)
                    )
                    return True
        except Exception:
            pass
        return False

    async def _handle_connection(self, ws: ServerConnection) -> None:
        if not await self._authenticate(ws):
            await ws.close(4001, "Unauthorized")
            return

        send_lock = asyncio.Lock()
        self._clients.add(ws)
        self._client_locks[ws] = send_lock
        pending_tasks: set[asyncio.Task[None]] = set()

        async def _dispatch_cmd(req: dict[str, Any]) -> None:
            req_id = str(req.get("id") or "")
            method = str(req.get("method") or "").strip()
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            handler = self._commands.get(method)
            if handler is None:
                resp_obj = {
                    "type": "resp",
                    "protocol": IPC_PROTOCOL_VERSION,
                    "id": req_id,
                    "ok": False,
                    "data": None,
                    "error": f"Unknown command: {method}",
                }
            else:
                try:
                    data = await handler(params)
                    resp_obj = {
                        "type": "resp",
                        "protocol": IPC_PROTOCOL_VERSION,
                        "id": req_id,
                        "ok": True,
                        "data": sanitize_payload(data),
                        "error": None,
                    }
                except Exception as exc:
                    resp_obj = {
                        "type": "resp",
                        "protocol": IPC_PROTOCOL_VERSION,
                        "id": req_id,
                        "ok": False,
                        "data": None,
                        "error": str(exc),
                    }
            try:
                await self._send_locked(ws, json.dumps(resp_obj, ensure_ascii=False))
            except Exception:
                pass

        try:
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                try:
                    req = json.loads(raw)
                except json.JSONDecodeError:
                    await self._send_locked(
                        ws,
                        json.dumps(
                            {
                                "type": "resp",
                                "protocol": IPC_PROTOCOL_VERSION,
                                "id": "",
                                "ok": False,
                                "data": None,
                                "error": "Invalid JSON",
                            },
                            ensure_ascii=False,
                        ),
                    )
                    continue

                if not isinstance(req, dict) or req.get("type") != "cmd":
                    continue

                task = asyncio.create_task(_dispatch_cmd(req))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)
        finally:
            for t in list(pending_tasks):
                if not t.done():
                    t.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            self._clients.discard(ws)
            self._client_locks.pop(ws, None)

    # -------------------------------------------------------------------------
    # Snapshot Facade
    # -------------------------------------------------------------------------

    def _list_recent_artifacts(self, limit: int = 25) -> list[str]:
        out_root = self.app.config.paths.resolved_output_dir()
        files: list[Path] = []
        if out_root.is_dir():
            for sub in ("deliverables", "captures", "antigravity_tasks"):
                d = out_root / sub
                if not d.is_dir():
                    continue
                for p in d.rglob("*"):
                    if p.is_file():
                        files.append(p)
        files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
        return [str(p) for p in files[:limit]]

    def build_snapshot(self) -> dict[str, Any]:
        cfg = self.app.config
        stats = self.event_bus.get_model_stats()
        sched = getattr(self.app, "scheduler", None)
        gw = getattr(self.app, "gateway", None)
        hist = getattr(self.app, "history", None)

        takeover_active = False
        try:
            core = getattr(self.app, "core", None)
            if core is not None and getattr(core, "_initialized", False):
                takeover_active = bool(core.is_human_takeover().takeover)
        except Exception:
            pass

        recent_evs = [
            {
                "seq": e.seq,
                "kind": e.kind,
                "time": e.time_str,
                "ts": e.timestamp,
                "payload": e.payload,
            }
            for e in self.event_bus.recent(limit=30)
        ]

        return sanitize_payload(
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "service_state": self._service_state,
                "feishu_ws": "running" if (gw is not None and getattr(gw, "is_ws_running", False)) else self._feishu_ws_state,
                "vram_mb": self._vram_mb,
                "default_agent": cfg.agent.default_agent,
                "models": {
                    "reasoner_model": cfg.deepseek.reasoner_model,
                    "chat_model": cfg.deepseek.chat_model,
                    "flash_model": cfg.deepseek.flash_model,
                },
                "model_stats": {
                    "total_calls": stats.total_calls,
                    "prompt_tokens": stats.prompt_tokens,
                    "completion_tokens": stats.completion_tokens,
                    "total_tokens": stats.total_tokens,
                    "last_tier": stats.last_tier,
                    "last_model": stats.last_model,
                    "last_elapsed_ms": stats.last_elapsed_ms,
                    "last_timestamp": stats.last_timestamp,
                },
                "balance": dict(self._balance_cache),
                "layers": {
                    "layer0_asr": f"{cfg.asr.model_size}/{cfg.asr.device}/{cfg.asr.compute_type}",
                    "layer1_observer": "GDI BitBlt -> PrintWindow (0 MB) + UIA single-cache",
                    "layer2_cap_bg": f"{sched.bg_active_count}/{sched.max_bg_concurrency}" if sched else "0/4",
                    "layer2_history_turns": len(hist.turns) if hist else 0,
                    "layer3_seat_locked": bool(sched.is_seat_locked) if sched else False,
                    "layer3_human_takeover": takeover_active,
                    "layer4_guardrails": "active",
                },
                "pending_approval": self._pending_approval,
                "agent_runtime": dict(self._agent_runtime),
                "recent_events": recent_evs,
                "recent_artifacts": self._list_recent_artifacts(),
            }
        )

    # -------------------------------------------------------------------------
    # Command Handlers
    # -------------------------------------------------------------------------

    async def _cmd_get_snapshot(self, _params: dict[str, Any]) -> dict[str, Any]:
        from deskpilot.main import _query_process_vram_mb

        self._vram_mb = await asyncio.to_thread(_query_process_vram_mb)
        snap = self.build_snapshot()
        self.mirror.write_snapshot(snap)
        return snap

    async def _cmd_send_command(self, params: dict[str, Any]) -> dict[str, Any]:
        text = str(params.get("text") or "").strip()
        if not text:
            raise ValueError("Missing 'text' parameter")
        mirror_fs = bool(params.get("mirror_to_feishu", True))
        results = await self.app.submit_local_command(text, mirror_to_feishu=mirror_fs)
        self.mirror.write_snapshot(self.build_snapshot())
        return {"accepted": True, "count": len(results)}

    async def _cmd_approve_card(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = str(params.get("task_id") or "").strip()
        action = str(params.get("action") or "approve").strip()
        label = str(params.get("label") or action).strip()
        if not task_id:
            raise ValueError("Missing 'task_id' parameter")
        ok = bool(self.app.gateway.resolve_approval_local(task_id, action, label))
        if ok and self._pending_approval and self._pending_approval.get("task_id") == task_id:
            self._pending_approval = None
        self.mirror.write_snapshot(self.build_snapshot())
        return {"resolved": ok, "task_id": task_id, "action": action}

    async def _cmd_set_default_agent(self, params: dict[str, Any]) -> dict[str, Any]:
        raw = str(params.get("default_agent") or params.get("agent") or "").strip()
        canonical = normalize_agent_name(raw)
        if self.config_path.is_file():
            update_default_agent(self.config_path, canonical)
        self.app.set_default_agent(canonical)
        self.mirror.write_snapshot(self.build_snapshot())
        return {"default_agent": canonical}

    async def _cmd_update_models(self, params: dict[str, Any]) -> dict[str, Any]:
        r_m = params.get("reasoner_model")
        c_m = params.get("chat_model")
        f_m = params.get("flash_model")
        if self.config_path.is_file():
            update_deepseek_models(
                self.config_path,
                reasoner_model=(str(r_m) if r_m is not None else None),
                chat_model=(str(c_m) if c_m is not None else None),
                flash_model=(str(f_m) if f_m is not None else None),
            )
        if r_m:
            self.app.config.deepseek.reasoner_model = str(r_m).strip()
        if c_m:
            self.app.config.deepseek.chat_model = str(c_m).strip()
        if f_m:
            self.app.config.deepseek.flash_model = str(f_m).strip()
        if getattr(self.app, "llm", None) is not None:
            self.app.llm.update_models(
                reasoner_model=(str(r_m) if r_m else None),
                chat_model=(str(c_m) if c_m else None),
                flash_model=(str(f_m) if f_m else None),
            )
        self.mirror.write_snapshot(self.build_snapshot())
        return {
            "reasoner_model": self.app.config.deepseek.reasoner_model,
            "chat_model": self.app.config.deepseek.chat_model,
            "flash_model": self.app.config.deepseek.flash_model,
        }

    async def _cmd_refresh_balance(self, _params: dict[str, Any]) -> dict[str, Any]:
        snap = await fetch_deepseek_balance(
            self.app.config.deepseek.base_url,
            self.app.config.deepseek.api_key,
        )
        self._balance_cache = {
            "ok": snap.ok,
            "supported": snap.supported,
            "is_available": snap.is_available,
            "summary_text": snap.summary_text,
            "checked_at": snap.checked_at,
            "items": [
                {
                    "currency": it.currency,
                    "total_balance": it.total_balance,
                    "granted_balance": it.granted_balance,
                    "topped_up_balance": it.topped_up_balance,
                }
                for it in snap.items
            ],
        }
        self.mirror.write_snapshot(self.build_snapshot())
        return dict(self._balance_cache)

    async def _cmd_reset_takeover(self, _params: dict[str, Any]) -> dict[str, Any]:
        await asyncio.to_thread(self.app.core.reset_human_takeover)
        self.mirror.write_snapshot(self.build_snapshot())
        return {"reset": True}

    async def _cmd_clear_history(self, _params: dict[str, Any]) -> dict[str, Any]:
        hist = getattr(self.app, "history", None)
        if hist is not None and hasattr(hist, "_turns"):
            hist._turns.clear()
        self.mirror.write_snapshot(self.build_snapshot())
        return {"cleared": True}

    async def _cmd_screenshot(self, params: dict[str, Any]) -> dict[str, Any]:
        mirror_fs = bool(params.get("mirror_to_feishu", True))
        await self.app.submit_local_command("截屏", mirror_to_feishu=mirror_fs)
        self.mirror.write_snapshot(self.build_snapshot())
        return {"ok": True}

    async def _cmd_agent_control(self, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action") or "").strip().lower()
        if not action:
            raise ValueError("Missing 'action' parameter")
        res = self.app.control_active_agent(action)
        if isinstance(res.get("state"), dict):
            self._agent_runtime = dict(res["state"])
        self.mirror.write_snapshot(self.build_snapshot())
        return res

    async def _cmd_set_step_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        mode = str(params.get("step_mode") or params.get("mode") or "auto").strip().lower()
        canonical = self.app.set_step_mode(mode)
        self._agent_runtime["step_mode"] = canonical
        self.mirror.write_snapshot(self.build_snapshot())
        return {"step_mode": canonical}

    async def _cmd_set_permission_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        raw = str(params.get("permission_mode") or params.get("mode") or "strict").strip()
        canonical = normalize_permission_mode(raw)
        if self.config_path.is_file():
            update_permission_mode(canonical, self.config_path)
        self.app.set_permission_mode(canonical, persist=False)
        self._agent_runtime["permission_mode"] = canonical
        self.mirror.write_snapshot(self.build_snapshot())
        return {"permission_mode": canonical}

    async def _cmd_service_restart(self, _params: dict[str, Any]) -> dict[str, Any]:
        if self._on_restart is not None:
            await self._on_restart()
            return {"restarted": True}
        self.event_bus.emit("service_state", component="daemon", state="running", detail="收到重启指令")
        return {"restarted": False, "detail": "no restart hook bound"}

    async def _cmd_service_stop(self, _params: dict[str, Any]) -> dict[str, Any]:
        if self._stop_event is not None:
            self._stop_event.set()
            return {"stopping": True}
        return {"stopping": False}


def attach_diagnostic_mirror(
    app: Any,
    event_bus: RuntimeEventBus,
    *,
    logs_dir: Path | None = None,
) -> Callable[[], None]:
    """Attach standalone DiagnosticMirror (`logs/ui_state_snapshot.json` & `ui_events.jsonl`) without IPC."""
    helper = LocalIpcServer(
        app,
        event_bus,
        host="127.0.0.1",
        port=0,
        logs_dir=logs_dir,
    )
    helper.mirror.write_snapshot(helper.build_snapshot())

    def _on_event(ev: RuntimeEvent) -> None:
        p = ev.payload
        if ev.kind == "service_state":
            comp = str(p.get("component") or "daemon")
            st = str(p.get("state") or "")
            if comp == "daemon" and st:
                helper._service_state = st
            elif comp == "feishu_ws" and st:
                helper._feishu_ws_state = st
        elif ev.kind == "approval_pending":
            helper._pending_approval = dict(p)
        elif ev.kind == "approval_cleared":
            cleared_tid = str(p.get("task_id") or "")
            if helper._pending_approval and (
                not cleared_tid or helper._pending_approval.get("task_id") == cleared_tid
            ):
                helper._pending_approval = None
        elif ev.kind == "feishu_in" and p.get("msg_type") == "card_action":
            if helper._pending_approval and helper._pending_approval.get("task_id") == p.get("task_id"):
                helper._pending_approval = None
        elif ev.kind == "agent_step":
            helper._agent_runtime = dict(p)
        helper.mirror.append_event(ev)
        helper.mirror.write_snapshot(helper.build_snapshot())

    unsub = event_bus.subscribe(_on_event)

    def _detach() -> None:
        try:
            unsub()
        except Exception:
            pass
        helper.mirror.write_snapshot(helper.build_snapshot())

    return _detach
