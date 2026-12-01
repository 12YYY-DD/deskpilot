"""Phase 7A Verification Suite: Local C/S IPC Server, Flashless VRAM Check, Agent Selector & ChatGPT Desktop.

Automated acceptance gates:
  Gate 1: `_query_process_vram_mb()` passes `CREATE_NO_WINDOW` (eliminates conhost black-window flash)
  Gate 2: `AgentConfig` alias normalization + `update_default_agent` surgical TOML update (100% secret/comment preservation)
  Gate 3: Unified agent routing priority (explicit Antigravity / explicit ChatGPT / generic -> default_agent)
          + tightened `targets_repo` check (`deskpilot_caption.txt` does NOT skip Playground)
  Gate 4: `ChatGPTDesktopController` `chatgpt.exe` process match (browser excluded), new chat, file/prompt paste,
          and 0-click compliance `human_handoff` hard-stop
  Gate 5: `LocalIpcServer` loopback `127.0.0.1` WebSocket auth rejection (4001), `get_snapshot`, `set_default_agent`,
          `send_command`, `approve_card`, real-time `event` broadcast, and 100% redacted `logs/ui_state_snapshot.json`
          & `logs/ui_events.jsonl` + strict 0 MB GPU VRAM!
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import websockets
from websockets.exceptions import ConnectionClosed

from deskpilot.adapters import chatgpt_desktop as cg_mod
from deskpilot.adapters.chatgpt_desktop import ChatGPTDesktopController
from deskpilot.config import (
    AgentConfig,
    DeepSeekConfig,
    DeskPilotConfig,
    FeishuConfig,
    normalize_agent_name,
    update_default_agent,
)
from deskpilot.core_bridge import TakeoverState, UIASnapshot, UIElement, WindowEntry
from deskpilot.ipc_server import LocalIpcServer
from deskpilot.main import (
    DeskPilotApp,
    _query_process_vram_mb,
    _resolve_delegate_agent,
    _should_target_deskpilot_repo,
)
from deskpilot.scheduler import ResourceLockScheduler, SubTaskSpec
from deskpilot.telemetry import RuntimeEventBus


def _check_vram_mb() -> int:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return 0
        pid = os.getpid()
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0].isdigit() and int(parts[0]) == pid:
                return int(float(parts[1]))
    except Exception:
        pass
    return 0


# =============================================================================
# Gate 1: Flashless `nvidia-smi` VRAM Check (`CREATE_NO_WINDOW`)
# =============================================================================

def test_gate1_flashless_vram_query() -> None:
    src = inspect.getsource(_query_process_vram_mb)
    assert "CREATE_NO_WINDOW" in src, "_query_process_vram_mb MUST pass CREATE_NO_WINDOW!"

    seen_flags: list[int] = []

    def _fake_run(*args: Any, **kwargs: Any) -> Any:
        seen_flags.append(int(kwargs.get("creationflags", 0)))
        return SimpleNamespace(returncode=0, stdout="")

    with patch("deskpilot.main.subprocess.run", side_effect=_fake_run):
        res = _query_process_vram_mb()
    assert res == "0 MB"
    expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    assert seen_flags == [expected_flag] and expected_flag != 0

    print("[Gate 1] Flashless nvidia-smi: CREATE_NO_WINDOW verified (0 conhost flash) -> PASS")


# =============================================================================
# Gate 2: AgentConfig Alias Normalization & Surgical `update_default_agent`
# =============================================================================

def test_gate2_agent_config_and_surgical_update() -> None:
    assert normalize_agent_name("antigravity") == "antigravity"
    assert normalize_agent_name("agy") == "antigravity"
    assert normalize_agent_name("chatgpt") == "chatgpt_desktop"
    assert normalize_agent_name("GPT") == "chatgpt_desktop"
    assert AgentConfig(default_agent="gpt").default_agent == "chatgpt_desktop"  # type: ignore[arg-type]

    bad_raised = False
    try:
        normalize_agent_name("unknown_bot")
    except ValueError:
        bad_raised = True
    assert bad_raised, "Invalid default_agent MUST raise ValueError!"

    sample_toml = (
        "# Header comment preserved\n"
        "[feishu]\n"
        'app_id = "cli_secret_id"\n'
        'app_secret = "sec_keep_intact"\n'
        'owner_open_id = "ou_owner_7a"\n'
        "\n"
        "[deepseek]\n"
        'api_key = "sk-keep-me-safe-7a"\n'
        'base_url = "https://api.deepseek.com"\n'
    )
    with tempfile.TemporaryDirectory(prefix="deskpilot_p7a_cfg_") as td:
        cfg_file = Path(td) / "config.toml"
        cfg_file.write_text(sample_toml, encoding="utf-8")

        # Case A: `[agent]` does not exist yet -> appends cleanly
        update_default_agent(cfg_file, "chatgpt")
        txt1 = cfg_file.read_text(encoding="utf-8")
        assert "# Header comment preserved" in txt1
        parsed1 = tomllib.loads(txt1)
        assert parsed1["agent"]["default_agent"] == "chatgpt_desktop"
        assert parsed1["feishu"]["app_secret"] == "sec_keep_intact"
        assert parsed1["deepseek"]["api_key"] == "sk-keep-me-safe-7a"

        # Case B: `[agent]` exists -> updates in place cleanly
        update_default_agent(cfg_file, "agy")
        parsed2 = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        assert parsed2["agent"]["default_agent"] == "antigravity"
        assert parsed2["deepseek"]["api_key"] == "sk-keep-me-safe-7a"

    print("[Gate 2] AgentConfig & update_default_agent: aliases+surgical_toml+secrets_preserved=100% -> PASS")


# =============================================================================
# Gate 3: Unified Agent Routing Priority & Tightened `targets_repo` Guard
# =============================================================================

def test_gate3_agent_routing_and_repo_guard() -> None:
    s_agy = SubTaskSpec(task_id="t1", intent="antigravity", summary="让 Antigravity 写脚本", raw_text="让 Antigravity 写脚本")
    s_gpt = SubTaskSpec(task_id="t2", intent="chatgpt", summary="交给 GPT 写文案", raw_text="交给 GPT 写文案", params={"explicit_agent": "chatgpt"})
    s_web = SubTaskSpec(task_id="t3", intent="chatgpt", summary="用网页版 ChatGPT 查资料", raw_text="用网页版 ChatGPT 查资料")
    s_gen = SubTaskSpec(task_id="t4", intent="chatgpt", summary="让智能体写两句文案", raw_text="让智能体写两句文案", params={"explicit_agent": ""})
    s_del = SubTaskSpec(task_id="t5", intent="delegate_agent", summary="交给智能体整理笔记", raw_text="交给智能体整理笔记")

    # Explicit mentions ALWAYS win regardless of default_agent
    assert _resolve_delegate_agent(s_agy, "chatgpt_desktop") == "antigravity"
    assert _resolve_delegate_agent(s_gpt, "antigravity") == "chatgpt_desktop"
    assert _resolve_delegate_agent(s_web, "antigravity") == "chatgpt_web"

    # Generic "让智能体 / 交给智能体" strictly follows default_agent!
    assert _resolve_delegate_agent(s_gen, "antigravity") == "antigravity"
    assert _resolve_delegate_agent(s_gen, "chatgpt_desktop") == "chatgpt_desktop"
    assert _resolve_delegate_agent(s_del, "antigravity") == "antigravity"
    assert _resolve_delegate_agent(s_del, "chatgpt_desktop") == "chatgpt_desktop"

    # Tightened targets_repo guard: filename with "deskpilot_" MUST NOT skip Playground!
    assert not _should_target_deskpilot_repo("根据 deskpilot_caption.txt 写一段朋友圈文案")
    assert not _should_target_deskpilot_repo("帮我给 deskpilot 截图配文")
    assert _should_target_deskpilot_repo("帮我修改 deskpilot项目 中的配置文件")
    assert _should_target_deskpilot_repo("检查 E:\\deskpilot 的架构并修 bug")
    assert _should_target_deskpilot_repo("在当前仓库里重构代码")

    print("[Gate 3] Agent routing & targets_repo guard: explicit_wins=True, generic_follows_default=True, no_false_repo=True -> PASS")


# =============================================================================
# Gate 4: ChatGPTDesktopController Process Match, Paste & 0-Click Handoff
# =============================================================================

async def test_gate4_chatgpt_desktop_controller() -> None:
    events: list[tuple[str, Any]] = []
    mode = {"handoff": False}

    class _FakeDesktopCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(takeover=False, reason="", distance_px=0.0, timestamp_ms=0)

        def list_windows(self) -> list[WindowEntry]:
            return [
                WindowEntry(hwnd=1001, title="ChatGPT - Microsoft Edge", pid=11, rect=(0, 0, 1280, 800), minimized=False, foreground=True),
                WindowEntry(hwnd=2002, title="ChatGPT", pid=22, rect=(100, 100, 1100, 760), minimized=False, foreground=False),
            ]

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            events.append(("focus", hwnd))
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            if mode["handoff"]:
                return UIASnapshot(
                    window_title="ChatGPT - 请重新登录",
                    hwnd=hwnd,
                    rect=(100, 100, 1100, 760),
                    elapsed_ms=3.0,
                    elements=[UIElement(1, "Text", "扫码登录或完成人机验证", "", (200, 200, 500, 240))],
                )
            return UIASnapshot(
                window_title="ChatGPT",
                hwnd=hwnd,
                rect=(100, 100, 1100, 760),
                elapsed_ms=4.0,
                elements=[
                    UIElement(1, "Button", "新聊天", "", (120, 140, 220, 176), enabled=True),
                    UIElement(2, "Edit", "询问任何问题", "", (260, 660, 1020, 720), enabled=True),
                ],
            )

        def click(self, x: int, y: int, button: str = "left") -> None:
            events.append(("click", (x, y)))

        def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
            events.append(("hotkey", list(keys)))

        def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
            events.append(("paste_text", text))

        def paste_files_atomic(self, paths: list[str], restore_clipboard: bool = True) -> None:
            events.append(("paste_files", list(paths)))

        def key(self, key_name: str, allow_esc: bool = False) -> None:
            events.append(("key", key_name))

    fake_core = _FakeDesktopCore()
    sched = ResourceLockScheduler(fake_core)  # type: ignore[arg-type]
    ctl = ChatGPTDesktopController(fake_core, sched)  # type: ignore[arg-type]

    orig_proc = cg_mod._get_proc_name_lower
    try:
        cg_mod._get_proc_name_lower = lambda pid: {11: "msedge.exe", 22: "chatgpt.exe"}.get(pid, "")
        found = ctl.find_chatgpt_window(fake_core.list_windows())
        assert found is not None and found.hwnd == 2002, f"Must match chatgpt.exe (2002), not msedge.exe! got {found}"

        with tempfile.TemporaryDirectory(prefix="deskpilot_cg_file_") as td:
            sample_img = Path(td) / "landscape.jpg"
            sample_img.write_bytes(b"\xff\xd8\xff\xd9")

            res = await ctl.send_to_window(
                "cg-1",
                "请帮我给这张图写两句诗意文案",
                open_new_chat=True,
                submit_after_paste=True,
                context_files=[sample_img],
            )
            assert res.ok and res.status == "completed" and res.target_hwnd == 2002
            assert ("click", (170, 158)) in events  # New chat clicked
            assert ("click", (640, 690)) in events  # Prompt box clicked
            assert ("paste_files", [str(sample_img)]) in events
            pasted_texts = [v for k, v in events if k == "paste_text"]
            assert len(pasted_texts) == 1 and str(sample_img) in pasted_texts[0] and "@" not in pasted_texts[0]
            assert ("key", "enter") in events

        # Compliance handoff hard-stop -> strictly 0 clicks!
        events.clear()
        mode["handoff"] = True
        res_ho = await ctl.send_to_window("cg-ho", "写文案", target_hwnd=2002)
        assert not res_ho.ok and res_ho.status == "human_handoff"
        assert not any(k == "click" for k, _ in events), f"Handoff MUST execute 0 clicks! events={events}"
    finally:
        cg_mod._get_proc_name_lower = orig_proc

    print("[Gate 4] ChatGPTDesktopController: proc_match(chatgpt.exe)=PASS, new_chat+paste_files+enter=PASS, handoff_0_clicks=PASS -> PASS")


# =============================================================================
# Gate 5: LocalIpcServer Loopback WebSocket Auth, Commands, Broadcast & Redacted Mirrors
# =============================================================================

async def test_gate5_ipc_server_and_mirrors() -> None:
    bus = RuntimeEventBus(max_events=200)
    with tempfile.TemporaryDirectory(prefix="deskpilot_p7a_ipc_") as td:
        tmp_root = Path(td)
        cfg_file = tmp_root / "config.toml"
        cfg_file.write_text(
            '[feishu]\napp_id = "cli_ipc_test"\napp_secret = "sec_super_secret_ipc"\nowner_open_id = "ou_ipc_owner"\n'
            '[deepseek]\napi_key = "sk-super-secret-ipc-key-9999"\nbase_url = "https://api.deepseek.com"\n'
            '[agent]\ndefault_agent = "antigravity"\n',
            encoding="utf-8",
        )
        logs_dir = tmp_root / "logs"

        cfg = DeskPilotConfig(
            feishu=FeishuConfig(app_id="cli_ipc_test", app_secret="sec_super_secret_ipc", owner_open_id="ou_ipc_owner"),
            deepseek=DeepSeekConfig(api_key="sk-super-secret-ipc-key-9999"),
            agent=AgentConfig(default_agent="antigravity"),
        )
        app = DeskPilotApp(cfg, event_bus=bus)

        class _FakeIpcCore:
            _initialized = False

            def is_human_takeover(self) -> TakeoverState:
                return TakeoverState(takeover=False, reason="", distance_px=0.0, timestamp_ms=0)

            def reset_human_takeover(self) -> None:
                return None

        app.core = _FakeIpcCore()  # type: ignore[assignment]
        app.scheduler.core = app.core

        server = LocalIpcServer(
            app,
            bus,
            host="127.0.0.1",
            port=0,  # OS-assigned ephemeral loopback port
            config_path=cfg_file,
            logs_dir=logs_dir,
        )
        port = await server.start()
        assert port > 0
        secret_tok = server.auth_token

        try:
            # 5a. Unauthorized connection (bad token) MUST be closed with code 4001!
            rejected_4001 = False
            async with websockets.connect(f"ws://127.0.0.1:{port}/?token=wrong_token_xyz") as bad_ws:
                try:
                    await asyncio.wait_for(bad_ws.recv(), timeout=2.0)
                except ConnectionClosed as exc:
                    rejected_4001 = (exc.code == 4001)
            assert rejected_4001, "Invalid token MUST be rejected with close code 4001!"

            # 5b. Authorized connection via query token -> test commands + live event broadcast
            async with websockets.connect(f"ws://127.0.0.1:{port}/?token={secret_tok}") as ws:
                received_events: list[dict[str, Any]] = []

                async def _rpc(req_id: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                    await ws.send(json.dumps({"type": "cmd", "id": req_id, "method": method, "params": params or {}}))
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=4.0)
                        msg = json.loads(raw)
                        if msg.get("type") == "event":
                            received_events.append(msg)
                            continue
                        if msg.get("type") == "resp" and msg.get("id") == req_id:
                            return msg

                # (1) get_snapshot (verifies live vram_mb refresh + updated layer1_observer wording)
                r_snap = await _rpc("1", "get_snapshot")
                assert r_snap["ok"] and r_snap["protocol"] == "v1"
                assert r_snap["data"]["default_agent"] == "antigravity"
                assert "GDI BitBlt -> PrintWindow (0 MB)" in r_snap["data"]["layers"]["layer1_observer"]

                # (2) set_default_agent -> hot-switches app + persists to config.toml + broadcasts event!
                r_ag = await _rpc("2", "set_default_agent", {"default_agent": "chatgpt_desktop"})
                assert r_ag["ok"] and r_ag["data"]["default_agent"] == "chatgpt_desktop"
                assert app.config.agent.default_agent == "chatgpt_desktop"
                assert tomllib.loads(cfg_file.read_text(encoding="utf-8"))["agent"]["default_agent"] == "chatgpt_desktop"

                # (3) send_command -> runs local pipeline without Feishu network
                r_cmd = await _rpc("3", "send_command", {"text": "任务状态", "mirror_to_feishu": False})
                assert r_cmd["ok"] and r_cmd["data"]["accepted"] is True

                # (4) Same-connection concurrent send_command (waiting on approval) + approve_card -> ZERO head-of-line deadlock!
                orig_submit = app.submit_local_command
                approval_gate_started = asyncio.Event()

                async def _blocking_approval_cmd(text: str, *, mirror_to_feishu: bool = True) -> list[Any]:
                    if text == "__WAIT_APPROVAL__":
                        fut_c = app.gateway.register_approval_waiter("ipc-conc-appr", action_summary="同连接并发审批测试")
                        approval_gate_started.set()
                        dec_c = await asyncio.wait_for(fut_c, timeout=3.0)
                        return [f"approved:{dec_c.action}"]
                    return await orig_submit(text, mirror_to_feishu=mirror_to_feishu)

                app.submit_local_command = _blocking_approval_cmd  # type: ignore[method-assign]
                try:
                    await ws.send(json.dumps({"type": "cmd", "id": "4a", "method": "send_command", "params": {"text": "__WAIT_APPROVAL__", "mirror_to_feishu": False}}))
                    await asyncio.wait_for(approval_gate_started.wait(), timeout=2.0)
                    # Send approve_card on the EXACT SAME WebSocket while 4a is still in-flight!
                    await ws.send(json.dumps({"type": "cmd", "id": "4b", "method": "approve_card", "params": {"task_id": "ipc-conc-appr", "action": "approve", "label": "确认"}}))

                    resps: dict[str, dict[str, Any]] = {}
                    while len(resps) < 2:
                        raw_m = await asyncio.wait_for(ws.recv(), timeout=3.0)
                        m = json.loads(raw_m)
                        if m.get("type") == "event":
                            received_events.append(m)
                        elif m.get("type") == "resp" and m.get("id") in ("4a", "4b"):
                            resps[m["id"]] = m
                    assert resps["4b"]["ok"] and resps["4b"]["data"]["resolved"] is True
                    assert resps["4a"]["ok"] and resps["4a"]["data"]["accepted"] is True
                finally:
                    app.submit_local_command = orig_submit  # type: ignore[method-assign]

                # Drain at least one broadcast event
                for _ in range(5):
                    try:
                        raw_ev = await asyncio.wait_for(ws.recv(), timeout=0.15)
                        m_ev = json.loads(raw_ev)
                        if m_ev.get("type") == "event":
                            received_events.append(m_ev)
                    except asyncio.TimeoutError:
                        break
                assert len(received_events) >= 1, "Expected live broadcast events over WebSocket!"

            # Emit a deliberately dirty log event to verify mirror redaction
            bus.emit("log_line", level="INFO", api_key="sk-super-secret-ipc-key-9999", message="Bearer tok_1234567890abcdef")
            await asyncio.sleep(0.1)

        finally:
            await server.stop()

        # 5c. Verify read-only diagnostic mirrors exist, parse cleanly, and contain ZERO secrets!
        snap_file = logs_dir / "ui_state_snapshot.json"
        ev_file = logs_dir / "ui_events.jsonl"
        assert snap_file.is_file() and ev_file.is_file()

        snap_txt = snap_file.read_text(encoding="utf-8")
        ev_txt = ev_file.read_text(encoding="utf-8")
        snap_obj = json.loads(snap_txt)
        assert snap_obj["default_agent"] == "chatgpt_desktop"
        ev_lines = [json.loads(line) for line in ev_txt.splitlines() if line.strip()]
        assert len(ev_lines) >= 2

        for forbidden in ("sk-super-secret-ipc-key-9999", "sec_super_secret_ipc", secret_tok, "tok_1234567890abcdef"):
            assert forbidden not in snap_txt, f"Secret leaked in ui_state_snapshot.json: {forbidden}"
            assert forbidden not in ev_txt, f"Secret leaked in ui_events.jsonl: {forbidden}"

    assert importlib.util.find_spec("torch") is None
    vram_mb = _check_vram_mb()
    assert vram_mb == 0, f"Expected 0 MB GPU VRAM, got {vram_mb} MB!"

    print(
        f"[Gate 5] LocalIpcServer & Mirrors: auth_4001=PASS, snapshot+set_agent+send_cmd+approve_card+events=PASS, "
        f"mirrors_redacted=100%, gpu_vram={vram_mb} MB -> PASS"
    )


async def _run_all() -> int:
    print("=" * 74)
    print("DeskPilot Phase 7A: Local C/S IPC + Flashless VRAM + Agent Selector Suite")
    print("=" * 74)
    test_gate1_flashless_vram_query()
    test_gate2_agent_config_and_surgical_update()
    test_gate3_agent_routing_and_repo_guard()
    await test_gate4_chatgpt_desktop_controller()
    await test_gate5_ipc_server_and_mirrors()
    print("=" * 74)
    print("ALL PHASE 7A GATES PASSED (5/5)!")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run_all()))
