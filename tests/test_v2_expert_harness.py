"""DeskPilot v2.0 Phase 8A Verification Suite: Devices + General Computer-Use Harness + Golden Base.

Automated acceptance gates:
  Gate 1: DeviceDriver 0..1000 coordinate mapping, effect_mad computation, WindowsDesktopDriver 10 atomic tools
  Gate 2: Layer 4 GuardrailMiddleware (0-click HUMAN_HANDOFF_GATE, passwordless allow, RED_LIGHT red-box approval & cancel/supersede)
  Gate 3: ComputerUseAgent native Tool-Calling loop, sliding 2-frame window, stagnant escalation (flash->pro),
          mid-run Live Steering 2.0 pivot, verified deliverable return, and 4D diagnostic trace (`logs/v2_runs/`)
  Gate 4: Consolidated Golden Base protections (AutoStart XML, README 9 tokens, CREATE_NO_WINDOW,
          AgentConfig/update_default_agent, LocalIpcServer auth/redaction, and 0 MB GPU VRAM)
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deskpilot.config import (
    DeepSeekConfig,
    DeskPilotConfig,
    FeishuConfig,
    normalize_agent_name,
    update_default_agent,
)
from deskpilot.core_bridge import CaptureResult, TakeoverState, UIASnapshot, UIElement, WindowEntry
from deskpilot.devices.app_catalog import AppCatalog, AppEntry
from deskpilot.devices.base import ObservationFrame, ToolExecResult, compute_frame_mad, compute_roi_mad, norm_to_pixel
from deskpilot.devices.windows_desktop import (
    DESKCORE_MAGIC_EXTRA_INFO,
    WindowsDesktopDriver,
    release_stuck_modifiers,
    run_powershell_utf8,
)
from deskpilot.gateway_feishu import FeishuGateway
from deskpilot.guardrails import detect_human_handoff_gate
from deskpilot.harness.agent_loop import ComputerUseAgent
from deskpilot.harness.guardrail_middleware import GuardrailMiddleware
from deskpilot.harness.llm_client import HarnessLLMClient
from deskpilot.harness.seat_lock import DesktopSeatScheduler
from deskpilot.ipc_server import LocalIpcServer
from deskpilot.main import DeskPilotApp, _query_process_vram_mb
from deskpilot.telemetry import RuntimeEventBus


def _make_jpeg(color: tuple[int, int, int], size: tuple[int, int] = (320, 200)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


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


class _FakeResp:
    def __init__(self, data: Any = None) -> None:
        self.code = 0
        self.msg = "ok"
        self.data = data

    def success(self) -> bool:
        return True


class _MockFeishuAPI:
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self._seq = 0
        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                image=SimpleNamespace(create=self._create_img),
                file=SimpleNamespace(create=self._create_file),
                message=SimpleNamespace(create=self._create_msg, patch=lambda _r: _FakeResp()),
            )
        )

    def _create_img(self, _req: Any) -> _FakeResp:
        self._seq += 1
        return _FakeResp(data=SimpleNamespace(image_key=f"img_v2_{self._seq}"))

    def _create_file(self, _req: Any) -> _FakeResp:
        self._seq += 1
        return _FakeResp(data=SimpleNamespace(file_key=f"file_v2_{self._seq}"))

    def _create_msg(self, req: Any) -> _FakeResp:
        self._seq += 1
        rec = {
            "message_id": f"om_v2_{self._seq}",
            "msg_type": req.request_body.msg_type,
            "content": json.loads(req.request_body.content),
        }
        self.sent_messages.append(rec)
        return _FakeResp(data=SimpleNamespace(message_id=rec["message_id"]))


# =============================================================================
# Gate 1: DeviceDriver 0..1000 Mapping, effect_mad & 10 Atomic Tools
# =============================================================================

async def test_gate1_device_driver_and_coordinates() -> None:
    jpg_a = _make_jpeg((20, 20, 20))
    jpg_b = _make_jpeg((235, 235, 235))
    assert compute_frame_mad(jpg_a, jpg_a) == 0.0
    assert compute_frame_mad(jpg_a, jpg_b) > 150.0

    # Verify compute_roi_mad detects local 24x24 cursor/edit change even when full-screen MAD < 0.2
    img_base = Image.new("RGB", (1920, 1080), (24, 24, 24))
    img_patch = img_base.copy()
    for yy in range(528, 552):
        for xx in range(948, 972):
            img_patch.putpixel((xx, yy), (250, 250, 250))
    b_buf, p_buf = io.BytesIO(), io.BytesIO()
    img_base.save(b_buf, format="JPEG", quality=90)
    img_patch.save(p_buf, format="JPEG", quality=90)
    full_m = compute_frame_mad(b_buf.getvalue(), p_buf.getvalue())
    f_1080 = ObservationFrame(b_buf.getvalue(), 1920, 1080, 0, 0, "full", 0, "桌面")
    roi_m = compute_roi_mad(b_buf.getvalue(), p_buf.getvalue(), 960, 540, f_1080)
    assert full_m < 0.2 and roi_m > 2.0, f"Expected full_mad<0.2 & roi_mad>2.0, got full={full_m:.3f}, roi={roi_m:.3f}"

    # Fullscreen & offset window 0..1000 -> pixel mapping
    f_full = ObservationFrame(jpg_a, 1920, 1080, 0, 0, "full", 0, "桌面")
    assert norm_to_pixel(0, 0, f_full) == (0, 0)
    assert norm_to_pixel(1000, 1000, f_full) == (1919, 1079)
    assert norm_to_pixel(500, 500, f_full) == (960, 540)

    f_win = ObservationFrame(jpg_a, 800, 600, 100, 200, "window", 77, "Demo")
    assert norm_to_pixel(500, 500, f_win) == (500, 500)

    ops: list[tuple[str, Any]] = []
    state = {"frame": jpg_a}

    class _MockCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def list_windows(self) -> list[WindowEntry]:
            return [WindowEntry(77, "DemoApp", 10, (100, 200, 900, 800), False, True)]

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            ops.append(("focus", hwnd))
            return 0

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            if target_hwnd == 77:
                return CaptureResult(state["frame"], 800, 600, 100, 200, "mock", "jpeg", 0, 1.0)
            return CaptureResult(state["frame"], 1920, 1080, 0, 0, "mock", "jpeg", 0, 1.0)

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot("DemoApp", hwnd, (100, 200, 900, 800), 2.0, [UIElement(1, "Button", "OK", "", (460, 480, 540, 520))])

        def click(self, x: int, y: int, button: str = "left") -> None:
            ops.append(("click", (x, y, button)))
            state["frame"] = jpg_b

        def scroll(self, delta: int, x: int | None = None, y: int | None = None) -> None:
            ops.append(("scroll", (delta, x, y)))

        def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
            ops.append(("hotkey", (keys, allow_esc)))

        def key(self, k: str, allow_esc: bool = False) -> None:
            ops.append(("key", (k, allow_esc)))

        def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
            ops.append(("paste", text))

        def paste_files_atomic(self, paths: list[Path], restore_clipboard: bool = True) -> None:
            ops.append(("paste_files", [p.name for p in paths]))

    core = _MockCore()
    sched = DesktopSeatScheduler(core)  # type: ignore[arg-type]
    driver = WindowsDesktopDriver(core, sched, settle_delay_s=0.0, ps_runner_fn=lambda cmd, t: (0, f"ran:{cmd}", ""))  # type: ignore[arg-type]

    assert len(driver.tool_schemas()) == 13
    obs_res = await driver.execute_tool("observe_screen", {"scope": "window", "target_hint": "DemoApp"})
    assert obs_res.ok and obs_res.observation is not None and obs_res.observation.hwnd == 77
    assert ("focus", 77) in ops

    clk_res = await driver.execute_tool("mouse_click", {"x": 500, "y": 500, "button": "left", "target_desc": "OK"})
    assert clk_res.ok and clk_res.mapped_px == (500, 500) and (clk_res.effect_mad or 0.0) > 150.0

    bad_hk = await driver.execute_tool("keyboard_hotkey", {"keys": ["win", "r"]})
    assert not bad_hk.ok and "禁止" in bad_hk.summary

    # Verify mouse_scroll passes delta=-600, x>0, y>0 in exact keyword order & Escape passes allow_esc=True
    scr_res = await driver.execute_tool("mouse_scroll", {"x": 500, "y": 600, "delta": -600})
    assert scr_res.ok
    scroll_calls = [val for kind, val in ops if kind == "scroll"]
    assert scroll_calls and scroll_calls[-1][0] == -600 and scroll_calls[-1][1] > 0 and scroll_calls[-1][2] > 0, f"scroll args swapped: {scroll_calls}"

    esc_res = await driver.execute_tool("keyboard_hotkey", {"keys": ["escape"]})
    assert esc_res.ok and ("key", ("escape", True)) in ops, f"Escape MUST pass allow_esc=True, ops={ops}"

    inp_res = await driver.execute_tool("keyboard_input", {"text": "你好世界", "clear_first": True})
    assert inp_res.ok and ("paste", "你好世界") in ops

    sh_res = await driver.execute_tool("run_shell", {"command": "Write-Output ok"})
    assert sh_res.ok and "ran:Write-Output ok" in sh_res.summary

    # Verify run_shell >3000 char truncation notice & read_text_file(max_chars=3000) full tail retention
    driver_long = WindowsDesktopDriver(core, sched, settle_delay_s=0.0, ps_runner_fn=lambda cmd, t: (0, "X" * 3600, ""))  # type: ignore[arg-type]
    sh_long = await driver_long.execute_tool("run_shell", {"command": "Get-Content huge.txt"})
    assert sh_long.ok and "[输出已截断：共 3600 字符，仅展示前 3000 字符" in sh_long.summary and "read_text_file" in sh_long.summary

    with tempfile.TemporaryDirectory(prefix="deskpilot_v2_rtf_") as td:
        sample_p = Path(td) / "long_doc.txt"
        body_3000 = ("A" * 2988) + "TAIL_3000_OK"
        sample_p.write_text(body_3000 + "EXTRA_END", encoding="utf-8")
        p1 = await driver.execute_tool("read_text_file", {"path": str(sample_p), "offset": 0, "max_chars": 3000})
        assert p1.ok and p1.data["returned_chars"] == 3000 and p1.data["eof"] is False and p1.summary.endswith("TAIL_3000_OK")
        p2 = await driver.execute_tool("read_text_file", {"path": str(sample_p), "offset": 3000, "max_chars": 3000})
        assert p2.ok and p2.data["returned_chars"] == 9 and p2.data["eof"] is True and "EXTRA_END" in p2.summary

        # Verify MSIX / Store UWP AppCatalog discovery (e.g. Notion -> shell:AppsFolder\...)
        cat = AppCatalog(
            start_apps_fn=lambda: [
                AppEntry(name="Notion", target=r"shell:AppsFolder\NotionLabs.Notion_abc123!App", source="uwp_msix")
            ]
        )
        msix_hit = cat.resolve("Notion")
        assert msix_hit is not None and msix_hit.source == "uwp_msix" and msix_hit.target.startswith("shell:AppsFolder\\")

        # Verify save_screenshot writes real PNG file with full dimensions
        shot_png = Path(td) / "sub" / "full_shot.png"
        ss_res = await driver.execute_tool("save_screenshot", {"path": str(shot_png), "scope": "full"})
        assert ss_res.ok and shot_png.is_file() and shot_png.stat().st_size > 100 and str(shot_png) in ss_res.deliverables

        # Verify crop_zoom produces non-empty cropped JPEG bytes
        cz_res = await driver.execute_tool("crop_zoom", {"x1": 200, "y1": 200, "x2": 600, "y2": 600})
        assert cz_res.ok and isinstance(cz_res.data.get("crop_jpeg_bytes"), bytes) and len(cz_res.data["crop_jpeg_bytes"]) > 100

    # Verify child PowerShell env strips DEEPSEEK_API_KEY / OPENAI_API_KEY
    old_ds = os.environ.get("DEEPSEEK_API_KEY")
    old_oa = os.environ.get("OPENAI_API_KEY")
    os.environ["DEEPSEEK_API_KEY"] = "sk-ds-should-never-leak"
    os.environ["OPENAI_API_KEY"] = "sk-oa-should-never-leak"
    try:
        rc_env, out_env, _ = run_powershell_utf8("Write-Output ($env:DEEPSEEK_API_KEY + '|' + $env:OPENAI_API_KEY)")
        assert rc_env == 0 and out_env.strip() == "|", f"Child PS leaked secrets: {out_env!r}"
    finally:
        if old_ds is None:
            os.environ.pop("DEEPSEEK_API_KEY", None)
        else:
            os.environ["DEEPSEEK_API_KEY"] = old_ds
        if old_oa is None:
            os.environ.pop("OPENAI_API_KEY", None)
        else:
            os.environ["OPENAI_API_KEY"] = old_oa

    # Verify find_window_strict avoids DeskPilot self control center when searching "DeskPilot 阶段总结"
    collision_wins = [
        WindowEntry(1, "DeskPilot 桌面控制中心", 10, (0, 0, 1200, 800), False, False),
        WindowEntry(2, "DeskPilot 阶段总结 - Notion", 20, (0, 0, 1400, 900), False, True),
    ]
    hit_notion = driver.find_window_strict(collision_wins, "DeskPilot 阶段总结")
    assert hit_notion is not None and hit_notion.hwnd == 2, f"Expected Notion hwnd=2, got {hit_notion}"
    hit_self = driver.find_window_strict(collision_wins, "DeskPilot")
    assert hit_self is not None and hit_self.hwnd == 1, f"Explicit 'DeskPilot' should still match hwnd=1, got {hit_self}"

    # Verify release_stuck_modifiers: 0 events when clean; ONLY pressed keys released with DESKCORE_MAGIC_EXTRA_INFO (0x41475901)
    class _MockUser32:
        def __init__(self, pressed: set[int]) -> None:
            self.pressed = pressed
            self.sent_events: list[tuple[int, int, int, int]] = []  # (type, vk_or_0, flags, extra_info)

        def GetAsyncKeyState(self, vk: int) -> int:
            return 0x8000 if vk in self.pressed else 0

        def SendInput(self, count: int, ptr: Any, cb_size: int) -> int:
            arr = ptr._obj
            for i in range(count):
                ev = arr[i]
                if ev.type == 1:
                    self.sent_events.append((1, int(ev.u.ki.wVk), int(ev.u.ki.dwFlags), int(ev.u.ki.dwExtraInfo)))
                else:
                    self.sent_events.append((0, 0, int(ev.u.mi.dwFlags), int(ev.u.mi.dwExtraInfo)))
            return count

    u32_clean = _MockUser32(set())
    assert release_stuck_modifiers(user32=u32_clean) == 0 and u32_clean.sent_events == []

    # Simulate RCtrl (0xA3, extended) + LShift (0xA0) + LButton (0x01) stuck
    u32_stuck = _MockUser32({0xA3, 0xA0, 0x01})
    assert release_stuck_modifiers(user32=u32_stuck) == 3
    assert len(u32_stuck.sent_events) == 3
    assert all(extra == DESKCORE_MAGIC_EXTRA_INFO for _, _, _, extra in u32_stuck.sent_events), f"Missing magic tag: {u32_stuck.sent_events}"
    rctrl_ev = next(e for e in u32_stuck.sent_events if e[0] == 1 and e[1] == 0xA3)
    assert rctrl_ev[2] == 0x0003, f"RCtrl MUST set KEYUP|EXTENDEDKEY (0x0003), got {hex(rctrl_ev[2])}"

    print("[Gate 1] DeviceDriver 0..1000, ROI MAD, crop_zoom, child env, magic-tagged modifier release & 13 tools -> PASS")


# =============================================================================
# Gate 2: Layer 4 GuardrailMiddleware (0-Click Handoff + Red-Light Approval)
# =============================================================================

async def test_gate2_guardrail_middleware() -> None:
    jpg = _make_jpeg((180, 180, 180))
    cfg = DeskPilotConfig(feishu=FeishuConfig(owner_open_id="ou_v2"))
    fake_api = _MockFeishuAPI()
    gw = FeishuGateway(cfg, api_client=fake_api)
    gw.set_main_loop(asyncio.get_running_loop())

    class _GuardCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot("微信", hwnd, (0, 0, 800, 600), 2.0, [UIElement(1, "Button", "发送", "", (700, 520, 780, 560))])

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            return CaptureResult(jpg, 800, 600, 0, 0, "mock", "jpeg", 0, 1.0)

    mw = GuardrailMiddleware(_GuardCore(), gw, approval_timeout_s=5.0)  # type: ignore[arg-type]

    # 2a. Password Edit & "请在手机上确认" -> 0-click HUMAN_HANDOFF_GATE
    obs_pwd = ObservationFrame(jpg, 800, 600, 0, 0, "window", 10, "登录", [UIElement(1, "Edit", "密码", "", (100, 100, 300, 130))])
    v_pwd = await mw.check_before_tool("r1", 1, "mouse_click", {"x": 500, "y": 500}, obs_pwd, owner_id="ou_v2")
    assert not v_pwd.allowed and v_pwd.status == "human_handoff"

    # 2b. Coexisting passwordless "进入微信" + "切换账号" -> GREEN_LIGHT allowed
    obs_pl = ObservationFrame(
        jpg, 800, 600, 0, 0, "window", 11, "微信",
        [UIElement(1, "Button", "进入微信", "", (300, 300, 440, 340)), UIElement(2, "Button", "切换账号", "", (300, 360, 440, 390))],
    )
    assert detect_human_handoff_gate("微信", obs_pl.uia_elements) is None
    v_pl = await mw.check_before_tool("r1", 2, "mouse_click", {"x": 450, "y": 530, "target_desc": "进入微信"}, obs_pl, owner_id="ou_v2")
    assert v_pl.allowed and v_pl.status == "green_light"

    # 2c. RED_LIGHT send button click -> pushes approval card; approve unlocks execution
    obs_send = ObservationFrame(jpg, 800, 600, 0, 0, "window", 12, "微信", [UIElement(1, "Button", "发送", "", (700, 520, 780, 560))])

    async def _approve_soon() -> None:
        for _ in range(50):
            if gw.pending_approval_count > 0:
                gw.resolve_approval_local("v2-r1-s3", "approve")
                return
            await asyncio.sleep(0.02)

    t = asyncio.create_task(_approve_soon())
    v_send = await mw.check_before_tool("r1", 3, "mouse_click", {"x": 920, "y": 900, "target_desc": "发送"}, obs_send, owner_id="ou_v2")
    await t
    assert v_send.allowed and v_send.status == "approved" and len(v_send.red_box_jpeg) > 0

    # 2d. Destructive shell command -> RED_LIGHT cancelled when owner rejects
    async def _reject_soon() -> None:
        for _ in range(50):
            if gw.pending_approval_count > 0:
                gw.resolve_approval_local("v2-r1-s4", "cancel")
                return
            await asyncio.sleep(0.02)

    t2 = asyncio.create_task(_reject_soon())
    v_sh = await mw.check_before_tool("r1", 4, "run_shell", {"command": "rm -rf /tmp/demo"}, obs_send, owner_id="ou_v2")
    await t2
    assert not v_sh.allowed and v_sh.status == "cancelled"

    # 2e. Surface-aware Enter check: Notepad press_enter=True -> GREEN_LIGHT; WeChat press_enter=True -> RED_LIGHT!
    obs_notepad = ObservationFrame(
        jpg, 800, 600, 0, 0, "window", 13, "无标题 - 记事本",
        [UIElement(1, "Edit", "文本编辑器", "", (10, 40, 790, 580))],
    )
    v_np_enter = await mw.check_before_tool(
        "r1", 5, "keyboard_input", {"text": "hello", "press_enter": True}, obs_notepad, owner_id="ou_v2"
    )
    assert v_np_enter.allowed and v_np_enter.status == "green_light", f"Notepad Enter should be green_light, got {v_np_enter}"

    async def _reject_wx_enter() -> None:
        for _ in range(50):
            if gw.pending_approval_count > 0:
                gw.resolve_approval_local("v2-r1-s6", "cancel")
                return
            await asyncio.sleep(0.02)

    t3 = asyncio.create_task(_reject_wx_enter())
    v_wx_enter = await mw.check_before_tool(
        "r1", 6, "keyboard_input", {"text": "hello", "press_enter": True}, obs_send, owner_id="ou_v2"
    )
    await t3
    assert not v_wx_enter.allowed and v_wx_enter.status == "cancelled", f"WeChat Enter MUST require RED_LIGHT approval, got {v_wx_enter}"

    # 2f. Strict mode hotkey fix: Notion window (even with "发布" text in sidebar) Escape / Ctrl+A -> GREEN_LIGHT!
    #     While WeChat Alt+S MUST remain RED_LIGHT!
    obs_notion = ObservationFrame(
        jpg, 1280, 800, 0, 0, "window", 14, "项目笔记 - Notion",
        [UIElement(1, "Text", "发布到网页", "", (1100, 20, 1200, 45))],
    )
    v_esc = await mw.check_before_tool("r1", 7, "keyboard_hotkey", {"keys": ["escape"]}, obs_notion, owner_id="ou_v2")
    assert v_esc.allowed and v_esc.status == "green_light", f"Notion Escape MUST be green_light, got {v_esc}"
    v_ctrla = await mw.check_before_tool("r1", 8, "keyboard_hotkey", {"keys": ["ctrl", "a"]}, obs_notion, owner_id="ou_v2")
    assert v_ctrla.allowed and v_ctrla.status == "green_light", f"Notion Ctrl+A MUST be green_light, got {v_ctrla}"

    async def _reject_wx_alts() -> None:
        for _ in range(50):
            if gw.pending_approval_count > 0:
                gw.resolve_approval_local("v2-r1-s9", "cancel")
                return
            await asyncio.sleep(0.02)

    t4 = asyncio.create_task(_reject_wx_alts())
    v_wx_alts = await mw.check_before_tool("r1", 9, "keyboard_hotkey", {"keys": ["alt", "s"]}, obs_send, owner_id="ou_v2")
    await t4
    assert not v_wx_alts.allowed and v_wx_alts.status == "cancelled", f"WeChat Alt+S MUST remain RED_LIGHT, got {v_wx_alts}"

    # 2g. `full_access` mode bypasses RED_LIGHT & heuristic handoff, BUT physical `is_human_takeover()` STILL halts!
    mw_full = GuardrailMiddleware(_GuardCore(), gw, approval_timeout_s=5.0, permission_mode="full_access")  # type: ignore[arg-type]
    v_full_pwd = await mw_full.check_before_tool("r2", 1, "mouse_click", {"x": 500, "y": 500, "target_desc": "发送"}, obs_pwd, owner_id="ou_v2")
    assert v_full_pwd.allowed and v_full_pwd.status == "full_access_bypass"

    class _TakeoverCore(_GuardCore):
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(True, "mouse_click", 120.0, 1)

    mw_full_tk = GuardrailMiddleware(_TakeoverCore(), None, permission_mode="full_access")  # type: ignore[arg-type]
    v_full_tk = await mw_full_tk.check_before_tool("r2", 2, "mouse_click", {"x": 500, "y": 500}, obs_notion, owner_id="ou_v2")
    assert not v_full_tk.allowed and v_full_tk.status == "takeover_paused", f"Physical takeover MUST still pause in full_access, got {v_full_tk}"

    print("[Gate 2] GuardrailMiddleware: 0_click_handoff+hotkey_fix+3tier_permission(full_access_takeover_lock)=PASS -> PASS")


# =============================================================================
# Gate 3: ComputerUseAgent Loop, Stagnant Escalation, Live Steering & 4D Trace
# =============================================================================

async def test_gate3_agent_loop_escalation_steering_and_trace() -> None:
    jpg_still = _make_jpeg((40, 40, 40))
    jpg_moved = _make_jpeg((220, 220, 220))
    cfg = DeskPilotConfig(feishu=FeishuConfig(owner_open_id="ou_v2"), deepseek=DeepSeekConfig(api_key="sk-test"))
    fake_api = _MockFeishuAPI()
    bus = RuntimeEventBus(max_events=100)
    gw = FeishuGateway(cfg, api_client=fake_api, event_bus=bus)
    gw.set_main_loop(asyncio.get_running_loop())

    with tempfile.TemporaryDirectory(prefix="deskpilot_v2_run_") as td:
        td_path = Path(td)
        deliv_file = td_path / "report_v2.md"

        class _LoopCore:
            def __init__(self) -> None:
                self.cur_jpg = jpg_still
                self.clicks = 0

            def is_human_takeover(self) -> TakeoverState:
                return TakeoverState(False, "", 0.0, 0)

            def list_windows(self) -> list[WindowEntry]:
                return [WindowEntry(99, "陌生软件", 99, (0, 0, 1000, 600), False, True)]

            def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
                return CaptureResult(self.cur_jpg, 1000, 600, 0, 0, "mock", "jpeg", 0, 1.0)

            def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
                return UIASnapshot(
                    "陌生软件",
                    hwnd,
                    (0, 0, 1000, 600),
                    2.0,
                    [UIElement(1, "Button", "导出报告", "", (650, 480, 750, 520))],
                )

            def click(self, x: int, y: int, button: str = "left") -> None:
                self.clicks += 1
                self.cur_jpg = jpg_moved

            def scroll(self, delta: int, x: int | None = None, y: int | None = None) -> None:
                pass

        long_stdout = ("A" * 3200) + "_MARKER_END_3200"
        core = _LoopCore()
        sched = DesktopSeatScheduler(core)  # type: ignore[arg-type]

        def _ps_with_steering(cmd: str, t: float) -> tuple[int, str, str]:
            # Inject Live Steering while tool executes so Step 4's run_shell completes and Step 5 receives it!
            if "Get-ChildItem" in cmd:
                agent.inject_steering("改成输出 Markdown 报告 report_v2.md")
            return (0, long_stdout, "")

        driver = WindowsDesktopDriver(core, sched, settle_delay_s=0.0, ps_runner_fn=_ps_with_steering)  # type: ignore[arg-type]
        mw = GuardrailMiddleware(core, gw)  # type: ignore[arg-type]

        seen_tiers: list[str] = []
        seen_image_counts: list[int] = []
        seen_steering_prompts: list[str] = []
        seen_role_seqs: list[list[str]] = []
        saw_authentic_tool_pair = {"ok": False}

        class _ScriptedOpenAI:
            def __init__(self) -> None:
                self.step = 0
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            async def _create(self, **kwargs: Any) -> Any:
                self.step += 1
                model = kwargs["model"]
                seen_tiers.append("pro" if "pro" in model else "flash")
                msgs_in = kwargs["messages"]
                seen_role_seqs.append([str(m.get("role")) for m in msgs_in])
                for i in range(len(msgs_in) - 1):
                    if msgs_in[i].get("role") == "assistant" and msgs_in[i].get("tool_calls") and msgs_in[i + 1].get("role") == "tool":
                        saw_authentic_tool_pair["ok"] = True
                # Count image_url blocks across all messages (MUST NEVER exceed 2!)
                img_cnt = 0
                full_text = ""
                for m in msgs_in:
                    c = m.get("content")
                    if isinstance(c, str):
                        full_text += c + "\n"
                    elif isinstance(c, list):
                        for part in c:
                            if isinstance(part, dict) and part.get("type") == "image_url":
                                img_cnt += 1
                            elif isinstance(part, dict) and part.get("type") == "text":
                                full_text += str(part.get("text", "")) + "\n"
                seen_image_counts.append(img_cnt)
                seen_steering_prompts.append(full_text)

                if self.step == 1:
                    tc = SimpleNamespace(id="c1", function=SimpleNamespace(name="mouse_scroll", arguments=json.dumps({"x": 400, "y": 400, "delta": -300})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="尝试滚轮A", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20))
                if self.step == 2:
                    tc = SimpleNamespace(id="c2", function=SimpleNamespace(name="mouse_scroll", arguments=json.dumps({"x": 410, "y": 410, "delta": -400})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="再滚一次", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=110, completion_tokens=20))
                if self.step == 3:
                    # Stagnant 2 steps -> MUST be escalated to pro! Break stagnation with click, then run_shell in step 4
                    tc = SimpleNamespace(id="c3", function=SimpleNamespace(name="mouse_click", arguments=json.dumps({"x": 700, "y": 500, "target_desc": "换入口B"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="升级pro换入口B破局", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=130, completion_tokens=30))
                if self.step == 4:
                    # Unstuck -> back to flash; run_shell returns >3000 chars stdout & triggers Live Steering for step 5!
                    tc = SimpleNamespace(id="c4", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "Get-ChildItem", "reason": "检查目录"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="检查目录", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=115, completion_tokens=20))
                # Step 5: received live steering (escalated to pro) + sees full >300-char stdout -> finish!
                deliv_file.write_text("# DeskPilot v2 Report\n已按最新纠偏生成。", encoding="utf-8")
                tc = SimpleNamespace(
                    id="c5",
                    function=SimpleNamespace(
                        name="finish",
                        arguments=json.dumps({"summary": "已按中途修改生成 Markdown 报告", "deliverable_paths": [str(deliv_file)]}),
                    ),
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="完成并回传", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=120, completion_tokens=25))

        llm = HarnessLLMClient(cfg.deepseek, client=_ScriptedOpenAI(), event_bus=bus)
        agent = ComputerUseAgent(
            driver,
            llm,
            mw,
            gateway=gw,
            event_bus=bus,
            deliverables_root=td_path / "deliverables",
            logs_root=td_path / "logs",
            max_steps=8,
        )

        res = await agent.run("用陌生软件导出一个文件", owner_id="ou_v2", default_agent="antigravity")
        assert res.ok and res.status == "finished", f"Expected finished, got {res}"
        assert saw_authentic_tool_pair["ok"], "Messages MUST use authentic assistant(tool_calls) -> tool pairs!"
        assert seen_role_seqs[1] == ["system", "user", "assistant", "tool", "user"], f"Step 2 role sequence violated: {seen_role_seqs[1]}"
        assert seen_tiers == ["flash", "flash", "pro", "flash", "pro"], f"Expected flash,flash,pro,flash,pro, got {seen_tiers}"
        assert max(seen_image_counts) <= 2, f"Sliding 2-frame window violated: {seen_image_counts}"
        assert "@(700,833)" in seen_steering_prompts[0], f"Step 1 prompt MUST include UIA normalized @(nx,ny) coords! got: {seen_steering_prompts[0][:400]}"
        assert "[输出已截断：共 3216 字符，仅展示前 3000 字符" in seen_steering_prompts[4], "run_shell >3000 truncation notice MUST be preserved intact in tool message!"
        assert "改成输出 Markdown 报告 report_v2.md" in seen_steering_prompts[4]
        assert res.deliverables == [deliv_file]
        assert any(m["msg_type"] == "file" for m in fake_api.sent_messages), "Verified deliverable MUST be sent to Feishu!"

        # Verify 4D diagnostic trace files (click happens on step 3 -> step_03_click.jpg)
        assert res.trace_dir is not None
        assert (res.trace_dir / "trace.jsonl").is_file()
        assert (res.trace_dir / "summary.json").is_file()
        assert (res.trace_dir / "step_01.jpg").is_file()
        assert (res.trace_dir / "step_03_click.jpg").is_file()
        summary = json.loads((res.trace_dir / "summary.json").read_text(encoding="utf-8"))
        assert summary["flash_calls"] == 3 and summary["pro_calls"] == 2 and summary["steering_count"] == 1

        # 3f. Precision progress detection: cursor click (full mad=0.02, local_mad=1.8) -> Ctrl+End (mad=0.02)
        #     MUST NOT trigger stagnant; consecutive dead blank clicks (mad=0.01, local_mad=0.01) MUST trigger stagnant!
        from deskpilot.harness.agent_loop import _StepRecord

        r_clk_ok = ToolExecResult(ok=True, summary="click", effect_mad=0.02, local_mad=1.8, mapped_px=(500, 500))
        stag_clk, _ = agent._is_no_progress(
            tool_name="mouse_click", args={"x": 500, "y": 500}, call_sig="mouse_click:1", output_hash="", res=r_clk_ok, prev_record=None
        )
        assert not stag_clk, "Click with local_mad=1.8 MUST NOT be marked stagnant!"
        rec_clk = _StepRecord(1, "id1", "", "mouse_click", {"x": 500, "y": 500}, "", True, 0.02, "click", call_sig="mouse_click:1", mapped_px=(500, 500), local_mad=1.8)

        r_nav = ToolExecResult(ok=True, summary="ctrl+end", effect_mad=0.02)
        stag_nav, _ = agent._is_no_progress(
            tool_name="keyboard_hotkey", args={"keys": ["ctrl", "end"]}, call_sig="keyboard_hotkey:ctrl+end", output_hash="", res=r_nav, prev_record=rec_clk
        )
        assert not stag_nav, "Non-repeated Ctrl+End navigation MUST NOT be marked stagnant!"

        rec_dead1 = _StepRecord(2, "id2", "", "mouse_click", {"x": 200, "y": 200}, "", True, 0.01, "blank", call_sig="mouse_click:blank1", mapped_px=(200, 200), local_mad=0.01)
        r_dead2 = ToolExecResult(ok=True, summary="blank2", effect_mad=0.01, local_mad=0.01, mapped_px=(205, 205))
        stag_dead2, _ = agent._is_no_progress(
            tool_name="mouse_click", args={"x": 205, "y": 205}, call_sig="mouse_click:blank2", output_hash="", res=r_dead2, prev_record=rec_dead1
        )
        assert stag_dead2, "Consecutive dead blank clicks (mad=0.01, local_mad=0.01) MUST be marked stagnant!"

        # 3b. Repeated identical run_shell -> stagnant on 2nd call -> pro escalation -> auto-pause at 4 -> steering resumes!
        rep_tiers: list[str] = []
        rep_tool_warnings: list[str] = []

        class _RepeatShellLLM:
            def __init__(self) -> None:
                self.n = 0
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            async def _create(self, **kwargs: Any) -> Any:
                self.n += 1
                rep_tiers.append("pro" if "pro" in kwargs["model"] else "flash")
                for m in kwargs["messages"]:
                    if m.get("role") == "tool" and "严禁再次重复" in str(m.get("content", "")):
                        rep_tool_warnings.append(str(m["content"]))
                if self.n <= 5:
                    tc = SimpleNamespace(id=f"rep_{self.n}", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "echo same"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="重复命令", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=50, completion_tokens=10))
                tc = SimpleNamespace(id="rep_fin", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "恢复后完成"})))
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="完成", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=50, completion_tokens=10))

        agent_rep = ComputerUseAgent(
            driver,
            HarnessLLMClient(cfg.deepseek, client=_RepeatShellLLM(), event_bus=bus),
            mw,
            gateway=gw,
            event_bus=bus,
            deliverables_root=td_path / "deliverables",
            logs_root=td_path / "logs",
            no_progress_pause_threshold=4,
        )
        run_task = asyncio.create_task(agent_rep.run("测试重复停滞自动暂停", owner_id="ou_v2"))
        paused_seen = False
        for _ in range(100):
            if agent_rep.runtime_state()["state"] == "paused_no_progress":
                paused_seen = True
                agent_rep.inject_steering("不要重复了，直接调用 finish")
                break
            await asyncio.sleep(0.02)
        res_rep = await asyncio.wait_for(run_task, timeout=5.0)
        assert paused_seen, "Agent MUST auto-pause into paused_no_progress after 4 consecutive stagnant steps!"
        assert rep_tool_warnings, "Repeated identical run_shell MUST inject explicit repeat warning into tool output!"
        assert "pro" in rep_tiers, f"Repeated stagnant calls MUST escalate to pro, got {rep_tiers}"
        assert res_rep.ok and res_rep.status == "finished"

        # 3c. Single-step mode (`step_mode="step"`): suspends in `waiting_step` before tool exec until step_once/stop!
        executed_in_step_mode = {"n": 0}
        orig_exec = driver.execute_tool

        async def _spy_exec(tname: str, targs: dict[str, Any]) -> Any:
            if tname == "run_shell":
                executed_in_step_mode["n"] += 1
            return await orig_exec(tname, targs)

        driver.execute_tool = _spy_exec  # type: ignore[method-assign]
        try:
            class _StepLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    tc = SimpleNamespace(id=f"st_{self.n}", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": f"echo step{self.n}"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=f"准备第{self.n}步", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=40, completion_tokens=10))

            agent_step = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_StepLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
                step_mode="step",
            )
            step_task = asyncio.create_task(agent_step.run("单步测试", owner_id="ou_v2"))
            for _ in range(100):
                if agent_step.runtime_state()["state"] == "waiting_step":
                    break
                await asyncio.sleep(0.02)
            assert agent_step.runtime_state()["state"] == "waiting_step"
            assert executed_in_step_mode["n"] == 0, "Tool MUST NOT execute before step_once in step mode!"

            agent_step.request_step_once()
            for _ in range(100):
                if executed_in_step_mode["n"] == 1 and agent_step.runtime_state()["state"] == "waiting_step":
                    break
                await asyncio.sleep(0.02)
            assert executed_in_step_mode["n"] == 1
            agent_step.request_stop()
            res_step = await asyncio.wait_for(step_task, timeout=5.0)
            assert res_step.status == "cancelled"

            # 3d. Immediate stop during LLM call: request_stop() before LLM returns MUST execute 0 tools!
            executed_after_stop = {"n": 0}

            async def _spy_stop_exec(tname: str, targs: dict[str, Any]) -> Any:
                executed_after_stop["n"] += 1
                return await orig_exec(tname, targs)

            driver.execute_tool = _spy_stop_exec  # type: ignore[method-assign]

            class _SlowStopLLM:
                def __init__(self, target_agent: ComputerUseAgent) -> None:
                    self._ag = target_agent
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    await asyncio.sleep(0.05)
                    self._ag.request_stop()
                    tc = SimpleNamespace(id="late_1", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "echo should_not_run"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="late", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5))

            agent_stop = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=SimpleNamespace(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
            )
            agent_stop.llm = HarnessLLMClient(cfg.deepseek, client=_SlowStopLLM(agent_stop), event_bus=bus)
            res_stop = await agent_stop.run("测试即时停止", owner_id="ou_v2")
            assert res_stop.status == "cancelled" and executed_after_stop["n"] == 0, f"MUST execute 0 tools after request_stop(), got {executed_after_stop}"

            # 3e. Mid-LLM Live Steering preemption near no_progress_pause_threshold:
            #     Even at no_progress_streak == threshold - 1, steering injected before LLM returns MUST:
            #     (a) execute stale tool 0 times; (b) NEVER enter paused_no_progress; (c) consume steering next turn!
            stale_execs = {"n": 0}
            saw_paused_event = {"hit": False}
            preempt_prompts: list[str] = []

            def _watch_bus(ev: Any) -> None:
                if ev.kind == "agent_step" and ev.payload.get("state") == "paused_no_progress":
                    saw_paused_event["hit"] = True

            unsub_watch = bus.subscribe(_watch_bus)
            try:
                async def _spy_preempt(tname: str, targs: dict[str, Any]) -> Any:
                    if targs.get("command") == "echo stale_should_not_run":
                        stale_execs["n"] += 1
                    return await orig_exec(tname, targs)

                driver.execute_tool = _spy_preempt  # type: ignore[method-assign]

                class _PreemptSteeringLLM:
                    def __init__(self, target_agent: ComputerUseAgent) -> None:
                        self._ag = target_agent
                        self.n = 0
                        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                    async def _create(self, **kwargs: Any) -> Any:
                        self.n += 1
                        txt_all = json.dumps(kwargs["messages"], ensure_ascii=False)
                        preempt_prompts.append(txt_all)
                        # Steps 1..3 build up no_progress_streak == 2 (threshold=3 -> threshold-1!)
                        if self.n in (1, 2):
                            tc = SimpleNamespace(id=f"p_{self.n}", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "echo dup"})))
                            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="dup", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5))
                        if self.n == 3:
                            # Inject steering while LLM is thinking on step 3!
                            self._ag.inject_steering("改加一条总结")
                            tc = SimpleNamespace(id="p_stale", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "echo stale_should_not_run"})))
                            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="stale", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5))
                        tc = SimpleNamespace(id="p_fin", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "已按改加一条总结完成"})))
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5))

                agent_pre = ComputerUseAgent(
                    driver,
                    HarnessLLMClient(cfg.deepseek, client=SimpleNamespace(), event_bus=bus),
                    mw,
                    gateway=gw,
                    event_bus=bus,
                    deliverables_root=td_path / "deliverables",
                    logs_root=td_path / "logs",
                    no_progress_pause_threshold=3,
                )
                agent_pre.llm = HarnessLLMClient(cfg.deepseek, client=_PreemptSteeringLLM(agent_pre), event_bus=bus)
                res_pre = await asyncio.wait_for(agent_pre.run("测试思考期插话抢占", owner_id="ou_v2"), timeout=5.0)
                assert res_pre.ok and res_pre.status == "finished"
                assert stale_execs["n"] == 0, f"Stale LLM tool MUST execute 0 times after mid-LLM steering, got {stale_execs}"
                assert not saw_paused_event["hit"], "Agent MUST NOT enter paused_no_progress when steering is queued!"
                assert res_pre.steering_count == 1 and "改加一条总结" in preempt_prompts[-1]
            finally:
                unsub_watch()

            # 3g. In-flight 0.05s LLM cancellation (`await_active`): 5s blocked LLM interrupted in < 0.5s!
            import time as _time

            class _Blocking5sLLM:
                def __init__(self) -> None:
                    self.calls = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.calls += 1
                    if self.calls == 1:
                        await asyncio.sleep(5.0)
                    tc = SimpleNamespace(id="fin_fast", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "瞬时转向完成"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))

            # 3g-1: request_stop() interrupts 5s LLM in < 0.5s
            agent_fast_stop = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_Blocking5sLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
            )
            t0_stop = _time.perf_counter()
            tk_stop = asyncio.create_task(agent_fast_stop.run("5秒阻塞测试-停止", owner_id="ou_v2"))
            await asyncio.sleep(0.08)
            agent_fast_stop.request_stop()
            res_fast_stop = await asyncio.wait_for(tk_stop, timeout=1.5)
            dt_stop = _time.perf_counter() - t0_stop
            assert res_fast_stop.status == "cancelled" and dt_stop < 0.5, f"Expected <0.5s stop interrupt, got {dt_stop:.3f}s"

            # 3g-2: inject_steering() interrupts 5s LLM in < 0.5s and pivots immediately
            agent_fast_steer = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_Blocking5sLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
            )
            t0_steer = _time.perf_counter()
            tk_steer = asyncio.create_task(agent_fast_steer.run("5秒阻塞测试-纠偏", owner_id="ou_v2"))
            await asyncio.sleep(0.08)
            agent_fast_steer.inject_steering("立刻转向直接完成")
            res_fast_steer = await asyncio.wait_for(tk_steer, timeout=1.5)
            dt_steer = _time.perf_counter() - t0_steer
            assert res_fast_steer.ok and res_fast_steer.steering_count == 1 and dt_steer < 0.5, f"Expected <0.5s steering interrupt, got {dt_steer:.3f}s"

            # 3h. Single-turn multi-tool batch (2 calls: run_shell + crop_zoom) -> exact 1:1 tool_call_id pairing + crop image fed next turn!
            batch_next_msgs: list[list[dict[str, Any]]] = []

            class _BatchCropLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    batch_next_msgs.append(kwargs["messages"])
                    if self.n == 1:
                        tc1 = SimpleNamespace(id="batch_1", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "echo stepA"})))
                        tc2 = SimpleNamespace(id="batch_2", function=SimpleNamespace(name="crop_zoom", arguments=json.dumps({"x1": 200, "y1": 200, "x2": 600, "y2": 600})))
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="同回合连发两步", tool_calls=[tc1, tc2]))], usage=SimpleNamespace(prompt_tokens=30, completion_tokens=15))
                    tc_fin = SimpleNamespace(id="batch_fin", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "批处理与放大镜验证完成"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=[tc_fin]))], usage=SimpleNamespace(prompt_tokens=30, completion_tokens=10))

            agent_batch = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_BatchCropLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
            )
            res_batch = await agent_batch.run("测试单回合批处理与crop_zoom", owner_id="ou_v2")
            assert res_batch.ok and len(batch_next_msgs) == 2
            m2 = batch_next_msgs[1]
            asst_msg = next(m for m in m2 if m.get("role") == "assistant")
            tool_msgs = [m for m in m2 if m.get("role") == "tool"]
            assert [tc["id"] for tc in asst_msg["tool_calls"]] == ["batch_1", "batch_2"]
            assert [tm["tool_call_id"] for tm in tool_msgs] == ["batch_1", "batch_2"]
            last_user_txt = json.dumps(m2[-1]["content"], ensure_ascii=False)
            assert "crop_zoom" in last_user_txt and last_user_txt.count("image_url") >= 3

            # 3i. Missing deliverable path in `finish`: MUST NOT finish immediately; MUST feed "文件不存在" back to model!
            missing_path = td_path / "does_not_exist.md"
            real_path = td_path / "fixed_report.md"
            miss_seen_msgs: list[list[dict[str, Any]]] = []

            class _MissingDeliverableLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    miss_seen_msgs.append(kwargs["messages"])
                    if self.n == 1:
                        tc = SimpleNamespace(
                            id="fin_missing_1",
                            function=SimpleNamespace(
                                name="finish",
                                arguments=json.dumps({"summary": "已导出报告", "deliverable_paths": [str(missing_path)]}),
                            ),
                        )
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="直接交差", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    # Turn 2: after receiving "文件不存在" feedback, create the real file and finish!
                    real_path.write_text("# Real Report\n", encoding="utf-8")
                    tc2 = SimpleNamespace(
                        id="fin_real_2",
                        function=SimpleNamespace(
                            name="finish",
                            arguments=json.dumps({"summary": "已补写并导出报告", "deliverable_paths": [str(real_path)]}),
                        ),
                    )
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="补写后完成", tool_calls=[tc2]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))

            agent_miss = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_MissingDeliverableLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
                max_steps=4,
            )
            res_miss = await agent_miss.run("导出报告文件", owner_id="ou_v2")
            assert res_miss.steps_taken == 2, (
                f"finish with nonexistent file MUST NOT finish on step 1! "
                f"got status={res_miss.status}, steps={res_miss.steps_taken}, deliverables={res_miss.deliverables}"
            )
            assert res_miss.ok and res_miss.status == "finished" and res_miss.deliverables == [real_path]
            tool_feedback = next(m["content"] for m in miss_seen_msgs[1] if m.get("role") == "tool")
            assert "文件不存在" in tool_feedback and "does_not_exist.md" in tool_feedback, f"Expected missing-file feedback, got: {tool_feedback}"

            # 3j. No-file task (`deliverable_paths=[]`) MUST remain unaffected and finish in 1 step
            class _NoFileLLM:
                def __init__(self) -> None:
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    tc = SimpleNamespace(
                        id="fin_nofile_1",
                        function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "已完成无文件任务", "deliverable_paths": []})),
                    )
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=15, completion_tokens=8))

            agent_nofile = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_NoFileLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
            )
            res_nofile = await agent_nofile.run("查一下当前时间", owner_id="ou_v2")
            assert res_nofile.ok and res_nofile.status == "finished" and res_nofile.steps_taken == 1 and res_nofile.deliverables == []

            # 3k. Deliverable contract: goal requires file -> finish([]) MUST be rejected; read-only & steering-cancel -> 1 step OK
            report_3k = td_path / "summary_3k.md"
            k_seen_msgs: list[list[dict[str, Any]]] = []

            class _RequireDelivLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    k_seen_msgs.append(kwargs["messages"])
                    if self.n == 1:
                        tc = SimpleNamespace(
                            id="k_empty_1",
                            function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "已总结完毕", "deliverable_paths": []})),
                        )
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="直接汇报", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    report_3k.write_text("# 3k 总结报告\n一切正常\n", encoding="utf-8")
                    tc2 = SimpleNamespace(
                        id="k_real_2",
                        function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "已保存并发送总结报告", "deliverable_paths": [str(report_3k)]})),
                    )
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="补写完成", tool_calls=[tc2]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))

            agent_3k = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_RequireDelivLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
                max_steps=4,
            )
            res_3k = await agent_3k.run("保存一份总结报告 md 文件发我", owner_id="ou_v2")
            assert res_3k.steps_taken == 2 and res_3k.ok and res_3k.deliverables == [report_3k], (
                f"3k expected reject on empty deliverable_paths then finish on step 2, got: {res_3k}"
            )
            k_tool_fb = next(m["content"] for m in k_seen_msgs[1] if m.get("role") == "tool")
            assert "deliverable_paths" in k_tool_fb or "产出目录为空" in k_tool_fb, f"3k feedback unexpected: {k_tool_fb}"

            # 3k-readonly: "只读 README.md 查版本号" MUST allow deliverable_paths=[] in 1 step
            res_3k_ro = await agent_nofile.run("只读 README.md 查版本号", owner_id="ou_v2")
            assert res_3k_ro.ok and res_3k_ro.steps_taken == 1 and res_3k_ro.deliverables == []

            # 3k-steering-cancel: mid-run steering "不用保存文件了" cancels deliverable requirement
            class _SteerCancelDelivLLM:
                def __init__(self, agent_ref: list[ComputerUseAgent]) -> None:
                    self.n = 0
                    self.agent_ref = agent_ref
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    if self.n == 1:
                        tc = SimpleNamespace(
                            id="k_steer_1",
                            function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "echo check"})),
                        )
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="先查信息", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    tc2 = SimpleNamespace(
                        id="k_steer_fin",
                        function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "已口头汇报结论", "deliverable_paths": []})),
                    )
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="按新要求不保存文件", tool_calls=[tc2]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))

            steer_agent_holder: list[ComputerUseAgent] = []
            agent_3k_steer = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_SteerCancelDelivLLM(steer_agent_holder), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
                max_steps=4,
            )
            steer_agent_holder.append(agent_3k_steer)
            orig_fake_exec = driver.execute_tool

            async def _exec_inject_cancel_deliv(tool_name: str, args: dict[str, Any]) -> ToolExecResult:
                r = await orig_fake_exec(tool_name, args)
                if tool_name == "run_shell" and args.get("command") == "echo check":
                    agent_3k_steer.inject_steering("不用保存文件了，直接告诉我结论")
                return r

            driver.execute_tool = _exec_inject_cancel_deliv  # type: ignore[method-assign]
            try:
                res_3k_steer = await agent_3k_steer.run("保存一份总结报告 md 文件发我", owner_id="ou_v2")
                assert res_3k_steer.ok and res_3k_steer.steps_taken == 2 and res_3k_steer.deliverables == [], (
                    f"3k steering cancel expected 2-step finish with empty deliverables, got: {res_3k_steer}"
                )
            finally:
                driver.execute_tool = orig_fake_exec  # type: ignore[method-assign]

            # 3l. 0-byte empty file AND string deliverable_paths=".../missing.md" MUST both be rejected
            empty_file_3l = td_path / "empty_3l.md"
            empty_file_3l.write_bytes(b"")
            missing_str_3l = td_path / "missing_str_3l.md"
            real_3l = td_path / "valid_3l.md"
            l_seen_msgs: list[list[dict[str, Any]]] = []

            class _EmptyAndStrPathLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    l_seen_msgs.append(kwargs["messages"])
                    if self.n == 1:
                        tc = SimpleNamespace(
                            id="l_empty_1",
                            function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "空文件", "deliverable_paths": [str(empty_file_3l)]})),
                        )
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="交空文件", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    if self.n == 2:
                        tc = SimpleNamespace(
                            id="l_str_2",
                            function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "字符串路径", "deliverable_paths": str(missing_str_3l)})),
                        )
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="传字符串路径", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    real_3l.write_text("# Valid 3l\n", encoding="utf-8")
                    tc3 = SimpleNamespace(
                        id="l_ok_3",
                        function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "有效非空文件", "deliverable_paths": [str(real_3l)]})),
                    )
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="交真文件", tool_calls=[tc3]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))

            agent_3l = ComputerUseAgent(
                driver,
                HarnessLLMClient(cfg.deepseek, client=_EmptyAndStrPathLLM(), event_bus=bus),
                mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
                max_steps=5,
            )
            res_3l = await agent_3l.run("导出报告", owner_id="ou_v2")
            assert res_3l.steps_taken == 3 and res_3l.ok and res_3l.deliverables == [real_3l], (
                f"3l expected 3 steps (reject 0-byte, reject string missing path, then accept valid), got: {res_3l}"
            )
            l_fb1 = [m["content"] for m in l_seen_msgs[1] if m.get("role") == "tool"][-1]
            l_fb2 = [m["content"] for m in l_seen_msgs[2] if m.get("role") == "tool"][-1]
            assert "空文件" in l_fb1 or "0 字节" in l_fb1, f"3l turn 1 should reject 0-byte file, got: {l_fb1}"
            assert "文件不存在" in l_fb2 and "missing_str_3l.md" in l_fb2, f"3l turn 2 should reject string missing path, got: {l_fb2}"

            # 3m. Corrupted JSON arguments in finish / keyboard_input MUST NOT execute and must feed error back
            m_seen_msgs: list[list[dict[str, Any]]] = []
            m_executed_tools: list[str] = []

            class _BrokenJsonLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    m_seen_msgs.append(kwargs["messages"])
                    if self.n == 1:
                        tc = SimpleNamespace(id="m_bad_fin", function=SimpleNamespace(name="finish", arguments="{broken_json"))
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="坏JSON完结", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    if self.n == 2:
                        tc = SimpleNamespace(id="m_bad_kbd", function=SimpleNamespace(name="keyboard_input", arguments='["not_a_dict"]'))
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="非dict参数", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    tc3 = SimpleNamespace(id="m_good_fin", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "参数修复后完成"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="正常完成", tool_calls=[tc3]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))

            orig_fake_exec_m = driver.execute_tool

            async def _exec_track_m(tool_name: str, args: dict[str, Any]) -> ToolExecResult:
                m_executed_tools.append(tool_name)
                return await orig_fake_exec_m(tool_name, args)

            driver.execute_tool = _exec_track_m  # type: ignore[method-assign]
            try:
                agent_3m = ComputerUseAgent(
                    driver,
                    HarnessLLMClient(cfg.deepseek, client=_BrokenJsonLLM(), event_bus=bus),
                    mw,
                    gateway=gw,
                    event_bus=bus,
                    deliverables_root=td_path / "deliverables",
                    logs_root=td_path / "logs",
                    max_steps=5,
                )
                res_3m = await agent_3m.run("查一下当前时间", owner_id="ou_v2")
                assert res_3m.steps_taken == 3 and res_3m.ok, f"3m expected 3 steps, got: {res_3m}"
                assert "keyboard_input" not in m_executed_tools, f"3m keyboard_input with invalid JSON MUST NOT execute: {m_executed_tools}"
                m_fb1 = [m["content"] for m in m_seen_msgs[1] if m.get("role") == "tool"][-1]
                m_fb2 = [m["content"] for m in m_seen_msgs[2] if m.get("role") == "tool"][-1]
                assert "JSON" in m_fb1 or "参数" in m_fb1, f"3m fb1 unexpected: {m_fb1}"
                assert "JSON" in m_fb2 or "参数" in m_fb2, f"3m fb2 unexpected: {m_fb2}"
            finally:
                driver.execute_tool = orig_fake_exec_m  # type: ignore[method-assign]

            # 3n. Single-turn batch circuit-breaker: [run_shell(fail), finish()] MUST abort before finish & pair 1:1
            n_seen_msgs: list[list[dict[str, Any]]] = []

            class _BatchFailLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    n_seen_msgs.append(kwargs["messages"])
                    if self.n == 1:
                        tc1 = SimpleNamespace(id="n_shell_fail", function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "FORCE_FAIL"})))
                        tc2 = SimpleNamespace(id="n_fin_should_skip", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "不该直接完结"})))
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="同批连发", tool_calls=[tc1, tc2]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))
                    tc3 = SimpleNamespace(id="n_fin_ok", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "熔断重审后完结"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="恢复完成", tool_calls=[tc3]))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))

            orig_fake_exec_n = driver.execute_tool

            async def _exec_force_fail(tool_name: str, args: dict[str, Any]) -> ToolExecResult:
                if tool_name == "run_shell" and args.get("command") == "FORCE_FAIL":
                    return ToolExecResult(ok=False, summary="命令执行失败：exit_code=1", effect_mad=0.0)
                return await orig_fake_exec_n(tool_name, args)

            driver.execute_tool = _exec_force_fail  # type: ignore[method-assign]
            try:
                agent_3n = ComputerUseAgent(
                    driver,
                    HarnessLLMClient(cfg.deepseek, client=_BatchFailLLM(), event_bus=bus),
                    mw,
                    gateway=gw,
                    event_bus=bus,
                    deliverables_root=td_path / "deliverables",
                    logs_root=td_path / "logs",
                    max_steps=4,
                )
                res_3n = await agent_3n.run("查一下当前时间", owner_id="ou_v2")
                assert res_3n.steps_taken == 2 and res_3n.ok, (
                    f"3n batch MUST circuit-break on run_shell failure and NOT run finish in step 1, got: {res_3n}"
                )
                n_asst = next(m for m in n_seen_msgs[1] if m.get("role") == "assistant")
                n_tools = [m for m in n_seen_msgs[1] if m.get("role") == "tool"]
                assert [tc["id"] for tc in n_asst["tool_calls"]] == ["n_shell_fail", "n_fin_should_skip"]
                assert [tm["tool_call_id"] for tm in n_tools] == ["n_shell_fail", "n_fin_should_skip"]
                assert "未执行" in n_tools[1]["content"] or "熔断" in n_tools[1]["content"], f"3n padded msg unexpected: {n_tools[1]['content']}"
            finally:
                driver.execute_tool = orig_fake_exec_n  # type: ignore[method-assign]

            # 3o. LLM transient TimeoutError bounded retry (succeeds on 2nd attempt) + non-retryable 401 fast fail
            class _FlakyTimeoutClient:
                def __init__(self) -> None:
                    self.calls = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.calls += 1
                    if self.calls == 1:
                        raise TimeoutError("transient upstream timeout")
                    tc = SimpleNamespace(id="o_ok", function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "重试成功"})))
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=[tc]))], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))

            flaky_raw = _FlakyTimeoutClient()
            flaky_llm = HarnessLLMClient(cfg.deepseek, client=flaky_raw, event_bus=bus, max_retries=2, retry_base_delay=0.01)
            resp_o = await flaky_llm.complete_with_tools([{"role": "user", "content": "ping"}], [], tier="flash")
            assert flaky_raw.calls == 2 and len(resp_o.tool_calls) == 1 and resp_o.tool_calls[0].name == "finish"

            class _Auth401Error(Exception):
                status_code = 401

            class _Auth401Client:
                def __init__(self) -> None:
                    self.calls = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.calls += 1
                    raise _Auth401Error("Invalid API key 401")

            auth_raw = _Auth401Client()
            auth_llm = HarnessLLMClient(cfg.deepseek, client=auth_raw, event_bus=bus, max_retries=2, retry_base_delay=0.01)
            got_401 = False
            try:
                await auth_llm.complete_with_tools([{"role": "user", "content": "ping"}], [], tier="flash")
            except _Auth401Error:
                got_401 = True
            assert got_401 and auth_raw.calls == 1, f"401 MUST NOT retry, calls={auth_raw.calls}"
        finally:
            driver.execute_tool = orig_exec  # type: ignore[method-assign]

        # 3p. Window drift guard (offline _DriftMockCore, 0 real clicks / 0 real API calls)
        class _DriftMockCore:
            def __init__(self, initial_windows: list[WindowEntry]) -> None:
                self._windows: list[WindowEntry] = list(initial_windows)
                self.clicks: list[tuple[Any, ...]] = []
                self._jpeg_a = _make_jpeg((240, 240, 240))
                self._jpeg_b = _make_jpeg((60, 120, 200))

            def set_windows(self, windows: list[WindowEntry]) -> None:
                self._windows = list(windows)

            def is_human_takeover(self) -> TakeoverState:
                return TakeoverState(takeover=False, idle_ms=0, last_reason="none")

            def list_windows(self) -> list[WindowEntry]:
                return list(self._windows)

            def focus_window(self, hwnd: int) -> bool:
                return True

            def capture_screen(self, hwnd: int = 0, rect: Any = None, fmt: str = "jpeg", quality: int = 82) -> Any:
                fg = next((w for w in self._windows if w.foreground), None)
                jpg = self._jpeg_a if (fg is None or fg.hwnd == 101) else self._jpeg_b
                return SimpleNamespace(data=jpg, width=1000, height=1000, origin_x=0, origin_y=0)

            def uia_snapshot(self, hwnd: int = 0, max_nodes: int = 120) -> Any:
                fg = next((w for w in self._windows if w.foreground), None)
                return SimpleNamespace(window_title=(fg.title if fg else "桌面全屏"), elements=[])

            def click(self, px: int, py: int, button: str = "left") -> None:
                self.clicks.append((px, py, button))

            def double_click(self, px: int, py: int) -> None:
                self.clicks.append((px, py, "double"))

            def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
                self.clicks.append(("drag", x1, y1, x2, y2))

        win_a = WindowEntry(hwnd=101, pid=1001, title="窗口A - 笔记", rect=(0, 0, 1000, 1000), minimized=False, foreground=True)
        win_a_bg = WindowEntry(hwnd=101, pid=1001, title="窗口A - 笔记", rect=(0, 0, 1000, 1000), minimized=False, foreground=False)
        win_b = WindowEntry(hwnd=202, pid=2002, title="窗口B - 微信", rect=(0, 0, 1000, 1000), minimized=False, foreground=True)
        win_modal = WindowEntry(hwnd=303, pid=1001, title="覆盖确认对话框", rect=(200, 200, 800, 600), minimized=False, foreground=True)

        async def _run_drift_case(new_windows_before_click: list[WindowEntry] | None) -> tuple[_DriftMockCore, Any, list[list[dict[str, Any]]]]:
            dcore = _DriftMockCore([win_a])
            d_driver = WindowsDesktopDriver(dcore, DesktopSeatScheduler(dcore), settle_delay_s=0.0)
            d_mw = GuardrailMiddleware(dcore, gateway=gw, permission_mode="strict")
            seen_msgs: list[list[dict[str, Any]]] = []

            class _DriftLLM:
                def __init__(self) -> None:
                    self.n = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs: Any) -> Any:
                    self.n += 1
                    seen_msgs.append(kwargs["messages"])
                    if self.n == 1:
                        if new_windows_before_click is not None:
                            dcore.set_windows(new_windows_before_click)
                        tc = SimpleNamespace(
                            id="drift_click_1",
                            function=SimpleNamespace(
                                name="mouse_click",
                                arguments=json.dumps({"x": 500, "y": 500, "button": "left", "target_desc": "点击笔记正文"}),
                            ),
                        )
                        return SimpleNamespace(
                            choices=[SimpleNamespace(message=SimpleNamespace(content="点击窗口A正文", tool_calls=[tc]))],
                            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10),
                        )
                    tc2 = SimpleNamespace(
                        id="drift_fin_2",
                        function=SimpleNamespace(name="finish", arguments=json.dumps({"summary": "已按最新画面重新决策完结"})),
                    )
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="完结", tool_calls=[tc2]))],
                        usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10),
                    )

            d_agent = ComputerUseAgent(
                d_driver,
                HarnessLLMClient(cfg.deepseek, client=_DriftLLM(), event_bus=bus),
                d_mw,
                gateway=gw,
                event_bus=bus,
                deliverables_root=td_path / "deliverables",
                logs_root=td_path / "logs",
                max_steps=4,
            )
            res = await d_agent.run("检查窗口状态", owner_id="ou_v2")
            return dcore, res, seen_msgs

        # Scenario A: foreground switches from A (101) to B (202) before click
        core_a, res_a, msgs_a = await _run_drift_case([win_a_bg, win_b])
        assert len(core_a.clicks) == 0, (
            f"Scenario A (A->B drift) MUST NOT fire stale click! got core.clicks={core_a.clicks}"
        )
        assert res_a.ok and res_a.steps_taken == 2, f"Scenario A expected 2-step recovery, got: {res_a}"
        fb_a = next(m["content"] for m in msgs_a[1] if m.get("role") == "tool")
        assert "窗口漂移拦截" in fb_a and "窗口B - 微信" in fb_a, f"Scenario A feedback unexpected: {fb_a}"
        last_user_a = json.dumps(msgs_a[1][-1]["content"], ensure_ascii=False)
        assert "窗口B - 微信" in last_user_a, f"Scenario A next turn should receive refreshed Window B frame: {last_user_a[:300]}"

        # Scenario B: modal dialog (303) pops up over A (101) before click
        core_b, res_b, msgs_b = await _run_drift_case([win_a_bg, win_modal])
        assert len(core_b.clicks) == 0, (
            f"Scenario B (A->modal drift) MUST NOT fire stale click! got core.clicks={core_b.clicks}"
        )
        assert res_b.ok and res_b.steps_taken == 2, f"Scenario B expected 2-step recovery, got: {res_b}"
        fb_b = next(m["content"] for m in msgs_b[1] if m.get("role") == "tool")
        assert "窗口漂移拦截" in fb_b and "覆盖确认对话框" in fb_b, f"Scenario B feedback unexpected: {fb_b}"

        # Positive case: foreground stays A (101) -> click MUST execute normally
        core_ok, res_ok, _ = await _run_drift_case(None)
        assert len(core_ok.clicks) == 1, f"Positive case (no drift) MUST execute click once, got: {core_ok.clicks}"
        assert res_ok.ok and res_ok.steps_taken == 2

    print("[Gate 3] ComputerUseAgent: true_multi_turn+2frame+auto_pause_no_progress+step_gate+4D_trace -> PASS")


# =============================================================================
# Gate 4: Consolidated Golden Base Protections & 0 MB GPU VRAM
# =============================================================================

async def test_gate4_golden_base_protections() -> None:
    # 4a. AutoStart XML & PS5.1 hygiene
    ps_script = REPO_ROOT / "scripts" / "Register-AutoStart.ps1"
    assert ps_script.is_file() and "&&" not in ps_script.read_text(encoding="utf-8")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_script), "-Action", "DryRun"],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    root = ET.fromstring(proc.stdout.strip())
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.findtext("t:Principals/t:Principal/t:LogonType", default="", namespaces=ns) == "InteractiveToken"
    assert root.findtext("t:Principals/t:Principal/t:RunLevel", default="", namespaces=ns) == "HighestAvailable"
    assert root.findtext("t:Settings/t:ExecutionTimeLimit", default="", namespaces=ns) == "PT0S"
    assert root.findtext("t:Settings/t:DisallowStartIfOnBatteries", default="", namespaces=ns) == "false"
    assert root.findtext("t:Settings/t:RestartOnFailure/t:Count", default="", namespaces=ns) == "3"
    assert root.findtext("t:Actions/t:Exec/t:Command", default="", namespaces=ns).lower().endswith("deskpilot.exe")
    assert "--start-minimized" in root.findtext("t:Actions/t:Exec/t:Arguments", default="", namespaces=ns)

    # 4b. README.md 9 required tokens
    rd = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for tok in (
        "im:message.p2p_msg:readonly", "im.message.receive_v1", "card.action.trigger",
        "Start-DeskPilot.cmd", "Run-Host-Check.cmd", "Register-AutoStart.ps1",
        "owner_open_id", "从不", "0 MB",
    ):
        assert tok in rd, f"README.md missing token: {tok}"

    # 4c. CREATE_NO_WINDOW in _query_process_vram_mb + AgentConfig surgical write
    assert "CREATE_NO_WINDOW" in inspect.getsource(_query_process_vram_mb)
    assert normalize_agent_name("agy") == "antigravity"
    assert normalize_agent_name("gpt") == "chatgpt_desktop"
    with tempfile.TemporaryDirectory(prefix="deskpilot_v2_base_") as td:
        cfg_file = Path(td) / "config.toml"
        cfg_file.write_text(
            '[feishu]\napp_id = "cli_keep"\napp_secret = "sec_keep"\n\n[deepseek]\napi_key = "sk-keep-999"\n',
            encoding="utf-8",
        )
        update_default_agent(cfg_file, "chatgpt")
        parsed = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        assert parsed["agent"]["default_agent"] == "chatgpt_desktop"
        assert parsed["deepseek"]["api_key"] == "sk-keep-999"

        # 4d. LocalIpcServer auth 4001 + snapshot + redaction
        bus = RuntimeEventBus(max_events=50)
        cfg = DeskPilotConfig(feishu=FeishuConfig(app_id="", app_secret="", owner_open_id=""), deepseek=DeepSeekConfig(api_key="sk-secret-abc"))
        app = DeskPilotApp(cfg, event_bus=bus)
        logs_dir = Path(td) / "logs"
        ipc = LocalIpcServer(app, bus, host="127.0.0.1", port=0, config_path=cfg_file, logs_dir=logs_dir)
        port = await ipc.start()
        try:
            rejected = False
            try:
                async with ws_connect(f"ws://127.0.0.1:{port}/?token=wrong") as ws:
                    await ws.recv()
            except ConnectionClosed as exc:
                rejected = exc.code == 4001
            assert rejected, "Wrong IPC token MUST be rejected with 4001!"

            async def _recv_resp(ws: Any, req_id: str) -> tuple[str, dict[str, Any]]:
                for _ in range(10):
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=3.0)
                    obj = json.loads(raw_msg)
                    if obj.get("type") == "resp" and obj.get("id") == req_id:
                        return raw_msg, obj
                raise AssertionError(f"Did not receive resp id={req_id}")

            async with ws_connect(f"ws://127.0.0.1:{port}/?token={ipc.auth_token}") as ws:
                await ws.send(json.dumps({"type": "cmd", "id": "1", "method": "set_step_mode", "params": {"step_mode": "step"}}))
                _, r_mode = await _recv_resp(ws, "1")
                assert r_mode["ok"] and r_mode["data"]["step_mode"] == "step"

                await ws.send(json.dumps({"type": "cmd", "id": "2", "method": "agent_control", "params": {"action": "pause"}}))
                _, r_ctrl = await _recv_resp(ws, "2")
                assert r_ctrl["ok"] and "state" in r_ctrl["data"]

                await ws.send(json.dumps({"type": "cmd", "id": "2b", "method": "set_permission_mode", "params": {"permission_mode": "full_access"}}))
                _, r_perm = await _recv_resp(ws, "2b")
                assert r_perm["ok"] and r_perm["data"]["permission_mode"] == "full_access"
                assert tomllib.loads(cfg_file.read_text(encoding="utf-8"))["agent"]["permission_mode"] == "full_access"

                await ws.send(json.dumps({"type": "cmd", "id": "3", "method": "get_snapshot", "params": {}}))
                raw, resp = await _recv_resp(ws, "3")
                assert resp["ok"] and "sk-secret-abc" not in raw
                assert resp["data"]["agent_runtime"]["step_mode"] == "step"
                assert resp["data"]["agent_runtime"]["permission_mode"] == "full_access"
            snap_disk = (logs_dir / "ui_state_snapshot.json").read_text(encoding="utf-8")
            assert "sk-secret-abc" not in snap_disk and '"agent_runtime"' in snap_disk

            # Verify 0-token Chinese shortcut switches permission_mode cleanly
            app._config_path = cfg_file
            res_sc = await app.submit_local_command("严格护栏", mirror_to_feishu=False)
            assert res_sc == ["permission_strict"] and app.middleware.permission_mode == "strict"
        finally:
            await ipc.stop()

    assert importlib.util.find_spec("torch") is None
    vram_mb = _check_vram_mb()
    assert vram_mb == 0, f"Expected 0 MB GPU VRAM, got {vram_mb} MB!"
    print(f"[Gate 4] Golden Base (AutoStart+README9+CREATE_NO_WINDOW+AgentConfig+IPC4001+Redaction), gpu_vram={vram_mb} MB -> PASS")


async def _run_all() -> int:
    print("=" * 76)
    print("DeskPilot v2.0 Phase 8A: Devices + Computer-Use Harness Verification Suite")
    print("=" * 76)
    await test_gate1_device_driver_and_coordinates()
    await test_gate2_guardrail_middleware()
    await test_gate3_agent_loop_escalation_steering_and_trace()
    await test_gate4_golden_base_protections()
    print("=" * 76)
    print("ALL DESKPILOT v2.0 PHASE 8A GATES PASSED (4/4)!")
    print("=" * 76)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run_all()))
