"""Phase 6 Verification Suite: Zero-VRAM Desktop Control Center, Telemetry, Balance & Shortcut.

Automated acceptance gates:
  Gate 1: RuntimeEventBus pub/sub, ring-buffer truncation (max_events), ModelUsageStats,
          and strict secret redaction (zero API keys / app_secrets / Bearer tokens leaked)
  Gate 2: DeepSeek `/user/balance` official JSON parsing + relay HTTP 404 graceful degradation
  Gate 3: `update_deepseek_models` surgical TOML update preserving comments and secrets 100%
  Gate 4: `DeskPilotApp.submit_local_command` end-to-end local pipeline + EventBus & History sync
  Gate 5: Multi-size `deskpilot.ico` validity + Desktop `DeskPilot.lnk` shortcut properties & PS5.1 check
  Gate 6: Tkinter `DeskPilotDesktopUI` live create/render/event-pump/destroy smoke + 0 MB GPU VRAM!
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx
from PIL import Image

from deskpilot.config import DeepSeekConfig, DeskPilotConfig, FeishuConfig, update_deepseek_models
from deskpilot.core_bridge import TakeoverState
from deskpilot.main import DeskPilotApp
from deskpilot.telemetry import RuntimeEvent, RuntimeEventBus
from deskpilot.ui.balance import fetch_deepseek_balance
from deskpilot.ui.icon import default_icon_path, ensure_app_icon


def _check_vram_mb() -> int:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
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
# Gate 1: RuntimeEventBus Sync, Ring Truncation & Secret Redaction
# =============================================================================

def test_gate1_event_bus_and_redaction() -> None:
    bus = RuntimeEventBus(max_events=20)
    seen: list[RuntimeEvent] = []
    unsub = bus.subscribe(seen.append)

    for i in range(35):
        bus.emit("feishu_in", source="feishu", msg_type="text", text=f"msg-{i}")

    assert len(seen) == 35
    recent = bus.recent(limit=50)
    assert len(recent) == 20, f"Expected ring buffer cap=20, got {len(recent)}"
    assert recent[0].payload["text"] == "msg-15" and recent[-1].payload["text"] == "msg-34"

    # Secret redaction: sensitive keys & sk-/Bearer patterns MUST be masked
    ev_sec = bus.emit(
        "log_line",
        level="INFO",
        api_key="sk-supersecretkey1234567890",
        app_secret="my_top_secret_app_value",
        message="Header Authorization: Bearer tok_abcdef123456789 and sk-leak999999999",
    )
    dumped = json.dumps(ev_sec.payload, ensure_ascii=False)
    assert "sk-supersecretkey1234567890" not in dumped
    assert "my_top_secret_app_value" not in dumped
    assert "tok_abcdef123456789" not in dumped
    assert "sk-leak999999999" not in dumped
    assert ev_sec.payload["api_key"] == "[REDACTED]"
    assert ev_sec.payload["app_secret"] == "[REDACTED]"

    # Model usage aggregation
    bus.emit("model_call", tier="reasoner", model="deepseek-v4-pro", elapsed_ms=1234.5, prompt_tokens=300, completion_tokens=150)
    bus.emit("model_call", tier="step_action", model="deepseek-flash", elapsed_ms=210.0, prompt_tokens=100, completion_tokens=50)
    stats = bus.get_model_stats()
    assert stats.total_calls == 2
    assert stats.prompt_tokens == 400 and stats.completion_tokens == 200 and stats.total_tokens == 600
    assert stats.last_tier == "step_action" and stats.last_model == "deepseek-flash"

    unsub()
    bus.emit("feishu_out", msg_type="text", text="after-unsub")
    assert len(seen) == 38  # 35 + 1 log + 2 model_call (unsubscribed before after-unsub)

    print(
        "[Gate 1] RuntimeEventBus: ring_cap=20/35, secret_redaction=100%, "
        "model_stats(calls=2, tokens=600) -> PASS"
    )


# =============================================================================
# Gate 2: DeepSeek /user/balance Official Parsing & Relay 404 Degradation
# =============================================================================

async def test_gate2_balance_api() -> None:
    seen_auth_headers: list[str] = []

    def _official_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/user/balance", f"Unexpected path: {request.url}"
        seen_auth_headers.append(request.headers.get("authorization", ""))
        return httpx.Response(
            200,
            json={
                "is_available": True,
                "balance_infos": [
                    {
                        "currency": "CNY",
                        "total_balance": "128.50",
                        "granted_balance": "10.00",
                        "topped_up_balance": "118.50",
                    }
                ],
            },
        )

    snap_ok = await fetch_deepseek_balance(
        "https://api.deepseek.com/v1",
        "sk-mock-balance-test",
        transport=httpx.MockTransport(_official_handler),
    )
    assert snap_ok.ok and snap_ok.supported and snap_ok.is_available
    assert len(snap_ok.items) == 1
    assert snap_ok.items[0].currency == "CNY" and snap_ok.items[0].total_balance == "128.50"
    assert snap_ok.items[0].granted_balance == "10.00" and snap_ok.items[0].topped_up_balance == "118.50"
    assert "128.50" in snap_ok.summary_text and "sk-mock-balance-test" not in snap_ok.summary_text
    assert seen_auth_headers == ["Bearer sk-mock-balance-test"]

    def _relay_404_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not Found")

    snap_404 = await fetch_deepseek_balance(
        "https://relay.example.local/v1",
        "sk-mock-relay",
        transport=httpx.MockTransport(_relay_404_handler),
    )
    assert not snap_404.ok and not snap_404.supported
    assert "不支持" in snap_404.summary_text

    print(
        "[Gate 2] DeepSeek balance: official_json(CNY 128.50)=PASS, "
        "relay_404_graceful_degrade(supported=False)=PASS -> PASS"
    )


# =============================================================================
# Gate 3: Safe Surgical `update_deepseek_models` (Preserves Comments & Secrets)
# =============================================================================

def test_gate3_surgical_model_config_update() -> None:
    sample_toml = (
        "# Top comment must stay intact\n"
        "[feishu]\n"
        'app_id = "cli_keep_me_123"\n'
        'app_secret = "sec_keep_me_456"\n'
        'owner_open_id = "ou_keep_me_789"\n'
        "\n"
        "[deepseek]\n"
        'api_key = "sk-keep-my-secret-intact"\n'
        'base_url = "https://api.deepseek.com"\n'
        'reasoner_model = "deepseek-v4-pro"  # inline comment\n'
        'chat_model = "deepseek-flash"\n'
        'flash_model = "deepseek-flash"\n'
    )
    with tempfile.TemporaryDirectory(prefix="deskpilot_cfg_p6_") as td:
        cfg_file = Path(td) / "config.toml"
        cfg_file.write_text(sample_toml, encoding="utf-8")

        update_deepseek_models(
            cfg_file,
            reasoner_model="deepseek-reasoner",
            chat_model="deepseek-chat",
            flash_model="deepseek-flash",
        )

        new_text = cfg_file.read_text(encoding="utf-8")
        assert "# Top comment must stay intact" in new_text
        assert "# inline comment" in new_text
        parsed = tomllib.loads(new_text)
        assert parsed["feishu"]["app_id"] == "cli_keep_me_123"
        assert parsed["feishu"]["app_secret"] == "sec_keep_me_456"
        assert parsed["feishu"]["owner_open_id"] == "ou_keep_me_789"
        assert parsed["deepseek"]["api_key"] == "sk-keep-my-secret-intact"
        assert parsed["deepseek"]["reasoner_model"] == "deepseek-reasoner"
        assert parsed["deepseek"]["chat_model"] == "deepseek-chat"
        assert parsed["deepseek"]["flash_model"] == "deepseek-flash"

    print("[Gate 3] update_deepseek_models: surgical_update=True, comments_and_secrets_preserved=100% -> PASS")


# =============================================================================
# Gate 4: `DeskPilotApp.submit_local_command` Closed Loop
# =============================================================================

async def test_gate4_submit_local_command() -> None:
    bus = RuntimeEventBus(max_events=100)
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="", app_secret="", owner_open_id=""),
        deepseek=DeepSeekConfig(api_key=""),
    )
    app = DeskPilotApp(cfg, event_bus=bus)

    reset_calls = {"n": 0}

    class _FakeCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(takeover=False, reason="", distance_px=0.0, timestamp_ms=0)

        def reset_human_takeover(self) -> None:
            reset_calls["n"] += 1

    app.core = _FakeCore()  # type: ignore[assignment]
    app.scheduler.core = app.core

    res_stat = await app.submit_local_command("任务状态", mirror_to_feishu=False)
    assert res_stat == ["status_sent"]
    res_rst = await app.submit_local_command("复位接管", mirror_to_feishu=False)
    assert res_rst == ["takeover_reset"]
    assert reset_calls["n"] >= 2
    assert len(app.history.turns) == 2

    ev_in = [e for e in bus.recent() if e.kind == "feishu_in" and e.payload.get("source") == "desktop_ui"]
    ev_out = [e for e in bus.recent() if e.kind == "feishu_out"]
    assert len(ev_in) == 2 and ev_in[0].payload["text"] == "任务状态"
    assert len(ev_out) >= 2 and "当前状态" in ev_out[0].payload["text"]

    print(
        "[Gate 4] submit_local_command: local_pipeline(status+reset_takeover)=PASS, "
        "history_turns=2, event_bus_sync=True -> PASS"
    )


# =============================================================================
# Gate 5: Multi-size Icon (`deskpilot.ico`) & Desktop Shortcut (`DeskPilot.lnk`)
# =============================================================================

def test_gate5_icon_and_desktop_shortcut() -> None:
    ps_script = REPO_ROOT / "scripts" / "Install-DesktopShortcut.ps1"
    assert ps_script.is_file(), "Missing scripts/Install-DesktopShortcut.ps1"
    ps_text = ps_script.read_text(encoding="utf-8")
    assert "&&" not in ps_text, "Install-DesktopShortcut.ps1 MUST NOT use bash/PS7 '&&' syntax!"

    ico_path = ensure_app_icon()
    assert ico_path == default_icon_path() and ico_path.is_file() and ico_path.stat().st_size > 1000
    with Image.open(ico_path) as im:
        assert im.format == "ICO"
        assert im.size[0] >= 32 and im.size[1] >= 32

    desktop_lnk = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / "DeskPilot.lnk"
    assert desktop_lnk.is_file(), f"Desktop shortcut not found: {desktop_lnk}"

    # Read back shortcut properties via WScript.Shell in PowerShell 5.1
    ps_verify = (
        "$sh = New-Object -ComObject WScript.Shell; "
        f"$sc = $sh.CreateShortcut('{desktop_lnk}'); "
        "[pscustomobject]@{TargetPath=$sc.TargetPath; Arguments=$sc.Arguments; "
        "WorkingDirectory=$sc.WorkingDirectory; IconLocation=$sc.IconLocation} | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_verify],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert proc.returncode == 0, f"Shortcut verification failed: {proc.stderr}"
    meta = json.loads(proc.stdout.strip())
    tgt_low = meta["TargetPath"].lower()
    is_qt_exe = tgt_low.endswith("deskpilot.exe")
    is_legacy_tk = tgt_low.endswith("pythonw.exe") and ("-m deskpilot.ui" in meta["Arguments"])
    assert is_qt_exe or is_legacy_tk, f"Unexpected DeskPilot.lnk target/args: {meta}"
    assert Path(meta["WorkingDirectory"]).resolve() == REPO_ROOT.resolve()
    assert "deskpilot.ico" in meta["IconLocation"].lower()

    print(
        f"[Gate 5] Icon & Shortcut: deskpilot.ico({ico_path.stat().st_size} B, valid ICO)=PASS, "
        f"DeskPilot.lnk({Path(meta['TargetPath']).name})=PASS -> PASS"
    )


# =============================================================================
# Gate 6: Tkinter Main Window Smoke Test + Strict 0 MB GPU VRAM
# =============================================================================

def test_gate6_tkinter_ui_smoke_and_zero_vram() -> None:
    from deskpilot.ui.app import DeskPilotDesktopUI

    bus = RuntimeEventBus(max_events=100)
    with tempfile.TemporaryDirectory(prefix="deskpilot_ui_smoke_") as td:
        tmp_cfg = Path(td) / "config.toml"
        tmp_cfg.write_text(
            '[feishu]\napp_id = ""\napp_secret = ""\nowner_open_id = ""\n'
            '[deepseek]\napi_key = ""\nreasoner_model = "deepseek-v4-pro"\nchat_model = "deepseek-flash"\nflash_model = "deepseek-flash"\n',
            encoding="utf-8",
        )
        ui = DeskPilotDesktopUI(
            config_path=tmp_cfg,
            auto_start_service=False,
            enable_tray=False,
            event_bus=bus,
        )
        try:
            ui.root.update_idletasks()
            ui.root.update()
            bus.emit("feishu_in", source="feishu", msg_type="text", text="手机发来测试消息")
            bus.emit("feishu_out", msg_type="text", text="DeskPilot 测试回执")
            bus.emit("model_call", tier="step_action", model="deepseek-flash", elapsed_ms=180.0, prompt_tokens=80, completion_tokens=20)
            bus.emit(
                "approval_pending",
                task_id="smoke-appr-1",
                title="🔴 红灯确认测试",
                summary="测试内嵌审批条渲染",
                options=[{"action": "approve", "label": "确认", "type": "danger"}, {"action": "cancel", "label": "取消", "type": "default"}],
            )
            ui._poll_events()
            ui.root.update_idletasks()
            ui.root.update()

            feed_text = ui.txt_feed.get("1.0", "end")
            assert "手机发来测试消息" in feed_text and "DeskPilot 测试回执" in feed_text
            assert ui._pending_approval is not None and ui._pending_approval["task_id"] == "smoke-appr-1"
            assert "调用：1 次" in ui.lbl_model_stats.cget("text")
        finally:
            ui.shutdown_and_exit()

    assert importlib.util.find_spec("torch") is None, "PyTorch MUST NOT be installed!"
    vram_mb = _check_vram_mb()
    assert vram_mb == 0, f"Expected 0 MB GPU VRAM after Tkinter UI smoke, got {vram_mb} MB!"

    print(
        f"[Gate 6] Tkinter UI smoke & Zero VRAM: window_create+events+approval_bar+destroy=PASS, "
        f"torch_installed=False, gpu_vram={vram_mb} MB -> PASS"
    )


async def _run_all() -> int:
    print("=" * 74)
    print("DeskPilot Phase 6: Zero-VRAM Desktop Control Center Verification Suite")
    print("=" * 74)
    test_gate1_event_bus_and_redaction()
    await test_gate2_balance_api()
    test_gate3_surgical_model_config_update()
    await test_gate4_submit_local_command()
    test_gate5_icon_and_desktop_shortcut()
    test_gate6_tkinter_ui_smoke_and_zero_vram()
    print("=" * 74)
    print("ALL PHASE 6 GATES PASSED (6/6)!")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run_all()))
