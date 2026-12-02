"""Phase 3 Verification Suite: DeepSeek Three-Tier Client, Dual-Track Scheduler, Guardrails & Adapters.

Automated acceptance gates:
  Gate 1: Feishu `post` rich-text + image_resource download, DeepSeek R1 sanitization (no
          reasoning_content / no temperature), IntentSplitter 0-token & multi-intent, vision degradation
  Gate 2: Dual-track concurrency stress test (T1 CAP_BG + T2 RED_LIGHT 1.5s wait + T3 seat click):
          asserts T3 acquires DesktopSeatLock in < 150 ms while T2 is suspended, all seat holds < 1.0 s
  Gate 3: Human physical takeover pause & resume loop (immediate lock release -> recovery card -> resume)
  Gate 4: Traffic-light RED_LIGHT (send/submit/delete/pay/enter), HUMAN_HANDOFF_GATE (CAPTCHA/QR/exam),
          and cross-process WeChat anti-misdelivery verification (chat switch 张三 -> 项目大群 100% blocked)
  Gate 5: Three adapters (AppLauncher Steam/shortcut + CAP_BG, IMMessenger, Antigravity CLI + Window UIA),
          `deskpilot.main --check`, and 0 MB GPU VRAM discipline
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PIL import Image

from deskpilot.adapters.antigravity_ctl import AntigravityController
from deskpilot.adapters.app_launcher import AppCatalog, AppLauncher
from deskpilot.adapters.im_messenger import IM_APP_PROFILES, IMMessenger, IMSendResult, resolve_im_profile
from deskpilot.config import DeepSeekConfig, DeskPilotConfig, FeishuConfig
from deskpilot.core_bridge import DeskCore, TakeoverState, UIASnapshot, UIElement, WindowEntry
from deskpilot.gateway_feishu import FeishuGateway, IncomingMessage
from deskpilot.guardrails import (
    RiskLevel,
    detect_human_handoff_gate,
    evaluate_action,
)
from deskpilot.llm_deepseek import DeepSeekClient, STEP_ACTION_SYSTEM_PROMPT
from deskpilot.main import DeskPilotApp
from deskpilot.scheduler import IntentSplitter, ProgressCardTracker, ResourceLockScheduler, SubTaskSpec


# =============================================================================
# Cross-Process Native Win32 Target Window for Phase 3 Adapter Integration
# =============================================================================

WM_P3_SET_TITLE_GROUP = 0x8101
WM_P3_SET_TITLE_ZHANGSAN = 0x8102
WM_P3_SET_TITLE_LAUNCHER = 0x8103
WM_P3_SET_TITLE_GAME_READY = 0x8104
WM_P3_SET_TITLE_ANTIGRAVITY = 0x8105
WM_P3_CLOSE = 0x8109

ID_P3_EDIT = 301
ID_P3_BTN_SEND = 302
ID_P3_BTN_PLAY = 303
ID_P3_BTN_SAFE = 304
ID_P3_STATIC_LOG = 305


def _run_phase3_target_window() -> int:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    gdi32 = ctypes.windll.gdi32

    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass

    LRESULT = ctypes.c_ssize_t
    WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.SetWindowTextW.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.UpdateWindow.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    state = {"hwnd": 0, "edit": 0, "log": 0, "send_clicks": 0, "play_clicks": 0, "safe_clicks": 0}

    def _update_log() -> None:
        user32.SetWindowTextW(
            state["log"],
            f"SEND={state['send_clicks']};PLAY={state['play_clicks']};SAFE={state['safe_clicks']}",
        )

    def wnd_proc(hwnd, msg, wp, lp):
        if msg == 0x0111:  # WM_COMMAND
            cid = wp & 0xFFFF
            if cid == ID_P3_BTN_SEND:
                state["send_clicks"] += 1
                _update_log()
            elif cid == ID_P3_BTN_PLAY:
                state["play_clicks"] += 1
                _update_log()
                # Clicking "开始游戏" transitions window title to game-ready state!
                user32.SetWindowTextW(hwnd, "崩坏：星穹铁道 - 游戏主界面")
            elif cid == ID_P3_BTN_SAFE:
                state["safe_clicks"] += 1
                _update_log()
            return 0
        if msg == WM_P3_SET_TITLE_GROUP:
            user32.SetWindowTextW(hwnd, "微信 - 项目大群")
            return 0
        if msg == WM_P3_SET_TITLE_ZHANGSAN:
            user32.SetWindowTextW(hwnd, "微信 - 张三")
            user32.SetWindowTextW(state["edit"], "")
            return 0
        if msg == WM_P3_SET_TITLE_LAUNCHER:
            user32.SetWindowTextW(hwnd, "米哈游启动器 - StarRail")
            return 0
        if msg == WM_P3_SET_TITLE_GAME_READY:
            user32.SetWindowTextW(hwnd, "崩坏：星穹铁道 - 游戏主界面")
            return 0
        if msg == WM_P3_SET_TITLE_ANTIGRAVITY:
            user32.SetWindowTextW(hwnd, "Antigravity - DeskPilot Workspace")
            user32.SetWindowTextW(state["edit"], "")
            return 0
        if msg in (WM_P3_CLOSE, 0x0010):
            user32.DestroyWindow(hwnd)
            return 0
        if msg == 0x0002:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    proc_cb = WNDPROCTYPE(wnd_proc)
    hinst = kernel32.GetModuleHandleW(None)
    cls = WNDCLASSEXW()
    cls.cbSize = ctypes.sizeof(WNDCLASSEXW)
    cls.lpfnWndProc = proc_cb
    cls.hInstance = hinst
    cls.hbrBackground = gdi32.CreateSolidBrush(0x00F6F6F6)
    cls.lpszClassName = "DeskPilotPhase3TargetWin"
    user32.RegisterClassExW(ctypes.byref(cls))

    WS_OVERLAPPEDWINDOW = 0x00CF0000
    WS_VISIBLE = 0x10000000
    WS_CHILD = 0x40000000
    WS_TABSTOP = 0x00010000
    WS_BORDER = 0x00800000
    ES_AUTOHSCROLL = 0x0080

    hwnd = user32.CreateWindowExW(
        0, "DeskPilotPhase3TargetWin", "微信 - 张三",
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        140, 100, 660, 420, 0, 0, hinst, None,
    )
    state["hwnd"] = int(hwnd)

    state["log"] = int(
        user32.CreateWindowExW(
            0, "STATIC", "SEND=0;PLAY=0;SAFE=0",
            WS_CHILD | WS_VISIBLE,
            24, 20, 580, 28, hwnd, ID_P3_STATIC_LOG, hinst, None,
        )
    )
    user32.CreateWindowExW(
        0, "BUTTON", "开始游戏",
        WS_CHILD | WS_VISIBLE | WS_TABSTOP,
        24, 62, 140, 38, hwnd, ID_P3_BTN_PLAY, hinst, None,
    )
    user32.CreateWindowExW(
        0, "BUTTON", "安全操作",
        WS_CHILD | WS_VISIBLE | WS_TABSTOP,
        184, 62, 140, 38, hwnd, ID_P3_BTN_SAFE, hinst, None,
    )
    state["edit"] = int(
        user32.CreateWindowExW(
            0x00000200, "EDIT", "",
            WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL,
            24, 140, 580, 40, hwnd, ID_P3_EDIT, hinst, None,
        )
    )
    user32.CreateWindowExW(
        0, "BUTTON", "发送",
        WS_CHILD | WS_VISIBLE | WS_TABSTOP,
        464, 200, 140, 42, hwnd, ID_P3_BTN_SEND, hinst, None,
    )

    user32.ShowWindow(hwnd, 5)
    user32.UpdateWindow(hwnd)

    # Second bare zero-child Win32 window simulating WeChat 4.x Qt/self-drawn surface (0 UIA chat controls)
    def wx4_proc(w_hwnd, msg, wp, lp):
        if msg in (WM_P3_CLOSE, 0x0010):
            user32.DestroyWindow(w_hwnd)
            return 0
        return user32.DefWindowProcW(w_hwnd, msg, wp, lp)

    wx4_cb = WNDPROCTYPE(wx4_proc)
    cls_wx4 = WNDCLASSEXW()
    cls_wx4.cbSize = ctypes.sizeof(WNDCLASSEXW)
    cls_wx4.lpfnWndProc = wx4_cb
    cls_wx4.hInstance = hinst
    cls_wx4.hbrBackground = gdi32.CreateSolidBrush(0x00EDEDED)
    cls_wx4.lpszClassName = "DeskPilotPhase3Wx4SelfDrawn"
    user32.RegisterClassExW(ctypes.byref(cls_wx4))

    wx4_hwnd = user32.CreateWindowExW(
        0, "DeskPilotPhase3Wx4SelfDrawn", "微信",
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        180, 140, 760, 520, 0, 0, hinst, None,
    )
    user32.ShowWindow(wx4_hwnd, 5)
    user32.UpdateWindow(wx4_hwnd)

    print(
        json.dumps(
            {"hwnd": state["hwnd"], "edit": state["edit"], "log": state["log"], "wx4_hwnd": int(wx4_hwnd)}
        ),
        flush=True,
    )

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


# =============================================================================
# Shared Helpers & Fakes
# =============================================================================

def _read_remote_text(hwnd: int) -> str:
    u32 = ctypes.windll.user32
    u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.SendMessageW.restype = ctypes.c_ssize_t
    n = u32.SendMessageW(hwnd, 0x000E, 0, 0)
    buf = ctypes.create_unicode_buffer(max(1, int(n) + 1))
    u32.SendMessageW(hwnd, 0x000D, len(buf), ctypes.addressof(buf))
    return buf.value


def _post_win_msg(hwnd: int, msg_id: int) -> None:
    u32 = ctypes.windll.user32
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.PostMessageW.restype = wintypes.BOOL
    u32.PostMessageW(hwnd, msg_id, 0, 0)


def _clipboard_set_text(text: str) -> None:
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.restype = wintypes.BOOL
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    enc = (text + "\x00").encode("utf-16-le")
    for _ in range(15):
        if u32.OpenClipboard(0):
            break
        time.sleep(0.01)
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(0x0002, len(enc))
        p = k32.GlobalLock(h)
        ctypes.memmove(p, enc, len(enc))
        k32.GlobalUnlock(h)
        u32.SetClipboardData(13, h)
    finally:
        u32.CloseClipboard()


def _clipboard_get_text() -> str:
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    u32.GetClipboardData.restype = wintypes.HANDLE
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.restype = wintypes.BOOL
    for _ in range(15):
        if u32.OpenClipboard(0):
            break
        time.sleep(0.01)
    try:
        h = u32.GetClipboardData(13)
        if not h:
            return ""
        p = k32.GlobalLock(h)
        if not p:
            return ""
        try:
            return ctypes.wstring_at(p)
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()


def _probe_interactive_sendinput() -> bool:
    u32 = ctypes.WinDLL("user32", use_last_error=True)

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    inp = INPUT()
    inp.type = 0
    inp.u.mi.dwFlags = 0x0001
    inp.u.mi.dwExtraInfo = 0x41475901
    return u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1


def _check_vram_mb() -> int:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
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
    def __init__(self, *, ok: bool = True, data: Any = None, file_bytes: bytes | None = None) -> None:
        self._ok = ok
        self.code = 0 if ok else 400
        self.msg = "ok" if ok else "err"
        self.data = data
        self.file = io.BytesIO(file_bytes) if file_bytes is not None else None

    def success(self) -> bool:
        return self._ok


class MockFeishuAPI:
    def __init__(self, resources: dict[tuple[str, str, str], bytes] | None = None) -> None:
        self.resources = resources or {}
        self.resource_calls: list[tuple[str, str, str]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.patched_messages: list[dict[str, Any]] = []
        self.image_uploads: list[bytes] = []
        self._seq = 0
        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                message_resource=SimpleNamespace(get=self._get_res),
                image=SimpleNamespace(create=self._create_img),
                file=SimpleNamespace(create=self._create_file),
                message=SimpleNamespace(create=self._create_msg, patch=self._patch_msg),
            )
        )

    def _get_res(self, req: Any) -> _FakeResp:
        key = (req.message_id, req.file_key, req.type)
        self.resource_calls.append(key)
        raw = self.resources.get(key)
        return _FakeResp(ok=(raw is not None), file_bytes=raw)

    def _create_img(self, req: Any) -> _FakeResp:
        self._seq += 1
        raw = req.request_body.image.read()
        self.image_uploads.append(raw)
        return _FakeResp(data=SimpleNamespace(image_key=f"img_p3_{self._seq}"))

    def _create_file(self, req: Any) -> _FakeResp:
        self._seq += 1
        return _FakeResp(data=SimpleNamespace(file_key=f"file_p3_{self._seq}"))

    def _create_msg(self, req: Any) -> _FakeResp:
        self._seq += 1
        rec = {
            "message_id": f"om_p3_{self._seq}",
            "msg_type": req.request_body.msg_type,
            "receive_id": req.request_body.receive_id,
            "content": json.loads(req.request_body.content),
        }
        self.sent_messages.append(rec)
        return _FakeResp(data=SimpleNamespace(message_id=rec["message_id"]))

    def _patch_msg(self, req: Any) -> _FakeResp:
        self.patched_messages.append(
            {"message_id": req.message_id, "content": json.loads(req.request_body.content)}
        )
        return _FakeResp()


def _make_card_click(operator_open_id: str, task_id: str, action: str, label: str = "确认") -> Any:
    return SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=operator_open_id),
            action=SimpleNamespace(value={"task_id": task_id, "action": action, "label": label}),
        )
    )


class MockOpenAIClient:
    """Mock AsyncOpenAI recording exact kwargs & simulating reasoner/chat/vision."""

    def __init__(self, *, fail_vision: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_vision = fail_vision
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        model = kwargs.get("model", "")
        msgs = kwargs.get("messages", [])

        is_vision_call = bool(
            msgs and isinstance(msgs[-1].get("content"), list) and not kwargs.get("response_format")
        )
        if is_vision_call:
            if self.fail_vision:
                raise RuntimeError("404 NotFound: model 'deepseek-flash' does not support image_url")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="图中显示了一个红色发送按钮。"))]
            )
        if msgs and isinstance(msgs[-1].get("content"), list) and self.fail_vision:
            raise RuntimeError("404 NotFound: multimodal step_action does not support image_url")

        if model in ("deepseek-v4-pro", "deepseek-reasoner"):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"stages":["collect","delegate","review"]}',
                            reasoning_content="step-by-step hidden chain of thought",
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45),
            )

        # deepseek-flash / deepseek-chat: distinguish IntentSplitter vs step_action
        sys_txt = msgs[0]["content"] if msgs else ""
        if "意图拆解器" in sys_txt:
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "tasks": [
                                        {
                                            "intent": "launch_app",
                                            "target": "星铁",
                                            "summary": "启动并更新星铁",
                                            "params": {"app_name": "星铁"},
                                        },
                                        {
                                            "intent": "send_im",
                                            "target": "微信",
                                            "summary": "微信给张三发消息",
                                            "params": {"app": "微信", "recipient": "张三", "text": "晚上开黑"},
                                        },
                                    ]
                                },
                                ensure_ascii=False,
                            )
                        )
                    )
                ]
            )

        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "thought": "点击安全操作按钮",
                                "done": False,
                                "action": {"type": "click", "element_id": 1, "target_name": "安全操作"},
                            },
                            ensure_ascii=False,
                        )
                    )
                )
            ]
        )


# =============================================================================
# Gate 1: Feishu `post` Rich-Text + DeepSeek Three-Tier Protocol + IntentSplitter
# =============================================================================

async def test_gate1_post_and_deepseek() -> None:
    loop = asyncio.get_running_loop()

    # 1a. Feishu mobile `post` rich-text + embedded img auto-download
    jpg_buf = io.BytesIO()
    Image.new("RGB", (2560, 1600), color=(35, 110, 210)).save(jpg_buf, format="JPEG", quality=85)
    big_jpeg = jpg_buf.getvalue()

    fake_api = MockFeishuAPI(resources={("om_post_1", "img_v3_post_pic", "image"): big_jpeg})
    delivered: list[IncomingMessage] = []
    ev_done = asyncio.Event()

    async def _on_msg(m: IncomingMessage) -> None:
        delivered.append(m)
        ev_done.set()

    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p3", app_secret="sec_p3", owner_open_id="ou_owner_p3")
    )
    gw = FeishuGateway(cfg, main_loop=loop, on_message=_on_msg, api_client=fake_api)

    post_payload = {
        "zh_cn": {
            "title": "发图任务",
            "content": [
                [{"tag": "text", "text": "帮我把这张截图发给"}, {"tag": "text", "text": "微信里的张三"}],
                [{"tag": "img", "image_key": "img_v3_post_pic"}, {"tag": "text", "text": "备注：今晚开黑"}],
            ],
        }
    }
    post_event = SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_owner_p3")),
            message=SimpleNamespace(
                message_id="om_post_1",
                chat_id="oc_chat_1",
                message_type="post",
                content=json.dumps(post_payload, ensure_ascii=False),
            ),
        )
    )
    gw.handle_message_event(post_event)
    await asyncio.wait_for(ev_done.wait(), timeout=3.0)
    assert len(delivered) == 1
    assert "发图任务" in delivered[0].text and "微信里的张三" in delivered[0].text and "今晚开黑" in delivered[0].text
    assert delivered[0].image_key == "img_v3_post_pic"
    assert delivered[0].binary_bytes == big_jpeg
    assert ("om_post_1", "img_v3_post_pic", "image") in fake_api.resource_calls

    # 1b. DeepSeek R1 message sanitization (strip reasoning_content, forbid temperature/top_p)
    mock_llm_client = MockOpenAIClient(fail_vision=False)
    mock_vision_fail = MockOpenAIClient(fail_vision=True)
    ds_cfg = DeepSeekConfig(
        api_key="sk-mock",
        vision_base_url="https://vision.example.local/v1",
        vision_api_key="sk-vision-mock",
    )
    assert ds_cfg.resolved_vision_base_url == "https://vision.example.local/v1"

    ds = DeepSeekClient(ds_cfg, client=mock_llm_client, vision_client=mock_llm_client)
    dirty_history = [
        {"role": "user", "content": "帮我拆解作业任务"},
        {"role": "assistant", "content": "好的", "reasoning_content": "MUST BE STRIPPED BEFORE R1 CALL"},
        {"role": "user", "content": "继续下一步"},
    ]
    r1_res = await ds.plan_or_reason(dirty_history)
    r1_call = mock_llm_client.calls[-1]
    assert r1_call["model"] == "deepseek-v4-pro"
    assert "temperature" not in r1_call and "top_p" not in r1_call
    assert all("reasoning_content" not in m for m in r1_call["messages"])
    assert r1_res.reasoning_content == "step-by-step hidden chain of thought"

    # 1c. DeepSeek-V4.1-Flash step_action fixed prefix prompt + single-RPC native multimodal + graceful text fallback
    el = UIElement(id=1, role="Button", name="安全操作", value="", rect=(10, 20, 120, 50))
    step_res = await ds.step_action("点击安全操作", [el], window_title="测试窗")
    chat_call = mock_llm_client.calls[-1]
    assert chat_call["model"] == "deepseek-flash"
    assert chat_call.get("extra_body") == {"thinking": {"type": "disabled"}}
    assert chat_call["messages"][0]["content"] == STEP_ACTION_SYSTEM_PROMPT
    assert step_res.action["type"] == "click" and step_res.action["element_id"] == 1

    # Single-RPC native multimodal step_action (image_url + response_format=json_object in 1 call)
    calls_before_mm = len(mock_llm_client.calls)
    step_mm = await ds.step_action("点击安全操作", [el], window_title="测试窗", image_bytes=big_jpeg)
    assert len(mock_llm_client.calls) == calls_before_mm + 1
    mm_call = mock_llm_client.calls[-1]
    assert isinstance(mm_call["messages"][-1]["content"], list)
    assert mm_call["messages"][-1]["content"][1]["type"] == "image_url"
    assert mm_call.get("response_format") == {"type": "json_object"}
    assert step_mm.action["type"] == "click"

    # Graceful fallback to plain text when remote endpoint rejects image_url in step_action
    ds_mm_fallback = DeepSeekClient(ds_cfg, client=mock_llm_client, vision_client=mock_vision_fail)
    step_fb = await ds_mm_fallback.step_action("点击安全操作", [el], window_title="测试窗", image_bytes=big_jpeg)
    assert step_fb.action["type"] == "click"
    assert isinstance(mock_llm_client.calls[-1]["messages"][-1]["content"], str)

    # 1d. DeepSeek-Flash native vision resize (2560x1600 -> 1280x800) + thinking disabled + graceful degradation
    vis_ok = await ds.inspect_image(big_jpeg, "描述按钮位置")
    vis_call = mock_llm_client.calls[-1]
    assert vis_ok.ok and not vis_ok.degraded and vis_ok.width == 1280 and vis_ok.height == 800
    assert vis_call["model"] == "deepseek-flash" and vis_call.get("extra_body") == {"thinking": {"type": "disabled"}}

    ds_degraded = DeepSeekClient(ds_cfg, client=mock_llm_client, vision_client=mock_vision_fail)
    vis_deg = await ds_degraded.inspect_image(big_jpeg, "描述按钮位置")
    assert not vis_deg.ok and vis_deg.degraded and "安全降级" in vis_deg.fallback_hint

    # 1e. IntentSplitter: 0-token fast path + multi-intent split + sequential deps + complex_job guard
    splitter = IntentSplitter(ds)
    calls_before = len(mock_llm_client.calls)
    fast_shot = await splitter.split("截屏")
    fast_stat = await splitter.split("任务状态")
    fast_rst = await splitter.split("复位接管")
    assert len(mock_llm_client.calls) == calls_before  # strictly 0 LLM calls!
    assert fast_shot[0].intent == "screenshot" and fast_shot[0].zero_token
    assert fast_stat[0].intent == "status" and fast_rst[0].intent == "reset_takeover"

    # Cross-app homework screenshot + Antigravity solving MUST unify into ONE complex_job (never split!)
    cj = await splitter.split("把最小化 Edge 里的信号与系统学习通作业逐一截图交给 Antigravity 新会话解决")
    assert len(cj) == 1 and cj[0].intent == "complex_job"

    # Heuristic sequential dependency: "打开网易云并播放音乐" -> launch_app + gui_task(depends_on_prev=True)
    offline_splitter = IntentSplitter(None)
    seq_specs = await offline_splitter.split("打开网易云并播放音乐")
    assert len(seq_specs) == 2 and seq_specs[0].intent == "launch_app" and seq_specs[1].depends_on_prev is True

    # 3-Domain split + same-domain Edge aggregation + cross-domain sequential dependency (NOT swallowed by complex_job!)
    from deskpilot.scheduler import _is_complex_cross_app_job
    tri_cmd = "我要调整电脑音量到15然后去网页看视频并且要把视频下载到本地最后上传给Antigravity新对话"
    assert not _is_complex_cross_app_job(tri_cmd), "3-domain volume+video+Antigravity MUST NOT be swallowed as complex_job!"
    tri_specs = await offline_splitter.split(tri_cmd)
    assert len(tri_specs) == 3, f"Expected 3 merged domain events [system, web, software], got {tri_specs}"
    assert tri_specs[0].domain == "system" and tri_specs[0].intent == "system_task"
    assert tri_specs[1].domain == "web" and tri_specs[1].intent == "web_task" and tri_specs[1].target == "Microsoft Edge"
    assert "视频" in tri_specs[1].raw_text and "下载" in tri_specs[1].raw_text
    assert tri_specs[2].domain == "software" and tri_specs[2].intent == "antigravity" and tri_specs[2].depends_on_prev is True

    # Heuristic cross-turn restore cue ("调回来" / "恢复刚才的设置") -> system_task
    restore_specs = await offline_splitter.split("调回来")
    assert len(restore_specs) == 1 and restore_specs[0].domain == "system" and restore_specs[0].intent == "system_task"

    multi = await splitter.split("帮我先启动星铁更新，顺便给微信里的张三发句晚上开黑")
    assert len(multi) == 2 and {m.intent for m in multi} == {"launch_app", "send_im"}

    print(
        "[Gate 1] Feishu post & DeepSeek V4/V4.1: post_text+img_dl=True, "
        "v4_pro_sanitized=True, flash_thinking_disabled=True, vision_resize=2560x1600->1280x800, "
        "splitter(0_tok=3/3, complex_job_unified=True, 3domain_queue=True, seq_dep=True) -> PASS"
    )


# =============================================================================
# Gate 2: Dual-Track Concurrency Stress Test (T1 CAP_BG + T2 Red-Light + T3 Seat)
# =============================================================================

async def test_gate2_dual_track_concurrency(core: DeskCore, target_hwnd: int) -> None:
    loop = asyncio.get_running_loop()
    fake_api = MockFeishuAPI()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p3", app_secret="sec_p3", owner_open_id="ou_owner_p3")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)
    sched = ResourceLockScheduler(core, gateway=gw, max_bg_concurrency=4, seat_warn_threshold_s=3.0)

    t2_suspended = asyncio.Event()
    metrics: dict[str, float] = {}
    order_log: list[str] = []

    subtasks = [
        SubTaskSpec(task_id="T1-bg", intent="launch_app", summary="后台游戏更新监测"),
        SubTaskSpec(task_id="T2-red", intent="send_im", summary="微信红灯确认发送"),
        SubTaskSpec(task_id="T3-ui", intent="gui_task", summary="界面安全点击"),
    ]

    async def _runner(spec: SubTaskSpec, tracker: ProgressCardTracker) -> str:
        if spec.task_id == "T1-bg":
            async with sched.acquire_bg_slot(spec.task_id):
                await tracker.update(spec.task_id, icon="🎮", status="后台轮询中")
                await asyncio.sleep(0.8)
                order_log.append("T1_done")
            return "T1_ok"

        if spec.task_id == "T2-red":
            # Short slice 1: acquire seat, paste draft, release immediately
            async with sched.acquire_desktop_seat(spec.task_id, expected_hwnd=target_hwnd):
                await asyncio.sleep(0.03)
                order_log.append("T2_drafted")

            # ZERO seat lock held while waiting 1.5s for human card approval!
            await gw.send_approval_card_async(
                task_id="T2-red-card",
                action_summary="T2 模拟红灯审批挂起 1.5s",
                receive_id="ou_owner_p3",
            )
            await tracker.update(spec.task_id, icon="🔴", status="等待主人确认")
            t2_suspended.set()

            # Schedule simulated owner click after 1.5s from WS thread
            def _delayed_owner_click() -> None:
                time.sleep(1.5)
                gw.handle_card_action(_make_card_click("ou_owner_p3", "T2-red-card", "approve"))

            threading.Thread(target=_delayed_owner_click, daemon=True).start()
            dec = await gw.wait_for_approval("T2-red-card", timeout_seconds=5.0)
            assert dec.action == "approve"

            # Short slice 2: re-acquire seat and finish commit
            async with sched.acquire_desktop_seat(spec.task_id, expected_hwnd=target_hwnd):
                await asyncio.sleep(0.02)
                order_log.append("T2_committed")
            return "T2_ok"

        if spec.task_id == "T3-ui":
            # Wait until T2 has entered its 1.5s red-light suspension
            await asyncio.wait_for(t2_suspended.wait(), timeout=3.0)
            await asyncio.sleep(0.05)
            req_t0 = time.perf_counter()
            async with sched.acquire_desktop_seat(spec.task_id, expected_hwnd=target_hwnd) as seat:
                metrics["t3_wait_ms"] = (time.perf_counter() - req_t0) * 1000.0
                btn = seat.snapshot.find_by_name("安全操作", role="Button") if seat.snapshot else None
                assert btn is not None
                await asyncio.to_thread(core.click, *btn.center)
                order_log.append("T3_clicked")
            return "T3_ok"

        return "unknown"

    results, tracker = await sched.submit_batch(
        subtasks, _runner, receive_id="ou_owner_p3", min_progress_interval_s=0.4
    )

    assert results == ["T1_ok", "T2_ok", "T3_ok"]
    assert metrics["t3_wait_ms"] < 150.0, f"T3 waited {metrics['t3_wait_ms']:.1f} ms (>= 150 ms)!"
    assert order_log.index("T3_clicked") < order_log.index("T2_committed"), (
        f"T3 did NOT execute while T2 was suspended! order={order_log}"
    )
    max_hold = max(r.hold_seconds for r in sched.seat_hold_history)
    assert max_hold < 1.0, f"Seat hold exceeded 1.0s: {max_hold:.3f}s"
    assert not any(r.warned for r in sched.seat_hold_history)
    assert tracker.patch_count >= 1

    print(
        f"[Gate 2] Dual-track concurrency (T1+T2+T3): T3_seat_wait={metrics['t3_wait_ms']:.2f} ms (< 150 ms), "
        f"T3_finished_before_T2_commit=True, max_seat_hold={max_hold*1000:.1f} ms (< 1000 ms), "
        f"progress_patches={tracker.patch_count}, deadlocks=0 -> PASS"
    )


# =============================================================================
# Gate 3: Human Physical Takeover Pause & Resume Closed Loop
# =============================================================================

async def test_gate3_human_takeover_loop(core: DeskCore, target_hwnd: int) -> None:
    loop = asyncio.get_running_loop()
    fake_api = MockFeishuAPI()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p3", app_secret="sec_p3", owner_open_id="ou_owner_p3")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)

    # Proxy wrapper injecting simulated physical mouse_click takeover state
    sim_state = {"active": True, "resets": 0, "clicks_executed": 0}

    class _TakeoverProxyCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def is_human_takeover(self) -> TakeoverState:
            if sim_state["active"]:
                return TakeoverState(takeover=True, reason="mouse_click", distance_px=0.0, timestamp_ms=1)
            return TakeoverState(takeover=False, reason="", distance_px=0.0, timestamp_ms=0)

        def reset_human_takeover(self) -> None:
            sim_state["active"] = False
            sim_state["resets"] += 1
            core.reset_human_takeover()

    proxy = _TakeoverProxyCore()
    sched = ResourceLockScheduler(proxy, gateway=gw)  # type: ignore[arg-type]

    async def _worker() -> str:
        async with sched.acquire_desktop_seat("tk-task", expected_hwnd=target_hwnd):
            sim_state["clicks_executed"] += 1
            return "resumed_and_done"

    task = asyncio.create_task(_worker())

    # Wait briefly for scheduler to detect takeover, release lock, and send orange recovery card
    for _ in range(40):
        if sched.takeover_pauses >= 1 and len(fake_api.sent_messages) >= 1:
            break
        await asyncio.sleep(0.02)

    assert sched.takeover_pauses == 1
    assert not sched.is_seat_locked, "DesktopSeatLock MUST be released during takeover suspension!"
    assert sim_state["clicks_executed"] == 0, "Zero desktop clicks allowed while takeover is active!"

    card_msg = fake_api.sent_messages[-1]
    assert card_msg["msg_type"] == "interactive"
    # Extract recovery task_id from button payload
    actions_el = [e for e in card_msg["content"]["elements"] if e.get("tag") == "action"][0]
    recovery_tid = actions_el["actions"][0]["value"]["task_id"]

    # Simulate owner clicking "▶️ 我已用完，恢复自动执行" -> MUST return green ✅ approved card!
    resp = gw.handle_card_action(_make_card_click("ou_owner_p3", recovery_tid, "resume", "恢复自动执行"))
    assert resp.toast is not None and resp.toast.type == "success", f"Expected success toast, got {resp.toast}"
    assert resp.card is not None and resp.card.data["header"]["template"] == "green"
    assert "✅ 审批已处理" in resp.card.data["header"]["title"]["content"]

    # Also verify "continue" and "prefill" positive card actions produce green ✅ resolved cards
    for pos_act in ("continue", "prefill"):
        tid_pos = f"pos-card-{pos_act}"
        gw.register_approval_waiter(tid_pos, action_summary=f"测试 {pos_act}", loop=loop)
        r_pos = gw.handle_card_action(_make_card_click("ou_owner_p3", tid_pos, pos_act, f"执行 {pos_act}"))
        assert r_pos.toast is not None and r_pos.toast.type == "success"
        assert r_pos.card is not None and r_pos.card.data["header"]["template"] == "green"
        assert "✅ 审批已处理" in r_pos.card.data["header"]["title"]["content"]

    out = await asyncio.wait_for(task, timeout=3.0)
    assert out == "resumed_and_done"
    assert sim_state["resets"] == 1 and sim_state["clicks_executed"] == 1
    assert not sched.is_seat_locked

    # 3b. Idle-state handle_incoming_message auto-clears stale takeover latch + send_im param guard
    idle_api = MockFeishuAPI()
    app = DeskPilotApp(cfg)
    app.core = proxy  # type: ignore[assignment]
    app.gateway = FeishuGateway(cfg, main_loop=loop, api_client=idle_api)
    app.scheduler = ResourceLockScheduler(proxy, gateway=app.gateway)  # type: ignore[arg-type]

    captured_send_calls: list[dict[str, Any]] = []

    async def _fake_send_message(task_id: str, **kwargs: Any) -> IMSendResult:
        captured_send_calls.append(kwargs)
        return IMSendResult(
            ok=False,
            status="window_not_found",
            recipient=str(kwargs.get("recipient", "")),
            app_name=str(kwargs.get("app_name", "微信")),
            reason="未找到或未能唤醒微信主窗口",
        )

    app.im_messenger.send_message = _fake_send_message  # type: ignore[method-assign]

    async def _fake_misaligned_split(text: str, *, image_bytes: bytes | None = None) -> list[SubTaskSpec]:
        # Deliberately simulate LLM putting recipient in `target` and omitting `app`/`recipient` in params
        return [
            SubTaskSpec(
                task_id="im-misaligned-1",
                intent="send_im",
                summary="微信给小高同学发消息",
                target="小高同学",
                params={"content": "我是严总的助手DeskPilot"},
                raw_text=text,
            )
        ]

    app.splitter.split = _fake_misaligned_split  # type: ignore[method-assign]

    # Simulate stale mouse move while computer was idle before mobile Feishu command arrived
    sim_state["active"] = True
    resets_before = sim_state["resets"]
    await app.handle_incoming_message(
        IncomingMessage(
            message_id="om_idle_1",
            chat_id="oc_1",
            sender_open_id="ou_owner_p3",
            msg_type="text",
            text="在电脑的微信里给小高同学发消息：我是严总的助手DeskPilot",
        )
    )
    assert sim_state["resets"] == resets_before + 1 and not sim_state["active"], (
        "Idle handle_incoming_message MUST auto-reset stale takeover latch!"
    )
    assert len(captured_send_calls) == 1
    assert captured_send_calls[0]["app_name"] == "微信"
    assert captured_send_calls[0]["recipient"] == "小高同学"
    assert captured_send_calls[0]["text"] == "我是严总的助手DeskPilot"
    # Verify Feishu text explanation was pushed on res.ok == False
    assert any(
        m["msg_type"] == "text" and "微信消息未发出" in str(m["content"])
        for m in idle_api.sent_messages
    ), f"Expected failure reason text on Feishu, got {idle_api.sent_messages}"
    # Verify progress card marked ⚠️ 未完成 instead of false ✅ 已完成!
    assert len(idle_api.patched_messages) >= 1
    last_patch_str = json.dumps(idle_api.patched_messages[-1]["content"], ensure_ascii=False)
    assert "⚠️" in last_patch_str and "未完成" in last_patch_str and "已完成" not in last_patch_str, (
        f"Progress card falsely showed 已完成 on ok=False! card={last_patch_str}"
    )

    # 3c. Verify submit_batch status mapping for cancelled & human_handoff non-ok results
    batch_api = MockFeishuAPI()
    batch_gw = FeishuGateway(cfg, main_loop=loop, api_client=batch_api)
    batch_sched = ResourceLockScheduler(core, gateway=batch_gw)
    batch_specs = [
        SubTaskSpec(task_id="b-cancel", intent="send_im", summary="取消项"),
        SubTaskSpec(task_id="b-handoff", intent="send_im", summary="门禁项"),
        SubTaskSpec(task_id="b-fail", intent="send_im", summary="失败项"),
    ]

    async def _batch_runner(spec: SubTaskSpec, _tr: ProgressCardTracker) -> IMSendResult:
        if spec.task_id == "b-cancel":
            return IMSendResult(ok=False, status="cancelled", recipient="A", app_name="微信", reason="主人取消")
        if spec.task_id == "b-handoff":
            return IMSendResult(ok=False, status="human_handoff", recipient="B", app_name="微信", reason="扫码登录")
        return IMSendResult(ok=False, status="window_not_found", recipient="C", app_name="微信", reason="窗口缺失")

    await batch_sched.submit_batch(batch_specs, _batch_runner, receive_id="ou_owner_p3", min_progress_interval_s=0.0)
    final_batch_str = json.dumps(batch_api.patched_messages[-1]["content"], ensure_ascii=False)
    assert "⏹️" in final_batch_str and "已取消" in final_batch_str
    assert "⏸️" in final_batch_str and "待人工处理" in final_batch_str
    assert "⚠️" in final_batch_str and "未完成" in final_batch_str
    assert "已完成" not in final_batch_str

    # 3d. Verify submit_batch sequential dependency (`depends_on_prev`):
    #     Case 1: predecessor fails -> dependent task is skipped (`⏭️ 已跳过`) without running!
    #     Case 2: predecessor succeeds -> dependent task starts strictly AFTER predecessor completes!
    dep_api = MockFeishuAPI()
    dep_gw = FeishuGateway(cfg, main_loop=loop, api_client=dep_api)
    dep_sched = ResourceLockScheduler(core, gateway=dep_gw)
    dep_ran: list[str] = []

    dep_fail_specs = [
        SubTaskSpec(task_id="d1-launch", intent="launch_app", summary="打开网易云"),
        SubTaskSpec(task_id="d2-play", intent="gui_task", summary="播放音乐", depends_on_prev=True),
    ]

    async def _dep_fail_runner(spec: SubTaskSpec, _tr: ProgressCardTracker) -> Any:
        dep_ran.append(spec.task_id)
        return SimpleNamespace(ok=False, status="not_found", detail="未找到应用")

    dep_res_fail, _ = await dep_sched.submit_batch(
        dep_fail_specs, _dep_fail_runner, receive_id="ou_owner_p3", min_progress_interval_s=0.0
    )
    assert dep_ran == ["d1-launch"], f"Dependent task must be skipped on predecessor failure! ran={dep_ran}"
    assert dep_res_fail[1].status == "skipped"
    dep_patch_str = json.dumps(dep_api.patched_messages[-1]["content"], ensure_ascii=False)
    assert "⏭️" in dep_patch_str and "前置应用未就绪，已跳过" in dep_patch_str

    dep_order: list[str] = []

    async def _dep_ok_runner(spec: SubTaskSpec, _tr: ProgressCardTracker) -> Any:
        dep_order.append(f"start:{spec.task_id}")
        if spec.task_id == "d1-launch":
            await asyncio.sleep(0.06)
        dep_order.append(f"end:{spec.task_id}")
        return SimpleNamespace(ok=True, status="ready")

    await dep_sched.submit_batch(
        dep_fail_specs, _dep_ok_runner, receive_id="ou_owner_p3", min_progress_interval_s=0.0
    )
    assert dep_order == ["start:d1-launch", "end:d1-launch", "start:d2-play", "end:d2-play"]

    print(
        "[Gate 3] Human physical takeover & card status: lock_released=True, resume_card=green_✅, "
        "idle_takeover_auto_reset=True, non_ok_progress_card(⚠️/⏹️/⏸️)=True, depends_on_prev(skip+seq)=True -> PASS"
    )


# =============================================================================
# Gate 4: Guardrails (RED_LIGHT + HUMAN_HANDOFF_GATE) & WeChat Anti-Misdelivery
# =============================================================================

async def test_gate4_guardrails_and_misdelivery(
    core: DeskCore,
    target_hwnd: int,
    edit_hwnd: int,
    log_hwnd: int,
    wx4_hwnd: int,
) -> None:
    # 4a. RED_LIGHT 100% classification coverage
    red_cases = [
        ({"type": "click"}, UIElement(1, "Button", "发送", "", (0, 0, 50, 30)), False, ""),
        ({"type": "click"}, UIElement(2, "Button", "提交作业", "", (0, 0, 50, 30)), False, ""),
        ({"type": "click"}, UIElement(3, "Button", "Delete File", "", (0, 0, 50, 30)), False, ""),
        ({"type": "click"}, UIElement(4, "Button", "确认付款", "", (0, 0, 50, 30)), False, ""),
        ({"type": "key", "key": "enter"}, None, True, ""),
        ({"type": "hotkey", "keys": ["ctrl", "enter"]}, None, True, ""),
        ({"type": "shell", "command": "rm -rf /important"}, None, False, ""),
    ]
    for act, el, in_chat, intent in red_cases:
        v = evaluate_action(act, target_element=el, in_chat_or_form_input=in_chat, action_intent=intent)
        assert v.level == RiskLevel.RED_LIGHT, f"Expected RED_LIGHT for {act}/{el}, got {v}"

    # Verify green-light actions pass cleanly
    green_v = evaluate_action(
        {"type": "click", "target_name": "开始游戏"},
        target_element=UIElement(5, "Button", "开始游戏", "", (0, 0, 80, 30)),
    )
    assert green_v.level == RiskLevel.GREEN_LIGHT

    # 4b. HUMAN_HANDOFF_GATE 100% hard-stop vs passwordless one-click entry dual assertion
    from deskpilot.guardrails import find_passwordless_entry_button

    for title, els in (
        ("微信", [UIElement(1, "Button", "进入微信", "", (0, 0, 120, 36))]),
        ("QQ", [UIElement(2, "Button", "快速登录", "", (0, 0, 120, 36))]),
    ):
        assert detect_human_handoff_gate(window_title=title, elements=els) is None, (
            f"Passwordless one-click entry MUST NOT trigger hard handoff: {title}/{els}"
        )
        btn_pl = find_passwordless_entry_button(els, window_title=title)
        assert btn_pl is not None and btn_pl.id == els[0].id

    handoff_cases = [
        ("安全验证 - 请拖动滑块验证", []),
        ("微信", [UIElement(1, "Text", "请使用手机扫码登录", "", (0, 0, 100, 20))]),
        ("微信", [UIElement(1, "Button", "登录新账号", "", (0, 0, 100, 20))]),
        ("微信", [UIElement(1, "Text", "请在手机上确认", "", (0, 0, 140, 24))]),
        ("登录", [UIElement(1, "Edit", "请输入密码", "", (0, 0, 180, 30)), UIElement(2, "Button", "快速登录", "", (0, 40, 120, 70))]),
        ("学习通 - 闭卷考试（监考模式已开启）", []),
        ("Verify Human - Cloudflare Turnstile CAPTCHA", []),
    ]
    for title, els in handoff_cases:
        hv = detect_human_handoff_gate(window_title=title, elements=els)
        assert hv is not None and hv.level == RiskLevel.HUMAN_HANDOFF_GATE, f"Missed handoff for {title}"
        assert find_passwordless_entry_button(els, window_title=title) is None

    # 4c. Cross-process WeChat Anti-Misdelivery Guard (Mid-approval chat switch: 张三 -> 项目大群)
    loop = asyncio.get_running_loop()
    fake_api = MockFeishuAPI()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p3", app_secret="sec_p3", owner_open_id="ou_owner_p3")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)
    sched = ResourceLockScheduler(core, gateway=gw)
    im = IMMessenger(core, sched, gw)

    sentinel = "P3_CLIPBOARD_SENTINEL_中文不变_2026"
    _clipboard_set_text(sentinel)

    _post_win_msg(target_hwnd, WM_P3_SET_TITLE_ZHANGSAN)
    await asyncio.sleep(0.08)

    # Case 1: Mid-approval chat drift -> MUST ABORT WITH ZERO SEND CLICKS!
    send_task_drift = asyncio.create_task(
        im.send_message(
            "drift-1",
            app_name="微信",
            recipient="张三",
            text="私密消息：千万别发到大群！",
            target_hwnd=target_hwnd,
        )
    )
    for _ in range(50):
        if len(fake_api.sent_messages) >= 1:
            break
        await asyncio.sleep(0.03)
    assert len(fake_api.sent_messages) == 1
    assert len(fake_api.image_uploads) == 1  # red-box preview JPEG uploaded!

    # Switch target window title to "微信 - 项目大群" WHILE waiting for approval!
    _post_win_msg(target_hwnd, WM_P3_SET_TITLE_GROUP)
    await asyncio.sleep(0.08)

    # Owner clicks approve on stale card -> verify_before_commit MUST block!
    gw.handle_card_action(_make_card_click("ou_owner_p3", "im-send-drift-1", "approve"))
    res_drift = await asyncio.wait_for(send_task_drift, timeout=5.0)
    assert not res_drift.ok and res_drift.status == "aborted_misdelivery_guard"
    assert "项目大群" in res_drift.reason
    assert "SEND=0;" in _read_remote_text(log_hwnd), f"Send button was clicked despite drift! {_read_remote_text(log_hwnd)}"
    assert any("防错发串台拦截" in str(m["content"]) for m in fake_api.sent_messages)

    # Case 2: Chat title stays "微信 - 张三" -> MUST SUCCEED & CLICK SEND ONCE!
    _post_win_msg(target_hwnd, WM_P3_SET_TITLE_ZHANGSAN)
    await asyncio.sleep(0.08)
    prev_sent_count = len(fake_api.sent_messages)

    send_task_ok = asyncio.create_task(
        im.send_message(
            "ok-2",
            app_name="微信",
            recipient="张三",
            text="晚上 8 点准时开黑！",
            target_hwnd=target_hwnd,
        )
    )
    for _ in range(50):
        if len(fake_api.sent_messages) > prev_sent_count:
            break
        await asyncio.sleep(0.03)
    gw.handle_card_action(_make_card_click("ou_owner_p3", "im-send-ok-2", "approve"))
    res_ok = await asyncio.wait_for(send_task_ok, timeout=5.0)
    await asyncio.sleep(0.08)

    assert res_ok.ok and res_ok.status == "sent"
    assert _read_remote_text(edit_hwnd) == "晚上 8 点准时开黑！"
    assert "SEND=1;" in _read_remote_text(log_hwnd)
    assert _clipboard_get_text() == sentinel

    # Case 3: WeChat 4.x zero-UIA-control self-drawn target window:
    # Ctrl+F -> paste recipient -> Enter -> click safe input -> paste draft -> red-box approval -> Alt+S + receipt
    wx4_events: list[tuple[str, Any]] = []

    class _Wx4RecordingCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def hotkey(self, keys: list[str]) -> None:
            wx4_events.append(("hotkey", [k.lower() for k in keys]))

        def key(self, key_name: str, *, allow_esc: bool = False) -> None:
            wx4_events.append(("key", key_name.lower()))

        def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
            wx4_events.append(("paste", text))

        def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
            wx4_events.append(("click", (x, y)))
            core.click(x, y, button)

    wx4_core = _Wx4RecordingCore()
    wx4_sched = ResourceLockScheduler(wx4_core, gateway=gw)  # type: ignore[arg-type]
    wx4_im = IMMessenger(wx4_core, wx4_sched, gw)  # type: ignore[arg-type]

    wx4_snap = core.uia_snapshot(wx4_hwnd, 80)
    assert wx4_snap.window_title == "微信"
    prev_msgs = len(fake_api.sent_messages)
    prev_imgs = len(fake_api.image_uploads)

    wx4_task = asyncio.create_task(
        wx4_im.send_message(
            "wx4-1",
            app_name="微信",
            recipient="小高同学",
            text="我是严总的助手DeskPilot",
            target_hwnd=wx4_hwnd,
        )
    )
    for _ in range(100):
        if len(fake_api.sent_messages) > prev_msgs:
            break
        await asyncio.sleep(0.05)

    assert len(fake_api.sent_messages) == prev_msgs + 1
    assert len(fake_api.image_uploads) == prev_imgs + 1
    assert fake_api.image_uploads[-1][:2] == b"\xff\xd8"  # valid red-box preview JPEG
    wx4_card_str = json.dumps(fake_api.sent_messages[-1]["content"], ensure_ascii=False)
    assert "自绘/快捷键确认模式" in wx4_card_str and "小高同学" in wx4_card_str and "肉眼核对" in wx4_card_str
    # STRICTLY ZERO Alt+S before owner clicks approve!
    assert ("hotkey", ["alt", "s"]) not in wx4_events, f"Alt+S fired before approval! {wx4_events}"
    assert ("hotkey", ["ctrl", "f"]) in wx4_events
    assert ("paste", "小高同学") in wx4_events
    assert ("key", "enter") in wx4_events
    assert ("paste", "我是严总的助手DeskPilot") in wx4_events
    assert not wx4_sched.is_seat_locked, "DesktopSeatLock MUST be released while awaiting WeChat 4.x approval!"

    # Owner approves -> verify_before_commit_async -> focus -> click safe input -> Alt+S -> receipt JPEG
    gw.handle_card_action(_make_card_click("ou_owner_p3", "im-send-wx4-1", "approve"))
    res_wx4 = await asyncio.wait_for(wx4_task, timeout=5.0)
    assert res_wx4.ok and res_wx4.status == "sent"
    assert res_wx4.receipt_jpeg[:2] == b"\xff\xd8" and len(res_wx4.receipt_jpeg) > 500
    assert wx4_events[-1] == ("hotkey", ["alt", "s"]), f"Expected final Alt+S hotkey, got {wx4_events}"
    assert wx4_events[-2][0] == "click"

    # Case 4: Anti-multi-instance wake + WeChat 4.2 Qt6 partial-UIA hybrid closed loop:
    # (a) Minimized taskbar WeChat window is matched & restored in-place with ZERO _launch_fn calls
    # (b) Running tray-hidden Weixin.exe wakes ONLY via Ctrl+Alt+W with ZERO _launch_fn calls
    # (c) WeChat 4.2 window exposing unrelated Text nodes (target_hwnd=0) runs Ctrl+F -> Enter -> draft -> redbox -> Alt+S
    launch_calls: list[str] = []
    tray_events: list[tuple[str, Any]] = []
    tray_state = {"woken": False}

    class _MinAndTrayProxyCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def list_windows(self) -> list[WindowEntry]:
            if tray_state["woken"]:
                return [
                    WindowEntry(hwnd=wx4_hwnd, title="微信", pid=0, rect=(180, 140, 940, 660), minimized=False, foreground=True)
                ]
            return []

        def hotkey(self, keys: list[str]) -> None:
            tray_events.append(("hotkey", [k.lower() for k in keys]))
            if [k.lower() for k in keys] == ["ctrl", "alt", "w"]:
                tray_state["woken"] = True

        def key(self, key_name: str, *, allow_esc: bool = False) -> None:
            tray_events.append(("key", key_name.lower()))

        def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
            tray_events.append(("paste", text))

        def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
            tray_events.append(("click", (x, y)))
            core.click(x, y, button)

        def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> bool:
            tray_events.append(("focus", (hwnd_arg, wait_settled_ms)))
            return core.focus_window(hwnd_arg, wait_settled_ms)

        def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 80) -> UIASnapshot:
            # Simulate WeChat 4.2 Qt6 exposing unrelated sidebar Text/Button nodes (no search box, no send button)
            base = core.uia_snapshot(hwnd_arg, max_elements)
            return UIASnapshot(
                window_title="微信",
                hwnd=base.hwnd,
                rect=base.rect,
                elapsed_ms=base.elapsed_ms,
                elements=[
                    UIElement(id=1, role="Text", name="文件传输助手", value="", rect=(200, 180, 320, 210)),
                    UIElement(id=2, role="Button", name="通讯录", value="", rect=(190, 240, 230, 280)),
                ],
            )

    mt_core = _MinAndTrayProxyCore()
    mt_sched = ResourceLockScheduler(mt_core, gateway=gw)  # type: ignore[arg-type]
    mt_im = IMMessenger(mt_core, mt_sched, gw, launch_fn=launch_calls.append)  # type: ignore[arg-type]
    mt_im._discover_running_im_exe = lambda _app: r"D:\Apps\Weixin\Weixin.exe"  # type: ignore[method-assign]

    # 4(a): Minimized taskbar WeChat window beats login popup and is restored directly (ZERO launch_fn calls!)
    min_windows = [
        WindowEntry(hwnd=1111, title="微信 - 登录新账号", pid=0, rect=(100, 100, 500, 520), minimized=False, foreground=False),
        WindowEntry(hwnd=wx4_hwnd, title="微信", pid=0, rect=(0, 0, 0, 0), minimized=True, foreground=False),
    ]
    picked_min = mt_im._find_im_window(min_windows, "微信")
    assert picked_min is not None and picked_min.hwnd == wx4_hwnd and picked_min.minimized is True

    mt_core_min_list = mt_core.list_windows
    mt_core.list_windows = lambda: min_windows  # type: ignore[method-assign]
    found_min, wake_err_min = await mt_im._find_or_wake_im_window("min-check", "微信")
    assert found_min is not None and found_min.hwnd == wx4_hwnd and wake_err_min == ""
    assert launch_calls == [], f"Minimized WeChat MUST NOT invoke _launch_fn! calls={launch_calls}"
    mt_core.list_windows = mt_core_min_list  # type: ignore[method-assign]

    # 4(b) & 4(c): Tray-hidden running Weixin.exe -> Ctrl+Alt+W only (ZERO _launch_fn) ->
    # Qt6 partial-UIA WeChat 4.2 hybrid Ctrl+F -> Enter -> draft -> red-box -> Alt+S + receipt!
    prev_msgs2 = len(fake_api.sent_messages)
    qt6_task = asyncio.create_task(
        mt_im.send_message(
            "wx4-qt6-1",
            app_name="微信",
            recipient="小高同学",
            text="我是严总的助手DeskPilot",
            target_hwnd=0,
        )
    )
    for _ in range(120):
        if len(fake_api.sent_messages) > prev_msgs2:
            break
        await asyncio.sleep(0.05)

    assert launch_calls == [], f"Tray-running Weixin.exe MUST NOT call _launch_fn! calls={launch_calls}"
    assert ("hotkey", ["ctrl", "alt", "w"]) in tray_events
    assert ("hotkey", ["ctrl", "f"]) in tray_events
    assert ("paste", "小高同学") in tray_events
    assert ("key", "enter") in tray_events
    assert ("paste", "我是严总的助手DeskPilot") in tray_events
    assert ("hotkey", ["alt", "s"]) not in tray_events

    gw.handle_card_action(_make_card_click("ou_owner_p3", "im-send-wx4-qt6-1", "approve"))
    res_qt6 = await asyncio.wait_for(qt6_task, timeout=5.0)
    assert res_qt6.ok and res_qt6.status == "sent"
    assert res_qt6.receipt_jpeg[:2] == b"\xff\xd8" and len(res_qt6.receipt_jpeg) > 500
    assert tray_events[-1] == ("hotkey", ["alt", "s"])
    assert launch_calls == []

    # Verify declarative multi-IM profile registry (WeChat / QQ / Feishu)
    p_wx = resolve_im_profile("微信")
    p_qq = resolve_im_profile("QQ")
    p_fs = resolve_im_profile("飞书")
    assert p_wx.multi_instance_on_relaunch is True and p_wx.wake_hotkey == ("ctrl", "alt", "w")
    assert p_qq.multi_instance_on_relaunch is False and p_qq.wake_hotkey == ("ctrl", "alt", "z")
    assert p_fs.search_hotkey == ("ctrl", "k") and p_fs.send_hotkey == ("enter",)
    assert "微信" in IM_APP_PROFILES and "qq" in IM_APP_PROFILES and "飞书" in IM_APP_PROFILES

    # 4d. SystemDomainExecutor PowerShell primitive guardrails + real Chinese UTF-8 encoding check:
    #     - Real PowerShell Chinese UTF-8 output has zero \ufffd replacement chars
    #     - Safe WMI brightness command passes GREEN_LIGHT silently (0 Feishu cards)
    #     - High-risk Restart-Computer & Remove-Item -Recurse -Force are 100% intercepted by RED_LIGHT card!
    from deskpilot.domain_executors import SystemDomainExecutor, _default_run_powershell
    from deskpilot.stage_runner import StageRunner

    ps_rc, ps_out, ps_err = _default_run_powershell("Write-Output '亮度50%正常'", 10.0)
    assert ps_rc == 0 and "\ufffd" not in ps_out and ps_out == "亮度50%正常", (
        f"PowerShell UTF-8 Chinese output garbled: rc={ps_rc}, out={ps_out!r}, err={ps_err!r}"
    )

    ps_executed: list[str] = []

    def _mock_ps_runner(cmd: str, _timeout: float) -> tuple[int, str, str]:
        ps_executed.append(cmd)
        return (0, "OK", "")

    sys_runner_stage = StageRunner(core, sched, None, gateway=gw)
    wmi_cmd = "(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1, 50)"

    async def _plan_safe(_goal: str, hist: list[dict[str, str]]) -> dict[str, Any]:
        if not hist:
            return {"done": False, "primitive": "powershell", "command": wmi_cmd, "summary": "调亮度到50%"}
        return {"done": True, "summary": "亮度已调整为50%"}

    sys_exec_safe = SystemDomainExecutor(
        core, sched, None, sys_runner_stage, gateway=gw, planner_fn=_plan_safe, ps_runner_fn=_mock_ps_runner
    )
    cards_before_wmi = len(fake_api.sent_messages)
    r_wmi = await sys_exec_safe.execute("sys-wmi-1", "把屏幕亮度调到50", receive_id="ou_owner_p3")
    assert r_wmi.ok and ps_executed == [wmi_cmd]
    assert len(fake_api.sent_messages) == cards_before_wmi, "Safe WMI brightness command should run silently without red card!"

    planner_calls: list[dict[str, Any]] = []

    async def _planner_response(**kwargs):
        planner_calls.append(kwargs)
        content = '{"primitive":' if len(planner_calls) == 1 else '{"primitive":"set_volume","level":16}'
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    completions = SimpleNamespace(create=_planner_response)
    retry_llm = SimpleNamespace(
        config=SimpleNamespace(chat_model="deepseek-flash"),
        _get_client=lambda: SimpleNamespace(chat=SimpleNamespace(completions=completions)),
    )
    retry_system = SystemDomainExecutor(core, sched, retry_llm, sys_runner_stage)
    recovered_plan = await retry_system._plan_next_primitive("调回来", [], upstream_context="volume: 16% -> 28%")
    assert recovered_plan == {"primitive": "set_volume", "level": 16}
    assert [call["max_tokens"] for call in planner_calls] == [512, 2048]
    assert all("volume: 16% -> 28%" in call["messages"][-1]["content"] for call in planner_calls)

    class _ShellWindowCore:
        title = "DeskPilot Shell Test"
        pid = 1234
        foreground = True

        def reset_human_takeover(self):
            pass

        def is_human_takeover(self):
            return SimpleNamespace(takeover=False)

        def list_windows(self):
            return [WindowEntry(target_hwnd, self.title, self.pid, (0, 0, 800, 600), False, self.foreground)]

        def focus_window(self, *args):
            pass

        def uia_snapshot(self, *args):
            return UIASnapshot(self.title, target_hwnd, (0, 0, 800, 600), 0.0)

        def capture_screen(self, *args):
            return SimpleNamespace(data=b"")

    for entry in ("stage", "system"):
        for case in ("approve", "reject", "timeout", "command_drift", "context_drift", "target_drift", "wrong_id"):
            ps_executed.clear()
            shell_core = _ShellWindowCore()
            shell_sched = ResourceLockScheduler(shell_core)
            danger_cmd = r"Remove-Item -Recurse -Force C:\temp\demo"
            goal = "高危命令测试"
            action = {"type": "shell", "command": danger_cmd, "intent": "清除测试目录"}
            plan = {"primitive": "powershell", "command": danger_cmd, "summary": "清除测试目录"}
            card_ids = []

            async def _card(*, task_id, action_summary, **kwargs):
                assert not shell_sched.is_seat_locked
                fields = json.loads(action_summary.split("```json\n")[1].split("\n```")[0])
                assert fields["命令"] == danger_cmd and fields["任务"] == goal
                assert fields["动作说明"] == "清除测试目录"
                if entry == "stage":
                    assert fields["HWND"] == target_hwnd and fields["PID"] == shell_core.pid
                    assert fields["窗口标题"] == shell_core.title
                else:
                    assert "HWND" not in fields
                card_ids.append(task_id)

            async def _approval(task_id, timeout_seconds):
                assert task_id == card_ids[0] and timeout_seconds == 0.25
                assert not shell_sched.is_seat_locked and not ps_executed
                async with shell_sched.acquire_desktop_seat("other-task-during-approval"):
                    assert shell_sched.is_seat_locked
                if case == "timeout":
                    raise asyncio.TimeoutError
                if case == "command_drift":
                    (action if entry == "stage" else plan)["command"] = "Restart-Computer -Force"
                if case == "context_drift":
                    (action if entry == "stage" else plan)["intent" if entry == "stage" else "summary"] = "任务已改变"
                if case == "target_drift":
                    if entry == "stage":
                        shell_core.pid += 1
                    else:
                        plan["primitive"] = "open_ms_settings"
                return SimpleNamespace(
                    task_id="stale-card" if case == "wrong_id" else task_id,
                    action="cancel" if case == "reject" else "approve",
                )

            async def _shell_step(*args, **kwargs):
                return SimpleNamespace(done=bool(ps_executed), action=action, thought="模拟任务")

            async def _shell_plan(_goal, history):
                return plan if not history else {"done": True, "summary": "模拟任务已完成"}

            shell_gateway = SimpleNamespace(send_approval_card_async=_card, wait_for_approval=_approval)
            shell_stage = StageRunner(
                shell_core, shell_sched, SimpleNamespace(step_action=_shell_step),
                gateway=shell_gateway, ps_runner_fn=_mock_ps_runner, max_steps=2,
            )
            if entry == "stage":
                result = await shell_stage.run_stage(
                    "stage-approved-shell", stage_goal=goal, target_hwnd=target_hwnd,
                    stop_on_red_light=False, shell_approval_timeout_s=0.25,
                )
            else:
                shell_system = SystemDomainExecutor(
                    shell_core, shell_sched, None, shell_stage,
                    gateway=shell_gateway, planner_fn=_shell_plan, ps_runner_fn=_mock_ps_runner,
                )
                result = await shell_system.execute("system-approved-shell", goal, approval_timeout_s=0.25)
            assert len(card_ids) == 1
            if case == "approve":
                assert result.ok and ps_executed == [danger_cmd], (entry, case, result)
            else:
                assert not result.ok and result.status == "cancelled" and not ps_executed, (entry, case, result)

    print(
        "[Gate 4] Guardrails & IM anti-misdelivery: red_light=7/7 (100%), handoff_gate=6/6 (100%), "
        "chat_drift_blocked(张三->项目大群, clicks=0)=True, intact_send_verified(clicks=1)=True, "
        "im_profiles+wechat4_hybrid+tray_no_reexec=True, red_shell_approval_matrix=14/14 -> PASS"
    )


# =============================================================================
# Gate 5: Three Adapters Sandbox Integration + `main --check` + 0 MB GPU VRAM
# =============================================================================

async def test_gate5_adapters_and_vram(
    core: DeskCore,
    target_hwnd: int,
    edit_hwnd: int,
    log_hwnd: int,
) -> None:
    loop = asyncio.get_running_loop()
    fake_api = MockFeishuAPI()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p3", app_secret="sec_p3", owner_open_id="ou_owner_p3")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)
    sched = ResourceLockScheduler(core, gateway=gw)

    # 5a. AppLauncher: Steam ACF + Shortcut discovery + short-slice click "开始游戏" + CAP_BG window watch
    with tempfile.TemporaryDirectory(prefix="deskpilot_catalog_") as td:
        steamapps = Path(td) / "steamapps"
        steamapps.mkdir()
        (steamapps / "appmanifest_999999.acf").write_text(
            '"AppState"\n{\n  "appid" "999999"\n  "name" "StarRail Demo"\n}\n',
            encoding="utf-8",
        )
        shortcuts = Path(td) / "shortcuts"
        shortcuts.mkdir()
        (shortcuts / "HoYoPlay.lnk").write_bytes(b"mock-lnk")

        catalog = AppCatalog(
            custom_aliases={"崩铁测试": "StarRail Demo"},
            extra_shortcut_dirs=[shortcuts],
            extra_steamapps_dirs=[steamapps],
        )
        resolved = catalog.resolve("崩铁测试")
        assert resolved is not None and resolved.target == "steam://rungameid/999999"

        launched_uris: list[str] = []
        _post_win_msg(target_hwnd, WM_P3_SET_TITLE_LAUNCHER)
        await asyncio.sleep(0.08)

        launcher = AppLauncher(
            core, sched, gateway=gw, catalog=catalog, start_fn=launched_uris.append
        )
        launch_res = await launcher.launch_and_watch(
            "launch-starrail",
            "崩铁测试",
            launcher_window_substr="米哈游启动器",
            ready_window_substr="游戏主界面",
            ready_timeout_s=5.0,
            poll_interval_s=0.05,
        )
        assert launch_res.ok and launch_res.status == "ready"
        assert launch_res.activation_tier == "tier2_direct", f"Expected tier2_direct, got {launch_res}"
        assert launched_uris == ["steam://rungameid/999999"]
        assert launch_res.clicked_launcher_button == "开始游戏"
        assert launch_res.screenshot_sent and len(fake_api.image_uploads) >= 1
        assert "PLAY=1;" in _read_remote_text(log_hwnd)

        # 5a-2. Tier 1A anti-multi-instance: already-minimized target window restored in-place (0 start_fn, 0 Win+S!)
        min_start_calls: list[str] = []
        min_focus_calls: list[tuple[int, int]] = []
        min_hotkeys: list[list[str]] = []

        class _MinAppCore:
            def __getattr__(self, name: str) -> Any:
                return getattr(core, name)

            def list_windows(self) -> list[WindowEntry]:
                return [
                    WindowEntry(hwnd=9001, title="文件资源管理器", pid=1, rect=(0, 0, 800, 600), minimized=False, foreground=True),
                    WindowEntry(hwnd=target_hwnd, title="无标题 - 记事本", pid=2, rect=(0, 0, 0, 0), minimized=True, foreground=False),
                ]

            def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> bool:
                min_focus_calls.append((hwnd_arg, wait_settled_ms))
                return core.focus_window(hwnd_arg, wait_settled_ms)

            def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
                min_hotkeys.append([k.lower() for k in keys])

        min_core = _MinAppCore()
        min_sched = ResourceLockScheduler(min_core, gateway=gw)  # type: ignore[arg-type]
        min_launcher = AppLauncher(
            min_core, min_sched, gateway=gw, catalog=catalog, start_fn=min_start_calls.append, allow_start_menu_fallback=True  # type: ignore[arg-type]
        )
        res_min_app = await min_launcher.launch_and_watch("restore-notepad", "记事本")
        assert res_min_app.ok and res_min_app.status == "ready" and res_min_app.ready_hwnd == target_hwnd
        assert res_min_app.activation_tier == "tier1_taskbar"
        assert min_start_calls == [], f"Minimized running app MUST NOT re-invoke start_fn! {min_start_calls}"
        assert ["win", "s"] not in min_hotkeys, f"Tier 1A MUST NOT trigger Win+S! {min_hotkeys}"
        assert (target_hwnd, 180) in min_focus_calls, f"Expected SW_RESTORE wait_settled_ms=180, got {min_focus_calls}"

        # 5a-2b. Tier 1B tray-running WeChat -> sends Ctrl+Alt+W; if still hidden returns tray_locked (0 Tier 2/3!)
        tray_hotkeys: list[list[str]] = []
        tray_starts: list[str] = []

        class _TrayLockedCore:
            def __getattr__(self, name: str) -> Any:
                return getattr(core, name)

            def is_human_takeover(self) -> TakeoverState:
                return TakeoverState(takeover=False, reason="", distance_px=0.0, timestamp_ms=0)

            def list_windows(self) -> list[WindowEntry]:
                return [
                    WindowEntry(hwnd=9001, title="文件资源管理器", pid=1, rect=(0, 0, 800, 600), minimized=False, foreground=True),
                ]

            def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
                tray_hotkeys.append([k.lower() for k in keys])

        tray_core = _TrayLockedCore()
        tray_sched = ResourceLockScheduler(tray_core, gateway=gw)  # type: ignore[arg-type]
        tray_launcher = AppLauncher(
            tray_core, tray_sched, gateway=gw, catalog=catalog, start_fn=tray_starts.append, allow_start_menu_fallback=True  # type: ignore[arg-type]
        )
        tray_launcher._find_running_target_processes = lambda _procs: ["weixin.exe"]  # type: ignore[method-assign]
        res_tray_locked = await tray_launcher.launch_and_watch(
            "wx-tray-lock", "微信", tray_wake_timeout_s=0.15, poll_interval_s=0.05, notify_feishu=False
        )
        assert not res_tray_locked.ok and res_tray_locked.status == "tray_locked", f"Expected tray_locked, got {res_tray_locked}"
        assert ["ctrl", "alt", "w"] in tray_hotkeys
        assert ["win", "s"] not in tray_hotkeys, "tray_locked MUST NOT fall through to Tier 3 Win+S!"
        assert tray_starts == [], "tray_locked MUST NOT fall through to Tier 2 start_fn!"

        # 5a-2c. Tier 3 Start Menu single-shot fallback:
        #   (1) Local app item clicked -> captures newly opened main window (tier3_start_menu)
        #   (2) Web-only search results ("查看网页结果 / Bing") -> NEVER presses Enter, sends Esc, returns not_found
        t3_events: list[tuple[str, Any]] = []
        t3_state = {"mode": "local_app", "launched": False}

        class _Tier3StartMenuCore:
            def __getattr__(self, name: str) -> Any:
                return getattr(core, name)

            def is_human_takeover(self) -> TakeoverState:
                return TakeoverState(takeover=False, reason="", distance_px=0.0, timestamp_ms=0)

            def list_windows(self) -> list[WindowEntry]:
                base = [
                    WindowEntry(hwnd=9001, title="文件资源管理器", pid=1, rect=(0, 0, 800, 600), minimized=False, foreground=True),
                ]
                if t3_state["launched"]:
                    base.append(
                        WindowEntry(hwnd=7788, title="小众工具 Pro", pid=999, rect=(100, 100, 900, 650), minimized=False, foreground=True)
                    )
                return base

            def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> bool:
                t3_events.append(("focus", hwnd_arg))
                return True

            def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
                t3_events.append(("hotkey", [k.lower() for k in keys]))

            def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
                t3_events.append(("paste", text))

            def key(self, key_name: str, allow_esc: bool = False) -> None:
                t3_events.append(("key", (key_name.lower(), bool(allow_esc))))

            def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
                t3_events.append(("click", (int(x or 0), int(y or 0))))
                if t3_state["mode"] == "local_app":
                    t3_state["launched"] = True

            def uia_snapshot(self, target_hwnd_arg: int = 0, max_elements: int = 80) -> UIASnapshot:
                if t3_state["mode"] == "local_app":
                    return UIASnapshot(
                        window_title="搜索",
                        hwnd=0,
                        rect=(0, 0, 800, 600),
                        elapsed_ms=5.0,
                        elements=[
                            UIElement(id=1, role="ListItem", name="小众工具 - 查看网页结果", value="Bing", rect=(50, 100, 350, 140)),
                            UIElement(id=2, role="ListItem", name="小众工具 Pro 应用", value="打开", rect=(50, 160, 350, 200)),
                            UIElement(id=3, role="Button", name="更多选项", value="", rect=(400, 160, 480, 200)),
                        ],
                    )
                return UIASnapshot(
                    window_title="搜索",
                    hwnd=0,
                    rect=(0, 0, 800, 600),
                    elapsed_ms=5.0,
                    elements=[
                        UIElement(id=1, role="ListItem", name="不存在的软件 - 查看网页结果", value="Bing", rect=(50, 100, 350, 140)),
                        UIElement(id=2, role="ListItem", name="在网页中搜索 不存在的软件", value="搜索建议", rect=(50, 160, 350, 200)),
                        UIElement(id=3, role="Text", name="Bing 网页", value="", rect=(50, 220, 250, 250)),
                    ],
                )

        t3_core = _Tier3StartMenuCore()
        t3_sched = ResourceLockScheduler(t3_core, gateway=gw)  # type: ignore[arg-type]
        empty_catalog = AppCatalog()
        empty_catalog._entries = []
        t3_launcher = AppLauncher(
            t3_core, t3_sched, gateway=gw, catalog=empty_catalog, start_fn=lambda _t: None, allow_start_menu_fallback=True  # type: ignore[arg-type]
        )
        # (1) Local app item clicked -> tier3_start_menu ready!
        res_t3_ok = await t3_launcher.launch_and_watch(
            "t3-local", "小众工具", ready_timeout_s=2.0, poll_interval_s=0.05, notify_feishu=False
        )
        assert res_t3_ok.ok and res_t3_ok.status == "ready"
        assert res_t3_ok.activation_tier == "tier3_start_menu" and res_t3_ok.launched_target == "start_menu_search"
        assert res_t3_ok.ready_hwnd == 7788
        assert t3_events.count(("hotkey", ["win", "s"])) == 1
        assert ("click", (200, 180)) in t3_events
        assert ("key", ("enter", False)) not in t3_events

        # (2) Web-only results -> NEVER press Enter, press Esc once, return not_found (max 1 Win+S!)
        t3_events.clear()
        t3_state["mode"] = "web_only"
        t3_state["launched"] = False
        res_t3_web = await t3_launcher.launch_and_watch(
            "t3-web", "不存在的软件XYZ", ready_timeout_s=2.0, poll_interval_s=0.05, notify_feishu=False
        )
        assert not res_t3_web.ok and res_t3_web.status == "not_found"
        assert t3_events.count(("hotkey", ["win", "s"])) == 1, f"Tier 3 MUST execute at most once! {t3_events}"
        assert ("key", ("enter", False)) not in t3_events, f"Web-only results MUST NEVER press Enter! {t3_events}"
        assert ("key", ("esc", True)) in t3_events, f"Web-only results MUST close menu with Esc! {t3_events}"

        # 5a-3. Builtin system app catalog resolution + Antigravity %LOCALAPPDATA% path + CloudMusic process match
        np_entry = catalog.resolve("记事本")
        calc_entry = catalog.resolve("计算器")
        assert np_entry is not None and "notepad.exe" in np_entry.target.lower()
        assert calc_entry is not None and "calc.exe" in calc_entry.target.lower()

        import deskpilot.adapters.app_launcher as al_mod
        assert "antigravity.exe" in al_mod.COMMON_APP_INSTALL_PATHS
        assert "weixin.exe" in al_mod.TRAY_WAKE_PROFILES and al_mod.TRAY_WAKE_PROFILES["weixin.exe"].multi_instance_on_relaunch is True
        orig_al_proc = al_mod._get_proc_name_lower
        try:
            al_mod._get_proc_name_lower = lambda pid: "cloudmusic.exe" if pid == 7777 else ""
            song_win = WindowEntry(hwnd=target_hwnd, title="晴天 - 周杰伦", pid=7777, rect=(50, 50, 950, 700), minimized=False, foreground=False)
            hit_cm = launcher._find_existing_app_window([song_win], "网易云音乐")
            assert hit_cm is not None and hit_cm.hwnd == target_hwnd
        finally:
            al_mod._get_proc_name_lower = orig_al_proc

    # 5b. AntigravityController: Mode A (CAP_BG CLI) + Mode B (Window UIA atomic paste) + Process-first find
    agy = AntigravityController(core, sched)
    import deskpilot.adapters.antigravity_ctl as agy_mod
    orig_agy_proc = agy_mod._get_proc_name_lower
    try:
        agy_mod._get_proc_name_lower = lambda pid: "antigravity.exe" if pid == 8888 else ""
        w_agy = WindowEntry(hwnd=5555, title="deskpilot - Workspace", pid=8888, rect=(0, 0, 1280, 800), minimized=False, foreground=False)
        w_other = WindowEntry(hwnd=6666, title="Antigravity Notes - Notepad", pid=1111, rect=(0, 0, 600, 400), minimized=False, foreground=False)
        found_agy = agy.find_antigravity_window([w_other, w_agy])
        assert found_agy is not None and found_agy.hwnd == 5555
    finally:
        agy_mod._get_proc_name_lower = orig_agy_proc
    cli_res = await agy.run_cli_task(
        "agy-cli-1",
        "echo check",
        cli_command=[sys.executable, "-X", "utf8", "-B", "-s", "-E", "-c", "print('AGY_CLI_BG_OK')"],
    )
    assert cli_res.ok and cli_res.stdout == "AGY_CLI_BG_OK"

    _post_win_msg(target_hwnd, WM_P3_SET_TITLE_ANTIGRAVITY)
    await asyncio.sleep(0.08)
    win_res = await agy.send_to_window(
        "agy-win-1",
        "请分析 E:\\deskpilot 的 Phase 3 架构并输出测试报告。",
        target_hwnd=target_hwnd,
        submit_after_paste=False,
    )
    assert win_res.ok and win_res.status == "pasted"
    assert _read_remote_text(edit_hwnd) == "请分析 E:\\deskpilot 的 Phase 3 架构并输出测试报告。"

    # 5c. `python -m deskpilot.main --check` startup check
    chk = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-s", "-E", "-m", "deskpilot.main", "--check"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert chk.returncode == 0 and "[OK] Native DLL:" in chk.stdout, f"main --check failed: {chk.stdout} {chk.stderr}"

    # 5d. Zero GPU VRAM & No Torch
    assert importlib.util.find_spec("torch") is None
    vram_mb = _check_vram_mb()
    assert vram_mb == 0, f"Expected 0 MB GPU VRAM, got {vram_mb} MB!"

    print(
        f"[Gate 5] Adapters + main --check + Zero VRAM: AppLauncher(steam_acf+click+CAP_BG)=PASS, "
        f"Antigravity(cli_bg+uia_paste)=PASS, main_check_rc=0, gpu_vram={vram_mb} MB -> PASS"
    )


# =============================================================================
# Runner
# =============================================================================

async def _run_all() -> int:
    print("=" * 74)
    print("DeskPilot Phase 3: DeepSeek + Dual-Track Scheduler + Guardrails + Adapters")
    print("=" * 74)

    sandbox_fallback_added = False
    if not _probe_interactive_sendinput():
        os.environ["DESKCORE_SANDBOX_FALLBACK"] = "1"
        sandbox_fallback_added = True

    target_proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-B", "-s", "-E", str(Path(__file__).resolve()), "--target-window"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )

    try:
        assert target_proc.stdout is not None
        ready_line = target_proc.stdout.readline().strip()
        if not ready_line:
            err = target_proc.stderr.read() if target_proc.stderr else ""
            raise RuntimeError(f"Phase 3 target window failed to start: {err}")
        info = json.loads(ready_line)
        hwnd = int(info["hwnd"])
        edit_hwnd = int(info["edit"])
        log_hwnd = int(info["log"])
        wx4_hwnd = int(info["wx4_hwnd"])

        await test_gate1_post_and_deepseek()

        with DeskCore() as core:
            await test_gate2_dual_track_concurrency(core, hwnd)
            await test_gate3_human_takeover_loop(core, hwnd)
            await test_gate4_guardrails_and_misdelivery(core, hwnd, edit_hwnd, log_hwnd, wx4_hwnd)
            await test_gate5_adapters_and_vram(core, hwnd, edit_hwnd, log_hwnd)

        print("=" * 74)
        print("ALL PHASE 3 GATES PASSED (5/5)!")
        print("=" * 74)
        return 0
    finally:
        if sandbox_fallback_added:
            os.environ.pop("DESKCORE_SANDBOX_FALLBACK", None)
        try:
            if target_proc.poll() is None:
                target_proc.terminate()
                target_proc.wait(timeout=3)
        except Exception:
            target_proc.kill()


def main() -> int:
    if "--target-window" in sys.argv:
        return _run_phase3_target_window()
    return asyncio.run(_run_all())


if __name__ == "__main__":
    raise SystemExit(main())
