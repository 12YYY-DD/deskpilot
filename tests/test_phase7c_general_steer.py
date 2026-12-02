"""Phase 7C Verification Suite: Passwordless Entry, Idempotent Replace, Control/Payload Split & Live Steering.

Automated acceptance gates:
  Gate 1: Passwordless one-click entry ("进入微信"/"快速登录") allowed vs credential Edit("密码") /
          "请在手机上确认" / QR / CAPTCHA 100% HUMAN_HANDOFF_GATE + StageRunner 1-click entry flow
  Gate 2: StageRunner `clear_input` & `paste_text(replace=True, text="")` clear-only without pasting
  Gate 3: `send_im` strict Control/Payload separation (image-only with text="" NEVER leaks "把汉字删了/现在再发一次")
          + IMMessenger clears existing draft via Ctrl+A + BackSpace before pasting
  Gate 4: `ConversationHistory` records `screenshot_path` into `turn.files` + targeted window screenshot
  Gate 5: Live Steering / Supersede: "取消" cancels pending approval immediately; new revision ("把汉字删了")
          supersedes pending approval silently (no timeout warning, clears IPC pending_approval banner) and
          injects superseded context into splitter for clean re-execution + 0 MB GPU VRAM!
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
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deskpilot.adapters.im_messenger import IMMessenger, IMSendResult
from deskpilot.config import DeepSeekConfig, DeskPilotConfig, FeishuConfig
from deskpilot.core_bridge import CaptureResult, TakeoverState, UIASnapshot, UIElement, WindowEntry
from deskpilot.gateway_feishu import FeishuGateway, IncomingMessage
from deskpilot.guardrails import (
    RiskLevel,
    detect_human_handoff_gate,
    detect_transition_loading,
    find_passwordless_entry_button,
)
from deskpilot.ipc_server import LocalIpcServer
from deskpilot.main import DeskPilotApp
from deskpilot.scheduler import (
    ConversationHistory,
    EventContextPool,
    ProgressCardTracker,
    ResourceLockScheduler,
    SubTaskSpec,
)
from deskpilot.stage_runner import StageRunner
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
        return _FakeResp(data=SimpleNamespace(image_key=f"img_7c_{self._seq}"))

    def _create_file(self, _req: Any) -> _FakeResp:
        self._seq += 1
        return _FakeResp(data=SimpleNamespace(file_key=f"file_7c_{self._seq}"))

    def _create_msg(self, req: Any) -> _FakeResp:
        self._seq += 1
        rec = {
            "message_id": f"om_7c_{self._seq}",
            "msg_type": req.request_body.msg_type,
            "content": json.loads(req.request_body.content),
        }
        self.sent_messages.append(rec)
        return _FakeResp(data=SimpleNamespace(message_id=rec["message_id"]))


# =============================================================================
# Gate 1: Passwordless Entry vs Credential/Risk Hard Handoff
# =============================================================================

async def test_gate1_passwordless_vs_credential_handoff() -> None:
    # 1a. Passwordless buttons allowed when no credential/QR/CAPTCHA present (including coexisting secondary "切换账号")
    els_wx = [UIElement(1, "Button", "进入微信", "", (200, 300, 340, 344), enabled=True)]
    els_qq = [UIElement(2, "Button", "快速登录", "", (200, 300, 340, 344), enabled=True)]
    els_wx_real = [
        UIElement(1, "Button", "进入微信", "", (200, 300, 340, 344), enabled=True),
        UIElement(2, "Button", "切换账号", "", (200, 360, 340, 390), enabled=True),
        UIElement(3, "Button", "仅传输文件", "", (200, 400, 340, 430), enabled=True),
    ]
    assert detect_human_handoff_gate("微信", els_wx) is None
    assert find_passwordless_entry_button(els_wx, window_title="微信") is els_wx[0]
    assert detect_human_handoff_gate("QQ", els_qq) is None
    assert find_passwordless_entry_button(els_qq, window_title="QQ") is els_qq[0]
    assert detect_human_handoff_gate("微信", els_wx_real) is None
    assert find_passwordless_entry_button(els_wx_real, window_title="微信") is els_wx_real[0]

    # 1b. Credential Edit("密码") / "请在手机上确认" / QR / CAPTCHA / standalone "切换账号" -> 100% HUMAN_HANDOFF_GATE
    blocked_cases = [
        ("登录", [UIElement(1, "Edit", "密码", "", (100, 100, 300, 130)), UIElement(2, "Button", "快速登录", "", (100, 150, 220, 185))]),
        ("微信", [UIElement(1, "Text", "请在手机上确认", "", (100, 100, 300, 130))]),
        ("微信", [UIElement(1, "Text", "扫码登录", "", (100, 100, 300, 130))]),
        ("安全验证", [UIElement(1, "Edit", "图形验证码", "", (100, 100, 300, 130))]),
        ("微信", [UIElement(1, "Button", "登录新账号", "", (200, 300, 340, 344), enabled=True)]),
        ("微信", [UIElement(1, "Button", "切换账号", "", (200, 300, 340, 344), enabled=True)]),
    ]
    for title, els in blocked_cases:
        v = detect_human_handoff_gate(title, els)
        assert v is not None and v.level == RiskLevel.HUMAN_HANDOFF_GATE, f"Missed handoff: {title}/{els}"
        assert find_passwordless_entry_button(els, window_title=title) is None

    # 1c. StageRunner clicks passwordless "进入微信" once -> next step sees "请在手机上确认" -> 0 further clicks, human_handoff!
    clicks: list[tuple[int, int]] = []
    phase = {"step": 0}

    class _PasswordlessStageCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def list_windows(self) -> list[WindowEntry]:
            return [WindowEntry(500, "微信", 50, (0, 0, 800, 600), False, True)]

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            phase["step"] += 1
            if phase["step"] == 1:
                return UIASnapshot("微信", 500, (0, 0, 800, 600), 3.0, [UIElement(1, "Button", "进入微信", "", (300, 300, 420, 340))])
            return UIASnapshot("微信", 500, (0, 0, 800, 600), 3.0, [UIElement(1, "Text", "请在手机上确认", "", (260, 240, 480, 280))])

        def click(self, x: int, y: int, button: str = "left") -> None:
            clicks.append((x, y))

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            return CaptureResult(b"\xff\xd8\xff\xd9", 100, 100, 0, 0, "mock", "jpeg", 0, 1.0)

    pcore = _PasswordlessStageCore()
    psched = ResourceLockScheduler(pcore)  # type: ignore[arg-type]
    runner = StageRunner(pcore, psched, None, max_steps=4)  # type: ignore[arg-type]
    res = await runner.run_stage("pl-1", stage_goal="打开微信", target_hwnd=500)
    assert clicks == [(360, 320)], f"Expected 1 click on passwordless button, got {clicks}"
    assert not res.ok and res.status == "human_handoff" and "请在手机上确认" in res.reason

    print("[Gate 1] Passwordless entry vs credential handoff: passwordless=PASS, cred_edit+phone_confirm=100% handoff -> PASS")


# =============================================================================
# Gate 2: StageRunner `clear_input` & `paste_text(replace=True, text="")`
# =============================================================================

async def test_gate2_stage_clear_and_replace() -> None:
    ops: list[tuple[str, Any]] = []

    class _ClearCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def list_windows(self) -> list[WindowEntry]:
            return [WindowEntry(600, "编辑器", 60, (0, 0, 800, 600), False, True)]

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot("编辑器", 600, (0, 0, 800, 600), 3.0, [UIElement(1, "Edit", "输入区", "旧草稿文字", (100, 400, 700, 500))])

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            return CaptureResult(b"\xff\xd8\xff\xd9", 100, 100, 0, 0, "mock", "jpeg", 0, 1.0)

        def click(self, x: int, y: int, button: str = "left") -> None:
            ops.append(("click", (x, y)))

        def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
            ops.append(("hotkey", [k.lower() for k in keys]))

        def key(self, key_name: str, allow_esc: bool = False) -> None:
            ops.append(("key", key_name.lower()))

        def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
            ops.append(("paste", text))

    class _ClearLLM:
        def __init__(self) -> None:
            self.config = DeepSeekConfig(api_key="")
            self.step = 0

        async def step_action(self, goal: str, elements: Any, **kwargs: Any) -> Any:
            self.step += 1
            if self.step == 1:
                return SimpleNamespace(thought="先清空输入框", done=False, action={"type": "clear_input", "element_id": 1})
            if self.step == 2:
                return SimpleNamespace(thought="replace 空文本仅清空不粘贴", done=False, action={"type": "paste_text", "element_id": 1, "text": "", "replace": True})
            return SimpleNamespace(thought="完成", done=True, action={"type": "done"})

    ccore = _ClearCore()
    csched = ResourceLockScheduler(ccore)  # type: ignore[arg-type]
    crunner = StageRunner(ccore, csched, _ClearLLM(), max_steps=5)  # type: ignore[arg-type]
    cres = await crunner.run_stage("clr-1", stage_goal="把输入区文字清空", target_hwnd=600)
    assert cres.ok and cres.status == "completed"
    assert ops.count(("hotkey", ["ctrl", "a"])) == 2
    assert ops.count(("key", "backspace")) == 2
    assert not any(k == "paste" for k, _ in ops), f"paste_text(replace=True, text='') MUST NOT paste! ops={ops}"

    print("[Gate 2] StageRunner clear_input & paste_text(replace=True, text=''): 2x(Ctrl+A+BackSpace), 0 paste -> PASS")


# =============================================================================
# Gate 3: `send_im` Control/Payload Separation + IMMessenger Draft Clear
# =============================================================================

async def test_gate3_im_control_payload_split_and_clear() -> None:
    loop = asyncio.get_running_loop()
    fake_api = _MockFeishuAPI()
    cfg = DeskPilotConfig(feishu=FeishuConfig(app_id="cli_7c", app_secret="sec_7c", owner_open_id="ou_7c"))
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)

    im_ops: list[tuple[str, Any]] = []

    class _IMClearCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot(
                "微信 - 张三",
                700,
                (0, 0, 800, 600),
                3.0,
                [
                    UIElement(1, "Edit", "输入", "旧残留汉字", (100, 420, 680, 500)),
                    UIElement(2, "Button", "发送", "", (700, 520, 770, 560)),
                ],
            )

        def click(self, x: int, y: int, button: str = "left") -> None:
            im_ops.append(("click", (x, y)))

        def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
            im_ops.append(("hotkey", [k.lower() for k in keys]))

        def key(self, key_name: str, allow_esc: bool = False) -> None:
            im_ops.append(("key", key_name.lower()))

        def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
            im_ops.append(("paste_text", text))

        def paste_files_atomic(self, paths: list[str], restore_clipboard: bool = True) -> None:
            im_ops.append(("paste_files", [str(p) for p in paths]))

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            return CaptureResult(b"\xff\xd8\xff\xd9", 100, 100, 0, 0, "mock", "jpeg", 0, 1.0)

    icore = _IMClearCore()
    isched = ResourceLockScheduler(icore, gateway=gw)  # type: ignore[arg-type]
    im = IMMessenger(icore, isched, gw)  # type: ignore[arg-type]

    with tempfile.TemporaryDirectory(prefix="deskpilot_7c_im_") as td:
        shot = Path(td) / "screen_demo.jpg"
        shot.write_bytes(b"\xff\xd8\xff\xd9")

        # 3a. IMMessenger clears existing draft via Ctrl+A + BackSpace before pasting image-only file!
        t = asyncio.create_task(
            im.send_message(
                "im-clr-1",
                app_name="微信",
                recipient="张三",
                text="",
                file_paths=[shot],
                target_hwnd=700,
            )
        )
        for _ in range(50):
            if gw.pending_approval_count >= 1:
                break
            await asyncio.sleep(0.02)
        gw.cancel_pending_approvals("superseded")
        res_im = await asyncio.wait_for(t, timeout=3.0)
        assert res_im.status == "superseded"
        assert ("hotkey", ["ctrl", "a"]) in im_ops and ("key", "backspace") in im_ops
        assert ("paste_files", [str(shot)]) in im_ops
        assert not any(k == "paste_text" for k, _ in im_ops), f"Image-only send MUST NOT paste text! {im_ops}"

        # 3b. DeskPilotApp._execute_subtask strict Control/Payload separation
        captured_im_kwargs: list[dict[str, Any]] = []

        app = DeskPilotApp(cfg)
        app.gateway = gw
        app.scheduler = isched
        app.history = ConversationHistory(max_turns=8)
        pool_prev = EventContextPool()
        pool_prev.record(task_id="s1", domain="software", intent="screenshot", summary="截屏", ok=True, screenshot_path=shot)
        app.history.add_turn("截屏", pool_prev)

        async def _spy_send(task_id: str, **kwargs: Any) -> IMSendResult:
            captured_im_kwargs.append(kwargs)
            return IMSendResult(ok=True, status="sent", recipient=kwargs["recipient"], app_name=kwargs["app_name"], reason="ok")

        app.im_messenger.send_message = _spy_send  # type: ignore[method-assign]

        # Case 1: Explicit empty text="" with control wording in raw_text
        sp1 = SubTaskSpec(
            task_id="im-sep-1",
            intent="send_im",
            summary="只发截图给张三",
            target="微信",
            params={"app": "微信", "recipient": "张三", "text": ""},
            raw_text="把汉字删了，只发刚才那张截图给张三",
        )
        await app._execute_subtask(sp1, ProgressCardTracker(None, "t", [sp1]))
        assert captured_im_kwargs[-1]["text"] == "", f"Control wording leaked into text! {captured_im_kwargs[-1]}"
        assert captured_im_kwargs[-1]["file_paths"] == [shot]

        # Case 2: No text key, control wording "现在再发一次" with cross-turn screenshot
        sp2 = SubTaskSpec(
            task_id="im-sep-2",
            intent="send_im",
            summary="再发一次截图给张三",
            target="微信",
            params={"app": "微信", "recipient": "张三"},
            raw_text="现在再发一次给张三",
        )
        await app._execute_subtask(sp2, ProgressCardTracker(None, "t", [sp2]))
        assert captured_im_kwargs[-1]["text"] == "", f"Control wording '现在再发一次' leaked! {captured_im_kwargs[-1]}"
        assert captured_im_kwargs[-1]["file_paths"] == [shot]

    print("[Gate 3] send_im Control/Payload split & draft clear: zero_control_leak=True, Ctrl+A+BackSpace=True -> PASS")


# =============================================================================
# Gate 4: ConversationHistory `screenshot_path` + Targeted Window Screenshot
# =============================================================================

async def test_gate4_media_memory_and_targeted_screenshot() -> None:
    cfg = DeskPilotConfig(feishu=FeishuConfig(app_id="", app_secret="", owner_open_id=""))
    app = DeskPilotApp(cfg)
    captured_hwnds: list[int] = []
    focused_hwnds: list[int] = []

    class _ShotCore:
        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def list_windows(self) -> list[WindowEntry]:
            return [
                WindowEntry(101, "文件资源管理器", 1, (0, 0, 800, 600), False, True),
                WindowEntry(202, "DeskPilot 桌面控制中心", 2, (100, 100, 1100, 760), False, False),
            ]

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            focused_hwnds.append(int(hwnd))
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot("DeskPilot 桌面控制中心", int(hwnd or 202), (100, 100, 1100, 760), 2.0, [])

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            captured_hwnds.append(int(target_hwnd))
            return CaptureResult(b"\xff\xd8\xff\xd9", 100, 100, 0, 0, "mock", "jpeg", 0, 1.0)

    app.core = _ShotCore()  # type: ignore[assignment]
    app.scheduler.core = app.core
    with tempfile.TemporaryDirectory(prefix="deskpilot_7c_shot_") as td:
        app.config.paths.output_dir = td
        sp = SubTaskSpec(task_id="shot-dp", intent="screenshot", summary="截取 DeskPilot 窗口", target="DeskPilot", raw_text="截取 DeskPilot 窗口")
        tr = ProgressCardTracker(None, "t", [sp])
        await app._execute_subtask(sp, tr)
        app.history.add_turn("截取 DeskPilot 窗口", tr.context_pool)

        assert focused_hwnds == [202], f"Targeted screenshot MUST focus_window(202) first! got {focused_hwnds}"
        assert captured_hwnds == [202], f"Expected targeted hwnd=202 for DeskPilot, got {captured_hwnds}"
        latest = app.history.latest_files()
        assert len(latest) == 1 and latest[0].is_file() and latest[0].name.startswith("screen_")

        # Fullscreen intent "桌面" MUST capture target_hwnd=0 without focusing any specific window
        sp_desk = SubTaskSpec(task_id="shot-desk", intent="screenshot", summary="截取桌面", target="桌面", raw_text="截屏看看桌面")
        tr_desk = ProgressCardTracker(None, "t", [sp_desk])
        await app._execute_subtask(sp_desk, tr_desk)
        assert captured_hwnds[-1] == 0, f"Fullscreen '桌面' MUST capture target_hwnd=0, got {captured_hwnds}"
        assert focused_hwnds == [202], f"Fullscreen '桌面' should not focus a specific window, got {focused_hwnds}"

    print("[Gate 4] Unified media memory & targeted screenshot: focus+hwnd=202, desktop=0, files=True -> PASS")


# =============================================================================
# Gate 5: Live Steering / Supersede ("取消" & "把汉字删了") + IPC Banner Clear
# =============================================================================

async def test_gate5_live_steering_and_supersede() -> None:
    loop = asyncio.get_running_loop()
    bus = RuntimeEventBus(max_events=200)
    fake_api = _MockFeishuAPI()
    cfg = DeskPilotConfig(feishu=FeishuConfig(app_id="cli_7c", app_secret="sec_7c", owner_open_id="ou_7c"))
    app = DeskPilotApp(cfg, event_bus=bus)
    app.gateway = FeishuGateway(cfg, main_loop=loop, api_client=fake_api, event_bus=bus)
    app.scheduler.gateway = app.gateway

    class _FakeCore:
        _initialized = False

        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def reset_human_takeover(self) -> None:
            return None

    app.core = _FakeCore()  # type: ignore[assignment]
    app.scheduler.core = app.core

    with tempfile.TemporaryDirectory(prefix="deskpilot_7c_steer_") as td:
        ipc = LocalIpcServer(app, bus, port=0, logs_dir=Path(td) / "logs")
        await ipc.start()
        try:
            # 5a. Pending approval -> owner says "取消" -> immediately cancelled & IPC banner cleared!
            _, fut1 = await app.gateway.send_approval_card_async("steer-1", "向张三发送测试消息", receive_id="ou_7c")
            await asyncio.sleep(0.05)
            assert ipc.build_snapshot()["pending_approval"] is not None

            await app.handle_incoming_message(
                IncomingMessage(message_id="m1", chat_id="c1", sender_open_id="ou_7c", msg_type="text", text="取消")
            )
            dec1 = await asyncio.wait_for(fut1, timeout=2.0)
            assert dec1.action == "cancelled_by_owner"
            await asyncio.sleep(0.05)
            assert ipc.build_snapshot()["pending_approval"] is None, "IPC pending_approval MUST clear on cancel!"
            assert any("已取消当前待确认任务" in str(m["content"]) for m in fake_api.sent_messages)

            # 5b. Pending approval -> owner says "把汉字删了" -> old approval superseded silently & context injected into splitter!
            _, fut2 = await app.gateway.send_approval_card_async("steer-2", "向张三发送图片+旧汉字草稿", receive_id="ou_7c")
            await asyncio.sleep(0.05)
            assert ipc.build_snapshot()["pending_approval"] is not None

            seen_histories: list[str] = []

            async def _spy_split(text: str, *, image_bytes: bytes | None = None, recent_history: str = "") -> list[SubTaskSpec]:
                seen_histories.append(recent_history)
                return [
                    SubTaskSpec(
                        task_id="steer-new-im",
                        intent="send_im",
                        summary="给张三只发纯图",
                        target="微信",
                        params={"app": "微信", "recipient": "张三", "text": ""},
                        raw_text=text,
                    )
                ]

            app.splitter.split = _spy_split  # type: ignore[method-assign]
            re_sent_texts: list[str] = []

            async def _mock_send_clean(task_id: str, **kwargs: Any) -> IMSendResult:
                re_sent_texts.append(str(kwargs.get("text", "")))
                return IMSendResult(ok=True, status="sent", recipient="张三", app_name="微信", reason="纯图发送成功")

            app.im_messenger.send_message = _mock_send_clean  # type: ignore[method-assign]

            await app.handle_incoming_message(
                IncomingMessage(message_id="m2", chat_id="c1", sender_open_id="ou_7c", msg_type="text", text="把汉字删了")
            )
            dec2 = await asyncio.wait_for(fut2, timeout=2.0)
            assert dec2.action == "superseded"
            await asyncio.sleep(0.05)
            assert ipc.build_snapshot()["pending_approval"] is None, "IPC pending_approval MUST clear on supersede!"
            assert seen_histories and "steer-2" in seen_histories[0] and "旧汉字草稿" in seen_histories[0]
            assert re_sent_texts == [""], f"Revised draft MUST have empty text, got {re_sent_texts}"
        finally:
            await ipc.stop()

    assert importlib.util.find_spec("torch") is None
    vram_mb = _check_vram_mb()
    assert vram_mb == 0, f"Expected 0 MB GPU VRAM, got {vram_mb} MB!"
    print(f"[Gate 5] Live Steering & Supersede: cancel+supersede+ipc_banner_clear+context_inject=PASS, gpu_vram={vram_mb} MB -> PASS")


# =============================================================================
# Gate 6: Post-Login Transition Splash -> Main Window HWND Handoff
# =============================================================================

async def test_gate6_splash_to_main_hwnd_handoff() -> None:
    assert detect_transition_loading([UIElement(1, "Text", "正在进入", "", (10, 10, 120, 40))]) == "正在进入"
    assert detect_transition_loading([UIElement(1, "Button", "发送", "", (10, 10, 80, 40))]) == ""

    # 6a. Full real-host sequence: old login splash (6360350) -> click "进入微信" ->
    #     poll #1: 6360350 shows "正在进入" -> poll #2: 6360350 destroyed, main window 8888888 (960x680) appears ->
    #     IMMessenger switches HWND to 8888888, NEVER draws red box on 6360350, approves & sends on 8888888!
    OLD_HWND = 6360350
    NEW_HWND = 8888888

    class _HandoffCore:
        def __init__(self, *, phone_confirm_after_click: bool = False) -> None:
            self.phone_confirm_after_click = phone_confirm_after_click
            self.clicked_entry = False
            self.poll_after_click = 0
            self.clicks: list[tuple[int, int]] = []
            self.red_box_hwnds: list[int] = []
            self.focused_hwnds: list[int] = []

        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def list_windows(self) -> list[WindowEntry]:
            if not self.clicked_entry:
                return [WindowEntry(OLD_HWND, "微信", 701, (600, 300, 960, 740), False, True)]
            if self.phone_confirm_after_click:
                return [WindowEntry(OLD_HWND, "微信", 701, (600, 300, 960, 740), False, True)]
            self.poll_after_click += 1
            if self.poll_after_click == 1:
                return [WindowEntry(OLD_HWND, "微信", 701, (600, 300, 960, 740), False, True)]
            # Poll >= 2: old login splash destroyed, brand-new main window 8888888 (960x680) appears!
            return [WindowEntry(NEW_HWND, "微信", 701, (100, 100, 1060, 780), False, True)]

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            self.focused_hwnds.append(hwnd)
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            if hwnd == OLD_HWND:
                if not self.clicked_entry:
                    return UIASnapshot(
                        "微信",
                        OLD_HWND,
                        (600, 300, 960, 740),
                        3.0,
                        [
                            UIElement(1, "Button", "进入微信", "", (700, 500, 860, 540), enabled=True),
                            UIElement(2, "Button", "切换账号", "", (700, 560, 860, 590), enabled=True),
                        ],
                    )
                if self.phone_confirm_after_click:
                    return UIASnapshot(
                        "微信",
                        OLD_HWND,
                        (600, 300, 960, 740),
                        3.0,
                        [UIElement(1, "Text", "请在手机上确认", "", (680, 460, 880, 500), enabled=True)],
                    )
                if self.poll_after_click >= 2:
                    raise RuntimeError(f"HWND {OLD_HWND} already destroyed")
                return UIASnapshot(
                    "微信",
                    OLD_HWND,
                    (600, 300, 960, 740),
                    3.0,
                    [UIElement(1, "Text", "正在进入", "", (720, 480, 840, 520), enabled=True)],
                )
            # Main window 8888888 (960x680)
            return UIASnapshot(
                "微信",
                NEW_HWND,
                (100, 100, 1060, 780),
                3.0,
                [
                    UIElement(1, "Edit", "搜索", "", (120, 120, 320, 150), enabled=True),
                    UIElement(2, "ListItem", "张三", "", (120, 170, 320, 220), enabled=True),
                    UIElement(3, "Text", "张三", "", (380, 120, 520, 150), enabled=True),
                    UIElement(4, "Edit", "输入", "", (380, 600, 980, 700), enabled=True),
                    UIElement(5, "Button", "发送(S)", "", (960, 720, 1040, 760), enabled=True),
                ],
            )

        def click(self, x: int, y: int, button: str = "left") -> None:
            self.clicks.append((x, y))
            if (x, y) == (780, 520):
                self.clicked_entry = True

        def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
            pass

        def key(self, key_name: str, allow_esc: bool = False) -> None:
            pass

        def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
            pass

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            if boxes:
                self.red_box_hwnds.append(target_hwnd)
            return CaptureResult(b"\xff\xd8\xff\xd9", 960, 680, 0, 0, "mock", "jpeg", 0, 1.0)

    cfg = DeskPilotConfig(feishu=FeishuConfig(owner_open_id="ou_g6"))
    fake_api = _MockFeishuAPI()
    gw = FeishuGateway(cfg, api_client=fake_api)
    gw.set_main_loop(asyncio.get_running_loop())

    core_ok = _HandoffCore(phone_confirm_after_click=False)
    sched_ok = ResourceLockScheduler(core_ok, gateway=gw)  # type: ignore[arg-type]
    im_ok = IMMessenger(core_ok, sched_ok, gw)  # type: ignore[arg-type]

    async def _auto_approve() -> None:
        for _ in range(80):
            if gw.pending_approval_count > 0:
                gw.resolve_approval_local("im-send-g6-handoff", "approve")
                return
            await asyncio.sleep(0.05)

    approver = asyncio.create_task(_auto_approve())
    res_ok = await im_ok.send_message(
        "g6-handoff",
        app_name="微信",
        recipient="张三",
        text="你好",
        approval_timeout_s=5.0,
        receive_id="ou_g6",
    )
    await approver

    assert res_ok.ok and res_ok.status == "sent", f"Expected sent after handoff, got {res_ok}"
    assert res_ok.target_hwnd == NEW_HWND, f"Expected target_hwnd={NEW_HWND}, got {res_ok.target_hwnd}"
    assert OLD_HWND not in core_ok.red_box_hwnds, f"NEVER draw red box on old splash {OLD_HWND}! got {core_ok.red_box_hwnds}"
    assert core_ok.red_box_hwnds == [NEW_HWND], f"Expected red box ONLY on {NEW_HWND}, got {core_ok.red_box_hwnds}"

    # 6b. Phone confirmation after clicking "进入微信" -> 0 further clicks, immediate human_handoff!
    core_phone = _HandoffCore(phone_confirm_after_click=True)
    sched_phone = ResourceLockScheduler(core_phone, gateway=gw)  # type: ignore[arg-type]
    im_phone = IMMessenger(core_phone, sched_phone, gw)  # type: ignore[arg-type]
    res_phone = await im_phone.send_message(
        "g6-phone",
        app_name="微信",
        recipient="张三",
        text="你好",
        approval_timeout_s=5.0,
        receive_id="ou_g6",
    )
    assert not res_phone.ok and res_phone.status == "human_handoff", f"Expected human_handoff, got {res_phone}"
    assert len(core_phone.clicks) == 1, f"Expected strictly 1 click (entry) + 0 clicks after phone_confirm, got {core_phone.clicks}"
    assert core_phone.red_box_hwnds == [], f"Expected 0 red boxes on human_handoff, got {core_phone.red_box_hwnds}"

    # 6c. Anti-false-start guard: small login splash (320x420) showing nickname Text("壮志凌雲") without Edit or resize
    #     MUST NEVER be mistaken for ready main window -> MUST wait until timeout and return loading_timeout!
    class _StuckSplashCore:
        def __init__(self) -> None:
            self.clicked = False
            self.red_boxes = 0

        def is_human_takeover(self) -> TakeoverState:
            return TakeoverState(False, "", 0.0, 0)

        def list_windows(self) -> list[WindowEntry]:
            return [WindowEntry(OLD_HWND, "微信", 702, (600, 300, 920, 720), False, True)]

        def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
            return 0

        def uia_snapshot(self, hwnd: int = 0, max_elements: int = 120) -> UIASnapshot:
            if not self.clicked:
                return UIASnapshot(
                    "微信",
                    OLD_HWND,
                    (600, 300, 920, 720),
                    3.0,
                    [UIElement(1, "Button", "进入微信", "", (680, 500, 840, 540), enabled=True)],
                )
            return UIASnapshot(
                "微信",
                OLD_HWND,
                (600, 300, 920, 720),
                3.0,
                [UIElement(1, "Text", "壮志凌雲", "", (700, 440, 820, 470), enabled=True)],
            )

        def click(self, x: int, y: int, button: str = "left") -> None:
            self.clicked = True

        def capture_screen(self, target_hwnd: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> CaptureResult:
            if boxes:
                self.red_boxes += 1
            return CaptureResult(b"\xff\xd8\xff\xd9", 320, 420, 0, 0, "mock", "jpeg", 0, 1.0)

    core_stuck = _StuckSplashCore()
    sched_stuck = ResourceLockScheduler(core_stuck, gateway=gw)  # type: ignore[arg-type]
    im_stuck = IMMessenger(core_stuck, sched_stuck, gw)  # type: ignore[arg-type]
    _, err_stuck = await im_stuck._ensure_post_entry_window_ready(
        "g6-stuck",
        "微信",
        OLD_HWND,
        False,
        "ou_g6",
        recipient="张三",
        max_wait_s=0.65,
        poll_interval_s=0.15,
    )
    assert err_stuck is not None and err_stuck.status == "loading_timeout", f"Small splash with nickname MUST timeout safely, got {err_stuck}"
    assert core_stuck.red_boxes == 0

    print(
        f"[Gate 6] Splash->Main HWND handoff: {OLD_HWND}->{NEW_HWND}, red_box_hwnds={core_ok.red_box_hwnds}, "
        f"phone_confirm_clicks={len(core_phone.clicks)}, small_splash_guard=loading_timeout -> PASS"
    )


async def _run_all() -> int:
    print("=" * 74)
    print("DeskPilot Phase 7C: Passwordless Entry, Replace, Control/Payload & Live Steering")
    print("=" * 74)
    await test_gate1_passwordless_vs_credential_handoff()
    await test_gate2_stage_clear_and_replace()
    await test_gate3_im_control_payload_split_and_clear()
    await test_gate4_media_memory_and_targeted_screenshot()
    await test_gate5_live_steering_and_supersede()
    await test_gate6_splash_to_main_hwnd_handoff()
    print("=" * 74)
    print("ALL PHASE 7C GATES PASSED (6/6)!")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run_all()))
