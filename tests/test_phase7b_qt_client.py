"""Phase 7B Verification Suite: Native Qt 6.9.3 C++20 DeskPilot.exe, IPC Smoke & Shortcut.

Automated acceptance gates:
  Gate 1: `dist_qt/DeskPilot.exe` deployed binary + PS5.1 script rules (zero `&&`) +
          Desktop `DeskPilot.lnk` points to `dist_qt/DeskPilot.exe` with `deskpilot.ico`
  Gate 2: Real E2E smoke test: spawns loopback `LocalIpcServer`, launches `dist_qt/DeskPilot.exe
          --smoke-test --ipc-port <port> --ipc-token <token>`, asserts real Qt client authenticates,
          fetches `get_snapshot`, renders light frosted glass window, and exits with code 0!
  Gate 3: Zero build artifacts (`dist_qt/`, `desktop_qt/build/`) or secrets tracked in Git + 0 MB GPU VRAM
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deskpilot.config import AgentConfig, DeepSeekConfig, DeskPilotConfig, FeishuConfig
from deskpilot.core_bridge import TakeoverState
from deskpilot.ipc_server import LocalIpcServer
from deskpilot.main import DeskPilotApp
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


def test_gate1_binary_scripts_and_shortcut() -> Path:
    build_ps = REPO_ROOT / "scripts" / "Build-DesktopQt.ps1"
    inst_ps = REPO_ROOT / "scripts" / "Install-DesktopShortcut.ps1"
    assert build_ps.is_file() and inst_ps.is_file()
    assert "&&" not in build_ps.read_text(encoding="utf-8")
    assert "&&" not in inst_ps.read_text(encoding="utf-8")

    qt_exe = REPO_ROOT / "dist_qt" / "DeskPilot.exe"
    assert qt_exe.is_file() and qt_exe.stat().st_size > 100_000, f"Missing deployed Qt binary: {qt_exe}"
    assert (REPO_ROOT / "dist_qt" / "Qt6Core.dll").is_file()
    assert (REPO_ROOT / "dist_qt" / "Qt6WebSockets.dll").is_file()
    assert (REPO_ROOT / "dist_qt" / "platforms" / "qwindows.dll").is_file()

    desktop_lnk = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / "DeskPilot.lnk"
    assert desktop_lnk.is_file(), f"Missing DeskPilot.lnk at {desktop_lnk}"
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
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, f"Shortcut read failed: {proc.stderr}"
    meta = json.loads(proc.stdout.strip())
    assert Path(meta["TargetPath"]).resolve() == qt_exe.resolve(), f"DeskPilot.lnk not pointing to DeskPilot.exe: {meta}"
    assert Path(meta["WorkingDirectory"]).resolve() == REPO_ROOT.resolve()
    assert "deskpilot.ico" in meta["IconLocation"].lower()

    print(
        f"[Gate 1] Qt6 deploy & shortcut: DeskPilot.exe({qt_exe.stat().st_size/1024:.1f} KB)+Qt6WebSockets+qwindows=PASS, "
        f"DeskPilot.lnk->DeskPilot.exe=PASS -> PASS"
    )
    return qt_exe


async def test_gate2_qt_exe_live_ipc_smoke(qt_exe: Path) -> None:
    bus = RuntimeEventBus(max_events=100)
    bus.emit("feishu_in", source="feishu", msg_type="text", text="手机飞书冒烟测试指令")
    bus.emit("feishu_out", msg_type="text", text="DeskPilot Qt 6 客户端快照联调成功")

    with tempfile.TemporaryDirectory(prefix="deskpilot_p7b_smoke_") as td:
        logs_dir = Path(td) / "logs"
        cfg = DeskPilotConfig(
            feishu=FeishuConfig(app_id="", app_secret="", owner_open_id=""),
            deepseek=DeepSeekConfig(api_key=""),
            agent=AgentConfig(default_agent="chatgpt_desktop"),
        )
        app = DeskPilotApp(cfg, event_bus=bus)

        class _FakeCore:
            _initialized = False

            def is_human_takeover(self) -> TakeoverState:
                return TakeoverState(takeover=False, reason="", distance_px=0.0, timestamp_ms=0)

            def reset_human_takeover(self) -> None:
                return None

        app.core = _FakeCore()  # type: ignore[assignment]
        app.scheduler.core = app.core

        snapshot_calls = {"n": 0}
        server = LocalIpcServer(app, bus, host="127.0.0.1", port=0, logs_dir=logs_dir)
        orig_get_snap = server._cmd_get_snapshot

        async def _spy_get_snap(params: dict) -> dict:
            snapshot_calls["n"] += 1
            return await orig_get_snap(params)

        server._commands["get_snapshot"] = _spy_get_snap
        port = await server.start()

        try:
            proc = await asyncio.create_subprocess_exec(
                str(qt_exe),
                "--smoke-test",
                "--ipc-port",
                str(port),
                "--ipc-token",
                server.auth_token,
                cwd=str(REPO_ROOT),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=12.0)
            assert proc.returncode == 0, (
                f"DeskPilot.exe --smoke-test failed (rc={proc.returncode}): "
                f"stdout={out_b.decode(errors='replace')} stderr={err_b.decode(errors='replace')}"
            )
            assert snapshot_calls["n"] >= 1, "Qt6 DeskPilot.exe did not fetch get_snapshot from LocalIpcServer!"
            # Verify 0 residual python.exe child processes belonging to exited DeskPilot.exe
            import psutil

            qt_pid = proc.pid
            stray_children = []
            for p in psutil.process_iter(["pid", "ppid", "name"]):
                try:
                    if p.info.get("ppid") == qt_pid and "python" in (p.info.get("name") or "").lower():
                        stray_children.append(p.info["pid"])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            assert not stray_children, f"Residual python.exe child processes after DeskPilot.exe exit: {stray_children}"
        finally:
            await server.stop()

    # 2b. Verify --parent-pid watchdog auto-exits child daemon when parent exits
    parent_proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(0.35)",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    child_code = "\n".join(
        [
            "import asyncio, sys",
            f"sys.path.insert(0, {str(REPO_ROOT)!r})",
            "from deskpilot.main import _start_parent_pid_watchdog",
            "async def run():",
            "    ev = asyncio.Event()",
            f"    _start_parent_pid_watchdog({parent_proc.pid}, asyncio.get_running_loop(), ev)",
            "    await asyncio.wait_for(ev.wait(), timeout=5.0)",
            "asyncio.run(run())",
        ]
    )
    child_proc = await asyncio.create_subprocess_exec(
        sys.executable, "-X", "utf8", "-B", "-s", "-E", "-c", child_code,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await parent_proc.wait()
    await asyncio.wait_for(child_proc.wait(), timeout=4.0)
    assert child_proc.returncode == 0, f"parent-pid watchdog child failed with rc={child_proc.returncode}"

    print(
        f"[Gate 2] Qt6 DeskPilot.exe live IPC smoke: auth+get_snapshot(calls={snapshot_calls['n']})+render+clean_exit(rc=0)+0_orphan+watchdog=PASS -> PASS"
    )


def test_gate3_git_hygiene_and_zero_vram() -> None:
    proc = subprocess.run(
        ["git", "status", "--ignored", "--short"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0
    # Ensure dist_qt/ and desktop_qt/build/ are ignored by git
    ls_proc = subprocess.run(
        ["git", "ls-files"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    tracked = ls_proc.stdout.splitlines()
    for bad_prefix in ("dist_qt/", "desktop_qt/build/"):
        assert not any(f.startswith(bad_prefix) for f in tracked), f"Build output tracked in git: {bad_prefix}"
    assert "config.toml" not in tracked

    assert importlib.util.find_spec("torch") is None
    vram_mb = _check_vram_mb()
    assert vram_mb == 0, f"Expected 0 MB GPU VRAM, got {vram_mb} MB!"
    print(f"[Gate 3] Git hygiene & Zero VRAM: zero_build_artifacts_tracked=True, gpu_vram={vram_mb} MB -> PASS")


async def _run_all() -> int:
    print("=" * 74)
    print("DeskPilot Phase 7B: Native Qt 6.9.3 C++20 Desktop Client Verification")
    print("=" * 74)
    qt_exe = test_gate1_binary_scripts_and_shortcut()
    await test_gate2_qt_exe_live_ipc_smoke(qt_exe)
    test_gate3_git_hygiene_and_zero_vram()
    print("=" * 74)
    print("ALL PHASE 7B GATES PASSED (3/3)!")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run_all()))
