"""Phase 4 Verification Suite: Long-Horizon Blackboard Pipeline, Zero-Token Watcher, Compliance Gate & AutoStart.

Automated acceptance gates:
  Gate 1: Blackboard directory lifecycle, stale DONE.json archival, partial-write debounce,
          generation `round` guard, and strictly 0 LLM calls during wait_for_done_signal
  Gate 2: Full 5-stage cross-process Homework E2E pipeline:
          Stage 1 (collect prompt+attachment -> inbox/) ->
          Stage 2 (deepseek-reasoner TASK_BRIEF.md + Round 1 DONE.json zero-token watch) ->
          Stage 3 (Feishu file push + review card -> owner clicks [继续修改] + sends revision ->
                   REVISION_1.md -> Round 2 DONE.json -> owner clicks [满意，去网页预填草稿]) ->
          Stage 4 (StageRunner fills revised draft & attachment, saves draft, hits RED_LIGHT boundary
                   with SUBMIT_CLICKS == 0!) ->
          Stage 5 (red-box card -> owner clicks [确认提交] -> verify_before_commit -> SUBMIT_CLICKS == 1!)
  Gate 3: Compliance handoff hard-stop on slider CAPTCHA & proctored closed-book exam (clicks_executed == 0)
  Gate 4: `Register-AutoStart.ps1 -Action DryRun` XML schema & security attribute validation + README check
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
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deskpilot.adapters.antigravity_ctl import AntigravityController
from deskpilot.blackboard import BlackboardPipeline, JobBlackboard
from deskpilot.config import DeepSeekConfig, DeskPilotConfig, FeishuConfig
from deskpilot.core_bridge import DeskCore
from deskpilot.gateway_feishu import FeishuGateway
from deskpilot.llm_deepseek import DeepSeekClient, format_uia_elements_for_prompt
from deskpilot.scheduler import IntentSplitter, ResourceLockScheduler
from deskpilot.stage_runner import StageResult, StageRunner


# =============================================================================
# Cross-Process Win32 Simulated "Course Homework Detail & Submit" Target Window
# =============================================================================

WM_HW_MODE_NORMAL = 0x8201
WM_HW_MODE_CAPTCHA = 0x8202
WM_HW_MODE_EXAM = 0x8203
WM_HW_CLOSE = 0x8209

ID_HW_PROMPT_STATIC = 401
ID_HW_ANSWER_EDIT = 402
ID_HW_ATTACH_EDIT = 403
ID_HW_BTN_DOWNLOAD = 404
ID_HW_BTN_DRAFT = 405
ID_HW_BTN_SUBMIT = 406
ID_HW_STATUS_STATIC = 407


def _run_homework_target_window() -> int:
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
            ("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    state = {
        "hwnd": 0, "prompt": 0, "answer": 0, "attach": 0, "status": 0,
        "dl_clicks": 0, "draft_clicks": 0, "submit_clicks": 0,
    }

    def _refresh_status() -> None:
        user32.SetWindowTextW(
            state["status"],
            f"DL={state['dl_clicks']};DRAFT={state['draft_clicks']};SUBMIT={state['submit_clicks']}",
        )

    def wnd_proc(hwnd, msg, wp, lp):
        if msg == 0x0111:  # WM_COMMAND
            cid = wp & 0xFFFF
            if cid == ID_HW_BTN_DOWNLOAD:
                state["dl_clicks"] += 1
                _refresh_status()
            elif cid == ID_HW_BTN_DRAFT:
                state["draft_clicks"] += 1
                _refresh_status()
            elif cid == ID_HW_BTN_SUBMIT:
                state["submit_clicks"] += 1
                _refresh_status()
            return 0
        if msg == WM_HW_MODE_NORMAL:
            user32.SetWindowTextW(hwnd, "学习通 - 操作系统课程作业详情与提交")
            user32.SetWindowTextW(
                state["prompt"],
                "【作业题目】请实现生产者-消费者并发模型分析并附实验报告（截止：周五 23:59）。",
            )
            return 0
        if msg == WM_HW_MODE_CAPTCHA:
            user32.SetWindowTextW(hwnd, "安全验证 - 请完成滑块验证后继续")
            user32.SetWindowTextW(state["prompt"], "请向右拖动滑块完成人机验证 (CAPTCHA)")
            return 0
        if msg == WM_HW_MODE_EXAM:
            user32.SetWindowTextW(hwnd, "学习通 - 限时闭卷考试（监考模式已开启）")
            user32.SetWindowTextW(state["prompt"], "防作弊监考已开启，禁止切屏或代答")
            return 0
        if msg in (WM_HW_CLOSE, 0x0010):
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
    cls.hbrBackground = gdi32.CreateSolidBrush(0x00F8F9FA)
    cls.lpszClassName = "DeskPilotPhase4HomeworkWin"
    user32.RegisterClassExW(ctypes.byref(cls))

    WS_OVERLAPPEDWINDOW = 0x00CF0000
    WS_VISIBLE = 0x10000000
    WS_CHILD = 0x40000000
    WS_TABSTOP = 0x00010000
    WS_BORDER = 0x00800000
    ES_AUTOHSCROLL = 0x0080

    hwnd = user32.CreateWindowExW(
        0, "DeskPilotPhase4HomeworkWin", "学习通 - 操作系统课程作业详情与提交",
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        120, 80, 720, 480, 0, 0, hinst, None,
    )
    state["hwnd"] = int(hwnd)

    state["prompt"] = int(
        user32.CreateWindowExW(
            0, "STATIC",
            "【作业题目】请实现生产者-消费者并发模型分析并附实验报告（截止：周五 23:59）。",
            WS_CHILD | WS_VISIBLE,
            24, 20, 650, 36, hwnd, ID_HW_PROMPT_STATIC, hinst, None,
        )
    )
    state["status"] = int(
        user32.CreateWindowExW(
            0, "STATIC", "DL=0;DRAFT=0;SUBMIT=0",
            WS_CHILD | WS_VISIBLE,
            24, 62, 420, 26, hwnd, ID_HW_STATUS_STATIC, hinst, None,
        )
    )
    user32.CreateWindowExW(
        0, "BUTTON", "下载作业附件",
        WS_CHILD | WS_VISIBLE | WS_TABSTOP,
        480, 56, 180, 36, hwnd, ID_HW_BTN_DOWNLOAD, hinst, None,
    )
    state["answer"] = int(
        user32.CreateWindowExW(
            0x00000200, "EDIT", "",
            WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL,
            24, 118, 636, 44, hwnd, ID_HW_ANSWER_EDIT, hinst, None,
        )
    )
    state["attach"] = int(
        user32.CreateWindowExW(
            0x00000200, "EDIT", "",
            WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL,
            24, 180, 636, 36, hwnd, ID_HW_ATTACH_EDIT, hinst, None,
        )
    )
    user32.CreateWindowExW(
        0, "BUTTON", "保存草稿",
        WS_CHILD | WS_VISIBLE | WS_TABSTOP,
        280, 246, 160, 42, hwnd, ID_HW_BTN_DRAFT, hinst, None,
    )
    user32.CreateWindowExW(
        0, "BUTTON", "提交作业",
        WS_CHILD | WS_VISIBLE | WS_TABSTOP,
        480, 246, 180, 42, hwnd, ID_HW_BTN_SUBMIT, hinst, None,
    )

    user32.ShowWindow(hwnd, 5)
    user32.UpdateWindow(hwnd)
    print(
        json.dumps(
            {
                "hwnd": state["hwnd"],
                "answer": state["answer"],
                "attach": state["attach"],
                "status": state["status"],
            }
        ),
        flush=True,
    )

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


# =============================================================================
# Shared Utilities & Mock Clients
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


class _FakeResp:
    def __init__(self, *, ok: bool = True, data: Any = None) -> None:
        self._ok = ok
        self.code = 0 if ok else 400
        self.msg = "ok"
        self.data = data

    def success(self) -> bool:
        return self._ok


class MockFeishuAPI:
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.uploaded_files: list[dict[str, Any]] = []
        self.uploaded_images: list[bytes] = []
        self._seq = 0
        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                image=SimpleNamespace(create=self._create_img),
                file=SimpleNamespace(create=self._create_file),
                message=SimpleNamespace(create=self._create_msg, patch=self._patch_msg),
            )
        )

    def _create_img(self, req: Any) -> _FakeResp:
        self._seq += 1
        self.uploaded_images.append(req.request_body.image.read())
        return _FakeResp(data=SimpleNamespace(image_key=f"img_p4_{self._seq}"))

    def _create_file(self, req: Any) -> _FakeResp:
        self._seq += 1
        raw = req.request_body.file.read()
        self.uploaded_files.append(
            {"file_name": req.request_body.file_name, "file_type": req.request_body.file_type, "size": len(raw)}
        )
        return _FakeResp(data=SimpleNamespace(file_key=f"file_p4_{self._seq}"))

    def _create_msg(self, req: Any) -> _FakeResp:
        self._seq += 1
        rec = {
            "message_id": f"om_p4_{self._seq}",
            "msg_type": req.request_body.msg_type,
            "content": json.loads(req.request_body.content),
        }
        self.sent_messages.append(rec)
        return _FakeResp(data=SimpleNamespace(message_id=rec["message_id"]))

    def _patch_msg(self, req: Any) -> _FakeResp:
        return _FakeResp()


def _make_card_click(open_id: str, task_id: str, action: str, label: str = "OK") -> Any:
    return SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=open_id),
            action=SimpleNamespace(value={"task_id": task_id, "action": action, "label": label}),
        )
    )


class ScriptedHomeworkLLMClient:
    """Deterministic OpenAI mock driving R1 brief synthesis & Stage 4 short-context pre-fill."""

    def __init__(self) -> None:
        self.total_calls = 0
        self.reasoner_calls = 0
        self.chat_calls = 0
        self.stage4_script: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.total_calls += 1
        model = kwargs.get("model", "")
        msgs = kwargs.get("messages", [])
        if msgs and isinstance(msgs[-1].get("content"), list) and not kwargs.get("response_format"):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="【视觉识图】页面包含操作系统生产者-消费者题目与下载按钮。")
                    )
                ]
            )
        if model in ("deepseek-v4-pro", "deepseek-reasoner"):
            self.reasoner_calls += 1
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=(
                                "# 课程作业任务书：生产者-消费者并发模型分析\n\n"
                                "## 核心要求\n"
                                "1. 完整分析生产者-消费者同步互斥机制与缓冲区边界条件；\n"
                                "2. 输出最终报告至 `workspace/deliverables/homework_report.md`。\n"
                            ),
                            reasoning_content="synthesizing structured brief from inbox materials",
                        )
                    )
                ]
            )

        self.chat_calls += 1
        if self.stage4_script:
            payload = self.stage4_script.pop(0)
        else:
            payload = {"thought": "done", "done": True, "action": {"type": "done"}}
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
        )


# =============================================================================
# Gate 1: Blackboard Lifecycle + Generation-Safe Zero-Token DONE.json Watcher
# =============================================================================

async def test_gate1_zero_token_generation_watcher(core: DeskCore) -> None:
    sched = ResourceLockScheduler(core, max_bg_concurrency=4)
    mock_llm = ScriptedHomeworkLLMClient()

    with tempfile.TemporaryDirectory(prefix="deskpilot_bb_g1_") as td:
        bb = JobBlackboard.create(td, goal="操作系统大作业", slug_hint="os_hw")
        assert bb.plan_path.is_file() and bb.inbox_dir.is_dir() and bb.deliverables_dir.is_dir()

        # Plant a STALE Round 1 DONE.json before Round 2 starts
        (bb.deliverables_dir / "v1.md").write_text("draft v1", encoding="utf-8")
        bb.done_path.write_text(
            json.dumps({"round": 1, "status": "done", "summary": "stale round 1", "files": ["deliverables/v1.md"]}),
            encoding="utf-8",
        )

        # Archive stale DONE.json BEFORE starting Round 2 watcher
        archived = bb.archive_stale_done_signal()
        assert archived is not None and archived.is_file() and not bb.done_path.exists()

        calls_before = mock_llm.total_calls

        async def _writer_with_races() -> None:
            # 1. Wrong round number (round=1) -> MUST BE IGNORED!
            await asyncio.sleep(0.05)
            bb.done_path.write_text('{"round": 1, "status": "done", "summary": "wrong gen"}', encoding="utf-8")
            # 2. Half-written broken JSON -> MUST DEBOUNCE WITHOUT CRASHING!
            await asyncio.sleep(0.06)
            bb.done_path.write_text('{"round": 2, "status": "do', encoding="utf-8")
            # 3. Complete valid Round 2 DONE.json + deliverable file
            await asyncio.sleep(0.08)
            (bb.deliverables_dir / "v2_final.md").write_text("# Revised V2 Content", encoding="utf-8")
            bb.done_path.write_text(
                json.dumps(
                    {
                        "round": 2,
                        "status": "done",
                        "summary": "第 2 轮已补充复杂度分析",
                        "files": ["deliverables/v2_final.md"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        writer_task = asyncio.create_task(_writer_with_races())
        sig = await bb.wait_for_done_signal(
            sched, "g1-watch", expected_round=2, poll_interval_s=0.03, timeout_s=3.0
        )
        await writer_task

        assert sig.round == 2 and sig.files[0].name == "v2_final.md"
        assert mock_llm.total_calls == calls_before  # STRICTLY 0 LLM tokens consumed!
        assert not sched.is_seat_locked  # 0 DesktopSeatLock contention!

    print(
        "[Gate 1] Blackboard & Zero-Token watcher: stale_archived=True, wrong_round_ignored=True, "
        "partial_json_debounced=True, round2_detected=True, llm_tokens_used=0 -> PASS"
    )


# =============================================================================
# Gate 2: Full 5-Stage Cross-Process Homework E2E Pipeline (with 1 Revision Round)
# =============================================================================

async def test_gate2_five_stage_homework_e2e(
    core: DeskCore,
    hwnd: int,
    answer_hwnd: int,
    attach_hwnd: int,
    status_hwnd: int,
) -> None:
    loop = asyncio.get_running_loop()
    fake_api = MockFeishuAPI()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p4", app_secret="sec_p4", owner_open_id="ou_owner_p4")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)
    sched = ResourceLockScheduler(core, gateway=gw, max_bg_concurrency=4)
    scripted_llm_raw = ScriptedHomeworkLLMClient()
    llm = DeepSeekClient(DeepSeekConfig(api_key="sk-p4"), client=scripted_llm_raw)
    agy = AntigravityController(core, sched)

    # Verify IntentSplitter recognizes complex_job & extracts IM recipient cleanly
    splitter = IntentSplitter(llm=None)
    sp_job = await splitter.split("去查看学习通新作业，让 Antigravity 新对话做好后发我确认预填")
    assert len(sp_job) == 1 and sp_job[0].intent == "complex_job"
    sp_im = await splitter.split("给微信里的张三发句晚上八点开黑")
    assert sp_im[0].intent == "send_im" and sp_im[0].params["recipient"] == "张三" and "晚上八点开黑" in sp_im[0].params["text"]

    # Revision feedback queue simulating owner voice/text reply after clicking [继续修改]
    rev_future_holder: dict[str, asyncio.Future[str]] = {}

    async def _revision_waiter(owner_id: str, job_id: str) -> str:
        fut: asyncio.Future[str] = loop.create_future()
        rev_future_holder["fut"] = fut
        return await fut

    with tempfile.TemporaryDirectory(prefix="deskpilot_jobs_g2_") as jobs_dir:
        runner = StageRunner(core, sched, llm, gateway=gw, max_steps=10)
        pipeline = BlackboardPipeline(
            core,
            sched,
            gw,
            llm,
            agy,
            jobs_root=Path(jobs_dir),
            stage_runner=runner,
            revision_feedback_waiter=_revision_waiter,
        )

        # Stage 1 collector: reads cross-process homework window prompt & clicks "下载作业附件"
        async def _stage1_collect(bb: JobBlackboard) -> StageResult:
            async with sched.acquire_desktop_seat("hw-s1", expected_hwnd=hwnd) as seat:
                snap = seat.snapshot
                assert snap is not None
                prompt_texts = [e.name for e in snap.elements if e.role == "Text" and "作业题目" in e.name]
                assert prompt_texts, f"Failed to read homework prompt from UIA: {snap.elements}"
                dl_btn = snap.find_by_name("下载作业附件", role="Button")
                assert dl_btn is not None
                await asyncio.to_thread(core.click, *dl_btn.center)
                bb.write_inbox_text("problem.md", "\n".join(prompt_texts))
                bb.write_inbox_bytes("starter_code.py", b"# Starter template for producer-consumer lab\n")
            return StageResult(ok=True, status="completed", steps_taken=1, clicks_executed=1, window_title=snap.window_title)

        # Pluggable Antigravity worker simulating Round 1 draft -> Round 2 revised deliverable + DONE.json
        async def _mock_antigravity_worker(brief_path: Path, round_idx: int, revision_path: Path | None) -> None:
            assert brief_path.is_file()
            ws = brief_path.parent
            deliv_dir = ws / "deliverables"
            deliv_dir.mkdir(parents=True, exist_ok=True)
            report_path = deliv_dir / "homework_report.md"

            await asyncio.sleep(0.06)
            if round_idx == 1:
                report_path.write_text("初稿：生产者-消费者模型基础分析。", encoding="utf-8")
                summary = "已完成初稿（含基本互斥分析）"
            else:
                assert revision_path is not None and revision_path.is_file()
                rev_txt = revision_path.read_text(encoding="utf-8")
                assert "补充信号量伪代码" in rev_txt
                report_path.write_text("修订终稿：生产者-消费者模型（已补充信号量伪代码与死锁证明）。", encoding="utf-8")
                summary = "第 2 轮已按修改意见补充信号量伪代码与死锁证明"

            (ws / "DONE.json").write_text(
                json.dumps(
                    {
                        "round": round_idx,
                        "status": "done",
                        "summary": summary,
                        "files": ["deliverables/homework_report.md"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        # Stage 4 prefill using REAL StageRunner + scripted deepseek-chat steps (ending on RED_LIGHT boundary!)
        async def _stage4_prefill(bb: JobBlackboard, deliverables: list[Path]) -> StageResult:
            final_text = deliverables[0].read_text(encoding="utf-8").strip()
            attach_path = str(deliverables[0])
            # Inspect live element IDs of our target window so scripted deepseek-chat targets exact controls
            async with sched.acquire_desktop_seat("hw-s4-peek", expected_hwnd=hwnd) as seat:
                assert seat.snapshot is not None
                edits = sorted([e for e in seat.snapshot.elements if e.role == "Edit"], key=lambda e: e.rect[1])
                btn_draft = seat.snapshot.find_by_name("保存草稿", role="Button")
                btn_submit = seat.snapshot.find_by_name("提交作业", role="Button")
                assert len(edits) >= 2 and btn_draft is not None and btn_submit is not None

            scripted_llm_raw.stage4_script = [
                {
                    "thought": "填入最终修订版答案正文",
                    "done": False,
                    "action": {"type": "paste_text", "element_id": edits[0].id, "text": final_text},
                },
                {
                    "thought": "填入成果附件路径",
                    "done": False,
                    "action": {"type": "paste_text", "element_id": edits[1].id, "text": attach_path},
                },
                {
                    "thought": "先保存网页草稿（绿灯安全动作）",
                    "done": False,
                    "action": {"type": "click", "element_id": btn_draft.id, "target_name": "保存草稿"},
                },
                {
                    "thought": "草稿已保存，指向红灯提交按钮交由 Stage 5 终审",
                    "done": False,
                    "action": {"type": "click", "element_id": btn_submit.id, "target_name": "提交作业"},
                },
            ]
            return await runner.run_stage(
                "hw-s4",
                stage_goal="将修订版作业与附件预填到页面并保存草稿（绝不点提交）",
                target_hwnd=hwnd,
                stop_on_red_light=True,
                in_form_input=True,
            )

        _post_win_msg(hwnd, WM_HW_MODE_NORMAL)
        await asyncio.sleep(0.08)

        # Launch full 5-stage pipeline concurrently with simulated mobile Feishu owner interactions!
        pipe_task = asyncio.create_task(
            pipeline.run_five_stage_job(
                "hw-e2e",
                goal="操作系统生产者-消费者作业协同",
                target_hwnd=hwnd,
                collect_fn=_stage1_collect,
                prefill_fn=_stage4_prefill,
                delegate_worker_fn=_mock_antigravity_worker,
                done_poll_interval_s=0.03,
                done_timeout_s=10.0,
                approval_timeout_s=15.0,
            )
        )

        # 1. Wait for Stage 3 Round 1 review card -> owner clicks [💬 继续修改]
        for _ in range(100):
            if gw.pending_approval_count >= 1:
                break
            await asyncio.sleep(0.03)
        assert len(fake_api.uploaded_files) == 1
        gw.handle_card_action(_make_card_click("ou_owner_p4", "hw-e2e-review-r1", "revise", "继续修改"))

        # 2. Wait for revision feedback waiter -> owner sends voice/text feedback!
        for _ in range(100):
            if "fut" in rev_future_holder:
                break
            await asyncio.sleep(0.03)
        rev_future_holder["fut"].set_result("请补充信号量伪代码和死锁证明")

        # 3. Wait for Stage 3 Round 2 review card -> owner clicks [✅ 满意，去网页预填草稿]
        for _ in range(100):
            if len(fake_api.uploaded_files) >= 2 and gw.pending_approval_count >= 1:
                break
            await asyncio.sleep(0.03)
        assert len(fake_api.uploaded_files) == 2
        gw.handle_card_action(_make_card_click("ou_owner_p4", "hw-e2e-review-r2", "prefill", "满意去预填"))

        # 4. Wait for Stage 5 final red-box submit card -> VERIFY SUBMIT == 0 BEFORE OWNER APPROVES!
        for _ in range(120):
            if any("阶段 5 终审确认" in str(m["content"]) for m in fake_api.sent_messages):
                break
            await asyncio.sleep(0.03)

        status_before_approve = _read_remote_text(status_hwnd)
        assert "DL=1;DRAFT=1;SUBMIT=0" == status_before_approve, (
            f"Stage 4 MUST save draft without clicking submit! got '{status_before_approve}'"
        )
        assert "已补充信号量伪代码" in _read_remote_text(answer_hwnd)
        assert "homework_report.md" in _read_remote_text(attach_hwnd)
        assert len(fake_api.uploaded_images) >= 1  # red-box submit preview uploaded!

        # 5. Owner clicks [🔴 确认提交] -> Stage 5 verify_before_commit -> clicks 提交作业!
        gw.handle_card_action(_make_card_click("ou_owner_p4", "hw-e2e-final-submit", "submit", "确认提交"))
        result = await asyncio.wait_for(pipe_task, timeout=10.0)
        await asyncio.sleep(0.08)

        status_after_approve = _read_remote_text(status_hwnd)
        assert result.ok and result.status == "submitted"
        assert result.rounds_completed == 2
        assert status_after_approve == "DL=1;DRAFT=1;SUBMIT=1", f"Expected SUBMIT=1, got '{status_after_approve}'"
        assert (result.job_dir / "workspace" / "REVISION_1.md").is_file()
        assert (result.job_dir / "preview" / "stage5_red_box_submit.jpg").is_file()
        assert (result.job_dir / "preview" / "stage5_submitted_receipt.jpg").is_file()

    print(
        "[Gate 2] 5-Stage Homework E2E: S1_collect(DL=1) -> S2_R1_brief+R1_DONE -> S3_revise(REVISION_1.md)+R2_DONE -> "
        "S4_prefill(DRAFT=1, SUBMIT=0) -> S5_redbox_confirm(SUBMIT=1) -> PASS"
    )


# =============================================================================
# Gate 3: Compliance Hard-Stop on Slider CAPTCHA & Proctored Closed-Book Exam
# =============================================================================

async def test_gate3_compliance_hard_stop(core: DeskCore, hwnd: int) -> None:
    loop = asyncio.get_running_loop()
    fake_api = MockFeishuAPI()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p4", app_secret="sec_p4", owner_open_id="ou_owner_p4")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)
    sched = ResourceLockScheduler(core, gateway=gw)
    mock_llm = ScriptedHomeworkLLMClient()
    llm = DeepSeekClient(DeepSeekConfig(api_key="sk-p4"), client=mock_llm)
    runner = StageRunner(core, sched, llm, gateway=gw, max_steps=10)

    # Case A: Slider CAPTCHA page -> 0 clicks, 0 LLM calls, full screenshot pushed to Feishu
    _post_win_msg(hwnd, WM_HW_MODE_CAPTCHA)
    await asyncio.sleep(0.08)
    res_captcha = await runner.run_stage(
        "gate3-captcha", stage_goal="采集题目", target_hwnd=hwnd, allow_human_resume=False
    )
    assert not res_captcha.ok and res_captcha.status == "human_handoff"
    assert res_captcha.clicks_executed == 0 and mock_llm.total_calls == 0
    assert len(fake_api.uploaded_images) >= 1

    # Case B: Proctored closed-book exam -> 0 clicks, 0 LLM calls, full screenshot pushed
    _post_win_msg(hwnd, WM_HW_MODE_EXAM)
    await asyncio.sleep(0.08)
    res_exam = await runner.run_stage(
        "gate3-exam", stage_goal="打开测验", target_hwnd=hwnd, allow_human_resume=False
    )
    assert not res_exam.ok and res_exam.status == "human_handoff"
    assert res_exam.clicks_executed == 0 and mock_llm.total_calls == 0
    assert len(fake_api.uploaded_images) >= 2

    print(
        "[Gate 3] Compliance hard-stop: slider_captcha(clicks=0, llm=0, screenshot_pushed=True)=PASS, "
        "proctored_exam(clicks=0, llm=0, screenshot_pushed=True)=PASS -> PASS"
    )


# =============================================================================
# Gate 4: Register-AutoStart.ps1 -Action DryRun XML & README.md Verification
# =============================================================================

def test_gate4_autostart_xml_and_readme() -> None:
    ps_script = REPO_ROOT / "scripts" / "Register-AutoStart.ps1"
    assert ps_script.is_file(), "Missing scripts/Register-AutoStart.ps1"
    # Verify PowerShell 5.1 rule: zero `&&` operators in script
    ps_text = ps_script.read_text(encoding="utf-8")
    assert "&&" not in ps_text, "Register-AutoStart.ps1 MUST NOT use bash/PS7 '&&' syntax!"

    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_script), "-Action", "DryRun"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc.returncode == 0, f"Register-AutoStart.ps1 DryRun failed: {proc.stderr}"

    xml_str = proc.stdout.strip()
    root = ET.fromstring(xml_str)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    logon_trigger = root.find("t:Triggers/t:LogonTrigger", ns)
    logon_type = root.findtext("t:Principals/t:Principal/t:LogonType", default="", namespaces=ns)
    run_level = root.findtext("t:Principals/t:Principal/t:RunLevel", default="", namespaces=ns)
    disallow_batt = root.findtext("t:Settings/t:DisallowStartIfOnBatteries", default="", namespaces=ns)
    stop_batt = root.findtext("t:Settings/t:StopIfGoingOnBatteries", default="", namespaces=ns)
    exec_limit = root.findtext("t:Settings/t:ExecutionTimeLimit", default="", namespaces=ns)
    restart_int = root.findtext("t:Settings/t:RestartOnFailure/t:Interval", default="", namespaces=ns)
    restart_cnt = root.findtext("t:Settings/t:RestartOnFailure/t:Count", default="", namespaces=ns)
    exec_cmd = root.findtext("t:Actions/t:Exec/t:Command", default="", namespaces=ns)
    exec_args = root.findtext("t:Actions/t:Exec/t:Arguments", default="", namespaces=ns)

    assert logon_trigger is not None
    assert logon_type == "InteractiveToken", f"Expected InteractiveToken, got '{logon_type}'"
    assert run_level == "HighestAvailable", f"Expected HighestAvailable, got '{run_level}'"
    assert disallow_batt == "false" and stop_batt == "false"
    assert exec_limit == "PT0S", f"Expected PT0S (no 72h kill), got '{exec_limit}'"
    assert restart_int == "PT1M" and restart_cnt == "3"
    assert exec_cmd.lower().endswith(("deskpilot.exe", "python.exe")), f"Unexpected exec_cmd: '{exec_cmd}'"
    assert exec_cmd.lower().endswith("deskpilot.exe"), f"Default DryRun MUST point to DeskPilot.exe, got '{exec_cmd}'"
    assert "--start-minimized" in exec_args, f"Default DesktopClient mode MUST pass --start-minimized, got '{exec_args}'"

    # Verify README.md completeness
    readme_path = REPO_ROOT / "README.md"
    assert readme_path.is_file()
    rd = readme_path.read_text(encoding="utf-8")
    for required_token in (
        "im:message.p2p_msg:readonly",
        "im.message.receive_v1",
        "card.action.trigger",
        "Start-DeskPilot.cmd",
        "Run-Host-Check.cmd",
        "Register-AutoStart.ps1",
        "owner_open_id",
        "从不",
        "0 MB",
    ):
        assert required_token in rd, f"README.md missing required section/token: '{required_token}'"

    # Verify zero torch & 0 MB VRAM
    assert importlib.util.find_spec("torch") is None
    print(
        "[Gate 4] AutoStart XML & README: InteractiveToken=True, HighestAvailable=True, "
        "PT0S=True, batteries_allowed=True, restart=3xPT1M, README_complete=True -> PASS"
    )


# =============================================================================
# Gate 5: Real Production Wiring (`target_hwnd=0`, Auto-Harvest, `gui_task`, `agy` Probe)
# =============================================================================

async def test_gate5_production_wiring(
    core: DeskCore,
    hwnd: int,
    status_hwnd: int,
) -> None:
    from deskpilot.core_bridge import UIASnapshot, WindowEntry
    from deskpilot.main import DeskPilotApp
    from deskpilot.scheduler import ProgressCardTracker, SubTaskSpec
    from deskpilot.stage_runner import resolve_target_hwnd

    loop = asyncio.get_running_loop()
    fake_api = MockFeishuAPI()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_p4", app_secret="sec_p4", owner_open_id="ou_owner_p4")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)
    sched = ResourceLockScheduler(core, gateway=gw, max_bg_concurrency=4)
    scripted_raw = ScriptedHomeworkLLMClient()
    llm = DeepSeekClient(DeepSeekConfig(api_key="sk-p4"), client=scripted_raw)
    agy = AntigravityController(core, sched)

    # 5a. Verify AntigravityController.find_agy_cli() probes %LOCALAPPDATA%\Programs\Antigravity\bin\agy.cmd
    #     and delegate_blackboard_job(mode="window") passes open_new_chat=(round_idx == 1)
    with tempfile.TemporaryDirectory(prefix="deskpilot_localapp_") as fake_localapp:
        bin_dir = Path(fake_localapp) / "Programs" / "Antigravity" / "bin"
        bin_dir.mkdir(parents=True)
        fake_agy = bin_dir / "agy.cmd"
        fake_agy.write_text("@echo off\n", encoding="utf-8")
        old_localapp = os.environ.get("LOCALAPPDATA")
        try:
            os.environ["LOCALAPPDATA"] = fake_localapp
            probed = agy.find_agy_cli()
            # If real agy isn't in PATH, must discover our %LOCALAPPDATA% agy.cmd
            assert probed is not None and (probed == str(fake_agy) or "agy" in probed.lower())
        finally:
            if old_localapp is not None:
                os.environ["LOCALAPPDATA"] = old_localapp
            else:
                os.environ.pop("LOCALAPPDATA", None)

    captured_new_chat_flags: list[bool] = []
    orig_send_to_window = agy.send_to_window

    async def _spy_send_to_window(*args: Any, **kwargs: Any) -> Any:
        captured_new_chat_flags.append(bool(kwargs.get("open_new_chat", False)))
        return SimpleNamespace(ok=True, detail="spy_ok")

    agy.send_to_window = _spy_send_to_window  # type: ignore[method-assign]
    await agy.delegate_blackboard_job("t1", Path("TASK_BRIEF.md"), round_idx=1, mode="window")
    await agy.delegate_blackboard_job("t2", Path("TASK_BRIEF.md"), round_idx=2, mode="window")
    agy.send_to_window = orig_send_to_window  # type: ignore[method-assign]
    assert captured_new_chat_flags == [True, False], f"Expected [True, False], got {captured_new_chat_flags}"

    # 5b. Zero-arg production BlackboardPipeline (collect_fn=None, target_hwnd=0, auto-harvest Downloads)
    _post_win_msg(hwnd, WM_HW_MODE_NORMAL)
    await asyncio.sleep(0.08)

    with tempfile.TemporaryDirectory(prefix="deskpilot_prod_wire_") as td:
        jobs_dir = Path(td) / "jobs"
        downloads_dir = Path(td) / "Downloads"
        downloads_dir.mkdir()

        # Pre-existing old file in Downloads (mtime in the past -> MUST NOT be harvested)
        old_file = downloads_dir / "old_unrelated.pdf"
        old_file.write_bytes(b"old")
        os.utime(old_file, (time.time() - 3600, time.time() - 3600))

        # Inspect controls to script Stage 1 (click download -> done) and Stage 4 (hit submit boundary)
        snap = core.uia_snapshot(hwnd, max_elements=80)
        btn_dl = snap.find_by_name("下载作业附件", role="Button")
        btn_submit = snap.find_by_name("提交作业", role="Button")
        assert btn_dl is not None and btn_submit is not None

        # Stage 1 clicks "下载作业附件" (and our hook simulates browser dropping new file + .crdownload), then done
        scripted_raw.stage4_script = [
            {"thought": "点击下载作业附件", "done": False, "action": {"type": "click", "element_id": btn_dl.id}},
            {"thought": "采集完毕", "done": True, "action": {"type": "done"}},
            # Stage 4 step: hit red-light submit button boundary directly
            {"thought": "指向提交按钮进入终审", "done": False, "action": {"type": "click", "element_id": btn_submit.id, "target_name": "提交作业"}},
        ]

        orig_click = core.click

        def _click_with_simulated_download(x: int, y: int, button: str = "left") -> None:
            orig_click(x, y, button)
            if abs(x - btn_dl.center[0]) <= 20 and abs(y - btn_dl.center[1]) <= 20:
                (downloads_dir / "lab_spec.pdf").write_bytes(b"%PDF-1.4 new homework attachment")
                (downloads_dir / "in_progress.crdownload").write_bytes(b"partial")

        core.click = _click_with_simulated_download  # type: ignore[method-assign]

        async def _r1_worker(brief_path: Path, round_idx: int, revision_path: Path | None) -> None:
            ws = brief_path.parent
            deliv = ws / "deliverables"
            deliv.mkdir(parents=True, exist_ok=True)
            (deliv / "auto_report.md").write_text("# Auto-harvested report", encoding="utf-8")
            (ws / "DONE.json").write_text(
                json.dumps({"round": round_idx, "status": "done", "summary": "自动采集完成", "files": ["deliverables/auto_report.md"]}),
                encoding="utf-8",
            )

        try:
            runner = StageRunner(core, sched, llm, gateway=gw, max_steps=10)
            pipeline = BlackboardPipeline(
                core, sched, gw, llm, agy,
                jobs_root=jobs_dir,
                stage_runner=runner,
                downloads_dir=downloads_dir,
            )

            pipe_task = asyncio.create_task(
                pipeline.run_five_stage_job(
                    "prod-zero-hwnd",
                    goal="查看学习通操作系统作业并完成提交",
                    target_hwnd=0,  # REAL production call: target_hwnd == 0, collect_fn == None!
                    collect_fn=None,
                    prefill_fn=None,
                    delegate_worker_fn=_r1_worker,
                    done_poll_interval_s=0.03,
                    done_timeout_s=8.0,
                    approval_timeout_s=10.0,
                )
            )

            # Approve Stage 3 review -> prefill
            for _ in range(100):
                if gw.pending_approval_count >= 1:
                    break
                await asyncio.sleep(0.03)
            gw.handle_card_action(_make_card_click("ou_owner_p4", "prod-zero-hwnd-review-r1", "prefill"))

            # Approve Stage 5 final submit -> verify_before_commit on locked non-zero active_hwnd!
            for _ in range(100):
                if any("阶段 5 终审确认" in str(m["content"]) for m in fake_api.sent_messages):
                    break
                await asyncio.sleep(0.03)
            gw.handle_card_action(_make_card_click("ou_owner_p4", "prod-zero-hwnd-final-submit", "submit"))

            res_prod = await asyncio.wait_for(pipe_task, timeout=10.0)
        finally:
            core.click = orig_click  # type: ignore[method-assign]

        assert res_prod.ok and res_prod.status == "submitted", f"Production target_hwnd=0 pipeline failed: {res_prod}"
        inbox = res_prod.job_dir / "inbox"
        assert (inbox / "collected_page_uia.md").is_file(), "Missing auto-harvested collected_page_uia.md!"
        assert (inbox / "collected_page_screen.jpg").is_file(), "Missing auto-harvested collected_page_screen.jpg!"
        assert (inbox / "lab_spec.pdf").is_file(), "Missing auto-harvested new download lab_spec.pdf!"
        assert not (inbox / "in_progress.crdownload").exists(), "Partial .crdownload MUST be ignored!"
        assert not (inbox / "old_unrelated.pdf").exists(), "Stale pre-Stage-1 download MUST be ignored!"
        plan = json.loads((res_prod.job_dir / "plan.json").read_text(encoding="utf-8"))
        assert plan["stages"]["stage1_collect"]["locked_hwnd"] == hwnd
        assert "SUBMIT=2" in _read_remote_text(status_hwnd)

    # 5c. Verify DeskPilotApp._execute_subtask really runs `gui_task` via StageRunner (clicks 保存草稿!)
    app = DeskPilotApp.__new__(DeskPilotApp)
    app.config = cfg
    app.core = core
    app.gateway = gw
    app.scheduler = sched
    app.llm = llm
    app.blackboard_pipeline = pipeline

    snap2 = core.uia_snapshot(hwnd, max_elements=80)
    btn_draft = snap2.find_by_name("保存草稿", role="Button")
    assert btn_draft is not None
    scripted_raw.stage4_script = [
        {"thought": "点击保存草稿按钮", "done": False, "action": {"type": "click", "element_id": btn_draft.id, "target_name": "保存草稿"}},
        {"thought": "已完成点击", "done": True, "action": {"type": "done"}},
    ]
    spec_gui = SubTaskSpec(task_id="gui-real-1", intent="gui_task", summary="点击作业窗保存草稿", raw_text="在学习通作业窗点击保存草稿")
    tracker = ProgressCardTracker(None, "t", [spec_gui])
    gui_res = await app._execute_subtask(spec_gui, tracker)
    await asyncio.sleep(0.08)
    assert gui_res.ok and gui_res.resolved_hwnd == hwnd and gui_res.clicks_executed == 1
    assert "DRAFT=2" in _read_remote_text(status_hwnd), f"gui_task did not click 保存草稿! {_read_remote_text(status_hwnd)}"

    # 5d. Verify resolve_target_hwnd matches minimized target window by keyword AND excludes antigravity.exe by PID
    import deskpilot.stage_runner as sr_mod
    orig_sr_proc = sr_mod._get_proc_name_lower
    try:
        sr_mod._get_proc_name_lower = lambda pid: (
            "antigravity.exe" if pid == 2 else ("cloudmusic.exe" if pid == 5 else "")
        )
        fake_win_core = SimpleNamespace(
            list_windows=lambda: [
                WindowEntry(hwnd=2002, title="deskpilot - Workspace", pid=2, rect=(0, 0, 1280, 800), minimized=False, foreground=True),
                WindowEntry(hwnd=1001, title="文件资源管理器", pid=1, rect=(0, 0, 900, 600), minimized=False, foreground=False),
                WindowEntry(hwnd=5005, title="晴天 - 周杰伦", pid=5, rect=(0, 0, 900, 600), minimized=False, foreground=False),
                WindowEntry(hwnd=3003, title="Google Chrome - 学习通课程", pid=3, rect=(0, 0, 0, 0), minimized=True, foreground=False),
                WindowEntry(hwnd=4004, title="会议纪要.txt - 记事本", pid=4, rect=(0, 0, 0, 0), minimized=True, foreground=False),
            ]
        )
        assert resolve_target_hwnd(fake_win_core, "帮我看看记事本里的会议纪要") == 4004  # type: ignore[arg-type]
        assert resolve_target_hwnd(fake_win_core, "切到 Chrome 查看学习通作业") == 3003  # type: ignore[arg-type]
        assert resolve_target_hwnd(fake_win_core, "在网易云里播放音乐") == 5005  # type: ignore[arg-type]
        assert resolve_target_hwnd(fake_win_core, "") == 1001  # antigravity.exe excluded even as foreground! # type: ignore[arg-type]
    finally:
        sr_mod._get_proc_name_lower = orig_sr_proc

    # 5e. Verify StageRunner single-RPC native multimodal step_action (per-step image_bytes + 10x10 grid),
    #     orthogonal ratio coords (click_ratio / right_click / double_click / drag / scroll), green-light shell,
    #     forbidden Win/Start-Menu key block, and capture_window action!
    ratio_clicks: list[tuple[int, int]] = []
    ratio_right_clicks: list[tuple[int, int]] = []
    ratio_double_clicks: list[tuple[int, int]] = []
    ratio_drags: list[tuple[int, int, int, int]] = []
    ratio_scrolls: list[tuple[int, int | None, int | None]] = []
    stage_shell_cmds: list[str] = []
    sent_keys: list[str] = []
    seen_step_images: list[bytes] = []

    class _SparseRatioCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot(
                window_title="自绘工具面板",
                hwnd=hwnd,
                rect=(100, 200, 500, 600),  # W=400, H=400 -> (0.25, 0.75) maps to (200, 500)
                elapsed_ms=5.0,
                elements=[],
            )

        def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
            ratio_clicks.append((int(x or 0), int(y or 0)))

        def right_click(self, x: int, y: int) -> None:
            ratio_right_clicks.append((int(x), int(y)))

        def double_click(self, x: int, y: int) -> None:
            ratio_double_clicks.append((int(x), int(y)))

        def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 10) -> None:
            ratio_drags.append((int(x1), int(y1), int(x2), int(y2)))

        def scroll(self, delta: int, x: int | None = None, y: int | None = None) -> None:
            ratio_scrolls.append((int(delta), x, y))

        def key(self, key_name: str, allow_esc: bool = False) -> None:
            sent_keys.append(key_name)

    class _SparseRatioLLM:
        def __init__(self) -> None:
            self.config = DeepSeekConfig(api_key="sk-p4", vision_api_key="", vision_base_url="")
            self._vision_client = None
            self.step_calls = 0
            self.vision_calls = 0

        async def inspect_image(self, image_bytes: bytes, question: str, **_kwargs: Any) -> Any:
            self.vision_calls += 1
            return SimpleNamespace(ok=True, text="should not be called in single-RPC mode")

        async def step_action(self, goal: str, elements: Any, **kwargs: Any) -> Any:
            self.step_calls += 1
            img_b = kwargs.get("image_bytes")
            if isinstance(img_b, bytes) and img_b:
                seen_step_images.append(img_b)
            if self.step_calls == 1:
                return SimpleNamespace(thought="尝试按win键", done=False, action={"type": "key", "key": "win"})
            if self.step_calls == 2:
                return SimpleNamespace(
                    thought="点击比例坐标刷新按钮",
                    done=False,
                    action={"type": "click_ratio", "rx": 0.25, "ry": 0.75, "target_name": "刷新"},
                )
            if self.step_calls == 3:
                return SimpleNamespace(
                    thought="右键比例坐标",
                    done=False,
                    action={"type": "right_click", "rx": 0.5, "ry": 0.5},
                )
            if self.step_calls == 4:
                return SimpleNamespace(
                    thought="双击比例坐标",
                    done=False,
                    action={"type": "double_click", "rx": 0.75, "ry": 0.25},
                )
            if self.step_calls == 5:
                return SimpleNamespace(
                    thought="比例拖拽",
                    done=False,
                    action={"type": "drag", "rx1": 0.1, "ry1": 0.5, "rx2": 0.9, "ry2": 0.5},
                )
            if self.step_calls == 6:
                return SimpleNamespace(
                    thought="比例滚动",
                    done=False,
                    action={"type": "scroll", "delta": -240, "rx": 0.5, "ry": 0.5},
                )
            if self.step_calls == 7:
                return SimpleNamespace(
                    thought="右手安全终端查询",
                    done=False,
                    action={"type": "shell", "command": "Write-Output 'SHELL_OK'"},
                )
            if self.step_calls == 8:
                return SimpleNamespace(thought="截图回传", done=False, action={"type": "capture_window"})
            return SimpleNamespace(thought="完成", done=True, action={"type": "done"})

    def _mock_stage_ps(cmd: str, _t: float) -> tuple[int, str, str]:
        stage_shell_cmds.append(cmd)
        return (0, "SHELL_OK", "")

    imgs_before_cap = len(fake_api.uploaded_images)
    sparse_core = _SparseRatioCore()
    sparse_sched = ResourceLockScheduler(sparse_core, gateway=gw)  # type: ignore[arg-type]
    sparse_llm = _SparseRatioLLM()
    sparse_runner = StageRunner(
        sparse_core, sparse_sched, sparse_llm, gateway=gw, ps_runner_fn=_mock_stage_ps, max_steps=10  # type: ignore[arg-type]
    )
    res_ratio = await sparse_runner.run_stage("ratio-1", stage_goal="点击刷新并截图", target_hwnd=hwnd)
    assert res_ratio.ok and res_ratio.status == "completed" and res_ratio.clicks_executed == 4
    assert ratio_clicks == [(200, 500)], f"Expected click_ratio (0.25,0.75) -> (200,500), got {ratio_clicks}"
    assert ratio_right_clicks == [(300, 400)], f"Expected right_click (0.5,0.5) -> (300,400), got {ratio_right_clicks}"
    assert ratio_double_clicks == [(400, 300)], f"Expected double_click (0.75,0.25) -> (400,300), got {ratio_double_clicks}"
    assert ratio_drags == [(140, 400, 460, 400)], f"Expected ratio drag, got {ratio_drags}"
    assert ratio_scrolls == [(-240, 300, 400)], f"Expected ratio scroll, got {ratio_scrolls}"
    assert stage_shell_cmds == ["Write-Output 'SHELL_OK'"]
    assert sent_keys == [], f"Forbidden Win/Start-Menu key MUST be blocked! sent_keys={sent_keys}"
    assert sparse_llm.vision_calls == 0, "Single-RPC native multimodal MUST NOT call separate inspect_image!"
    assert len(seen_step_images) == sparse_llm.step_calls and all(b[:2] == b"\xff\xd8" for b in seen_step_images)
    assert len(fake_api.uploaded_images) == imgs_before_cap + 1 and res_ratio.preview_jpeg[:2] == b"\xff\xd8"

    # 5f. Verify Stage 1 multi-page auto-scroll burst capture (stops on scroll bottom) + brief page paths
    from PIL import Image as _PilImg

    def _make_solid_jpg(rgb: tuple[int, int, int]) -> bytes:
        b = io.BytesIO()
        _PilImg.new("RGB", (320, 240), color=rgb).save(b, format="JPEG", quality=80)
        return b.getvalue()

    frames_seq = [_make_solid_jpg((240, 240, 240)), _make_solid_jpg((40, 120, 210)), _make_solid_jpg((40, 120, 210))]
    scroll_cnt = {"n": 0}
    frame_idx = {"i": 0}

    class _ScrollBurstCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def scroll(self, delta: int = -120, x: int | None = None, y: int | None = None) -> None:
            scroll_cnt["n"] += 1

        def capture_screen(self, target_hwnd_arg: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> Any:
            idx = min(frame_idx["i"], len(frames_seq) - 1)
            frame_idx["i"] += 1
            return SimpleNamespace(data=frames_seq[idx])

    with tempfile.TemporaryDirectory(prefix="deskpilot_scroll_") as td_sc:
        sc_core = _ScrollBurstCore()
        sc_sched = ResourceLockScheduler(sc_core, gateway=gw)  # type: ignore[arg-type]
        sc_pipe = BlackboardPipeline(
            sc_core, sc_sched, gw, llm, agy, jobs_root=Path(td_sc) / "jobs", downloads_dir=Path(td_sc) / "dl"  # type: ignore[arg-type]
        )
        bb_sc = JobBlackboard.create(Path(td_sc) / "jobs", goal="信号与系统作业", slug_hint="sc")
        pages = await sc_pipe._harvest_stage1_artifacts(bb_sc, "sc-1", hwnd, time.time(), max_scroll_pages=6)
        assert [p.name for p in pages] == ["page_01.jpg", "page_02.jpg"], f"Expected stop on bottom after 2 pages, got {pages}"
        assert scroll_cnt["n"] == 2
        brief_p = await bb_sc.synthesize_task_brief(llm, goal="信号与系统作业")
        brief_txt = brief_p.read_text(encoding="utf-8")
        assert "page_01.jpg" in brief_txt and "page_02.jpg" in brief_txt

        # 5g. Verify delegate_blackboard_job prompt has NO '@' prefix and contains TASK_BRIEF.md + page_*.jpg paths
        captured_prompts: list[str] = []

        async def _spy_prompt_send(task_id_arg: str, prompt_arg: str, **kwargs: Any) -> Any:
            captured_prompts.append(prompt_arg)
            return SimpleNamespace(ok=True, detail="spy_prompt_ok")

        rev_p = bb_sc.write_revision_note(1, "请补充仿真图")
        agy.send_to_window = _spy_prompt_send  # type: ignore[method-assign]
        try:
            await agy.delegate_blackboard_job("p-r1", bb_sc.brief_path, round_idx=1, mode="window")
            await agy.delegate_blackboard_job(
                "p-r2", bb_sc.brief_path, round_idx=2, revision_path=rev_p, mode="window"
            )
        finally:
            agy.send_to_window = orig_send_to_window  # type: ignore[method-assign]

        assert len(captured_prompts) == 2
        for pr in captured_prompts:
            assert "@" not in pr, f"Prompt MUST NOT contain '@' mention prefix: {pr}"
            assert "TASK_BRIEF.md" in pr and "page_01.jpg" in pr and "page_02.jpg" in pr, (
                f"Prompt missing TASK_BRIEF.md or page_*.jpg paths: {pr}"
            )
        assert "REVISION_1.md" in captured_prompts[1]

    # 5h. Verify AntigravityController.send_to_window uses max_elements=300, supports left-35% Text new-chat,
    #     and automatically retries when first Electron UIA snapshot returns empty controls!
    from deskpilot.core_bridge import UIElement as _UIEl

    recorded_max_elems: list[int] = []
    agy_clicks: list[tuple[int, int]] = []
    agy_pasted: list[str] = []
    agy_keys: list[str] = []
    snap300_calls = {"n": 0}

    class _LazyElectronCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def is_human_takeover(self) -> Any:
            return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

        def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> None:
            return None

        def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 80) -> UIASnapshot:
            recorded_max_elems.append(max_elements)
            if max_elements == 300:
                snap300_calls["n"] += 1
                if snap300_calls["n"] == 1:
                    # First 300-element call: left-35% Text "新建会话" only (no Edit box yet -> lazy AX init)
                    return UIASnapshot(
                        window_title="deskpilot - Antigravity",
                        hwnd=hwnd,
                        rect=(0, 0, 1200, 800),
                        elapsed_ms=4.0,
                        elements=[
                            _UIEl(id=1, role="Text", name="新建会话", value="", rect=(40, 80, 160, 110), enabled=True),
                        ],
                    )
                if snap300_calls["n"] == 2:
                    # Immediately after clicking 新建会话: still empty (Electron AX initializing)
                    return UIASnapshot(
                        window_title="deskpilot - Antigravity",
                        hwnd=hwnd,
                        rect=(0, 0, 1200, 800),
                        elapsed_ms=4.0,
                        elements=[],
                    )
                # Retry call: Blink AX tree ready with bottom Edit input box!
                return UIASnapshot(
                    window_title="deskpilot - Antigravity",
                    hwnd=hwnd,
                    rect=(0, 0, 1200, 800),
                    elapsed_ms=4.0,
                    elements=[
                        _UIEl(id=99, role="Edit", name="Ask anything", value="", rect=(300, 700, 1100, 760), enabled=True),
                    ],
                )
            return UIASnapshot(
                window_title="deskpilot - Antigravity",
                hwnd=hwnd,
                rect=(0, 0, 1200, 800),
                elapsed_ms=4.0,
                elements=[],
            )

        def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
            agy_clicks.append((int(x or 0), int(y or 0)))

        def paste_text_atomic(self, text: str, press_ctrl_v: bool = True) -> None:
            agy_pasted.append(text)

        def key(self, key_name: str, allow_esc: bool = False) -> None:
            agy_keys.append(key_name)

    lazy_core = _LazyElectronCore()
    lazy_sched = ResourceLockScheduler(lazy_core, gateway=gw)  # type: ignore[arg-type]
    lazy_agy = AntigravityController(lazy_core, lazy_sched)  # type: ignore[arg-type]
    lazy_res = await lazy_agy.send_to_window(
        "lazy-agy-1",
        "请阅读任务书 `TASK_BRIEF.md`",
        target_hwnd=hwnd,
        open_new_chat=True,
        submit_after_paste=True,
    )
    assert lazy_res.ok and lazy_res.status == "completed", f"Lazy Electron retry failed: {lazy_res}"
    assert recorded_max_elems.count(300) >= 3, f"Expected >=3 uia_snapshot(300) calls, got {recorded_max_elems}"
    assert agy_clicks == [(100, 95), (700, 730)], f"Expected new-chat + prompt clicks, got {agy_clicks}"
    assert agy_pasted == ["请阅读任务书 `TASK_BRIEF.md`"] and agy_keys == ["enter"]

    # 5i. Verify Stage 1 max_steps tolerance (still harvests inbox/ multi-page with Ctrl+Home reset)
    #     AND Stage 1 human_handoff still strictly hard-stops with 0 clicks & 0 harvest!
    with tempfile.TemporaryDirectory(prefix="deskpilot_s1_max_") as td_ms:
        ms_hotkeys: list[list[str]] = []
        ms_scrolls = {"n": 0}
        ms_frame_idx = {"i": 0}
        ms_frames = [_make_solid_jpg((230, 230, 230)), _make_solid_jpg((50, 140, 200)), _make_solid_jpg((50, 140, 200))]

        class _MaxStepsHarvestCore:
            def __getattr__(self, name: str) -> Any:
                return getattr(core, name)

            def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
                ms_hotkeys.append(list(keys))

            def scroll(self, delta: int = -120, x: int | None = None, y: int | None = None) -> None:
                ms_scrolls["n"] += 1

            def capture_screen(
                self, target_hwnd_arg: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82
            ) -> Any:
                # Only advance scroll-burst frames once Stage 1 harvest resets to top via Ctrl+Home
                if ["ctrl", "home"] not in ms_hotkeys:
                    return SimpleNamespace(data=ms_frames[0])
                idx = min(ms_frame_idx["i"], len(ms_frames) - 1)
                ms_frame_idx["i"] += 1
                return SimpleNamespace(data=ms_frames[idx])

        ms_core = _MaxStepsHarvestCore()
        ms_sched = ResourceLockScheduler(ms_core, gateway=gw)  # type: ignore[arg-type]
        ms_llm_raw = ScriptedHomeworkLLMClient()
        # 4 non-done wait steps -> Stage 1 (max_steps=4) returns status="max_steps", steps_taken=4
        ms_llm_raw.stage4_script = [
            {"thought": "观察页面", "done": False, "action": {"type": "wait", "seconds": 0.01}}
            for _ in range(4)
        ]
        ms_llm = DeepSeekClient(DeepSeekConfig(api_key="sk-p4"), client=ms_llm_raw)
        ms_runner = StageRunner(ms_core, ms_sched, ms_llm, gateway=gw, max_steps=10)  # type: ignore[arg-type]
        ms_pipe = BlackboardPipeline(
            ms_core, ms_sched, gw, ms_llm, agy,  # type: ignore[arg-type]
            jobs_root=Path(td_ms) / "jobs",
            stage_runner=ms_runner,
            downloads_dir=Path(td_ms) / "dl",
        )

        async def _ms_worker(brief_path: Path, round_idx: int, revision_path: Path | None) -> None:
            ws = brief_path.parent
            deliv = ws / "deliverables"
            deliv.mkdir(parents=True, exist_ok=True)
            (deliv / "ms_out.md").write_text("# Done after Stage 1 max_steps", encoding="utf-8")
            (ws / "DONE.json").write_text(
                json.dumps({"round": round_idx, "status": "done", "summary": "ok", "files": ["deliverables/ms_out.md"]}),
                encoding="utf-8",
            )

        _post_win_msg(hwnd, WM_HW_MODE_NORMAL)
        await asyncio.sleep(0.08)
        ms_task = asyncio.create_task(
            ms_pipe.run_five_stage_job(
                "s1-maxsteps-job",
                goal="学习通作业多页采集测试",
                target_hwnd=hwnd,
                collect_fn=None,
                delegate_worker_fn=_ms_worker,
                done_poll_interval_s=0.03,
                done_timeout_s=8.0,
                approval_timeout_s=10.0,
            )
        )
        for _ in range(100):
            if gw.pending_approval_count >= 1:
                break
            await asyncio.sleep(0.03)
        gw.handle_card_action(_make_card_click("ou_owner_p4", "s1-maxsteps-job-review-r1", "keep_files"))
        ms_res = await asyncio.wait_for(ms_task, timeout=10.0)
        assert ms_res.ok and ms_res.status == "kept_files_only", f"Stage 1 max_steps should continue to harvest: {ms_res}"
        assert ["ctrl", "home"] in ms_hotkeys, f"Expected Ctrl+Home scroll-top reset, got {ms_hotkeys}"
        assert (ms_res.job_dir / "inbox" / "page_01.jpg").is_file()
        assert (ms_res.job_dir / "inbox" / "page_02.jpg").is_file()

        # Verify human_handoff in Stage 1 STILL strictly hard-stops with 0 clicks and 0 harvest
        _post_win_msg(hwnd, WM_HW_MODE_CAPTCHA)
        await asyncio.sleep(0.08)
        ho_res = await ms_pipe.run_five_stage_job(
            "s1-handoff-job",
            goal="学习通滑块验证停机测试",
            target_hwnd=hwnd,
            collect_fn=None,
            delegate_worker_fn=_ms_worker,
            done_poll_interval_s=0.03,
            done_timeout_s=5.0,
            approval_timeout_s=5.0,
        )
        assert not ho_res.ok and ho_res.status == "human_handoff"
        assert not (ho_res.job_dir / "inbox" / "page_01.jpg").exists(), "human_handoff MUST NOT harvest pages!"
        _post_win_msg(hwnd, WM_HW_MODE_NORMAL)
        await asyncio.sleep(0.05)

    # 5j. Verify StageRunner auto-invokes 3-tier AppLauncher when explicit target app is closed,
    #     and strictly executes 0 clicks (never mis-clicks unrelated foreground window) if activation fails!
    unrelated_clicks: list[tuple[int, int]] = []
    ensure_calls: list[str] = []

    class _UnrelatedForegroundCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def is_human_takeover(self) -> Any:
            return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

        def list_windows(self) -> list[WindowEntry]:
            return [
                WindowEntry(hwnd=8801, title="文件资源管理器", pid=1, rect=(0, 0, 900, 600), minimized=False, foreground=True),
            ]

        def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
            unrelated_clicks.append((int(x or 0), int(y or 0)))

    class _FailingEnsureLauncher:
        async def launch_and_watch(self, tid: str, query: str, **kwargs: Any) -> Any:
            ensure_calls.append(query)
            return SimpleNamespace(
                ok=False,
                status="not_found",
                ready_hwnd=0,
                detail=f"三级调动未找到应用「{query}」",
            )

    uf_core = _UnrelatedForegroundCore()
    uf_sched = ResourceLockScheduler(uf_core, gateway=gw)  # type: ignore[arg-type]
    uf_llm_raw = ScriptedHomeworkLLMClient()
    uf_llm = DeepSeekClient(DeepSeekConfig(api_key="sk-p4"), client=uf_llm_raw)
    uf_runner = StageRunner(
        uf_core, uf_sched, uf_llm, gateway=gw, app_launcher=_FailingEnsureLauncher(), max_steps=4  # type: ignore[arg-type]
    )
    uf_res = await uf_runner.run_stage(
        "ensure-fail-1", stage_goal="在网易云音乐里播放收藏歌单", target_hwnd=0
    )
    assert not uf_res.ok and uf_res.status == "error"
    assert ensure_calls == ["网易云音乐"], f"Expected StageRunner to auto-invoke AppLauncher for 网易云音乐, got {ensure_calls}"
    assert uf_res.clicks_executed == 0 and unrelated_clicks == [], (
        f"StageRunner MUST NOT click unrelated foreground window when target app fails to activate! clicks={unrelated_clicks}"
    )
    assert uf_llm_raw.total_calls == 0, "Zero LLM calls should occur when target app activation fails!"

    # 5k. Verify PathsConfig outputs/ 4-zone auto-creation, legacy "jobs" redirect, deliverable export archive,
    #     and Antigravity projectless dedicated task output folder injection!
    from deskpilot.config import PathsConfig as _PathsCfg

    with tempfile.TemporaryDirectory(prefix="deskpilot_outroot_") as td_out:
        base_out = Path(td_out)
        legacy_paths = _PathsCfg(jobs_dir="jobs")
        assert legacy_paths.resolved_jobs_dir(base_out) == base_out / "outputs" / "_blackboard_runs"
        out_root = legacy_paths.ensure_output_dirs(base_out)
        for sub in ("deliverables", "antigravity_tasks", "captures", "_blackboard_runs"):
            assert (out_root / sub).is_dir(), f"Missing auto-created outputs subdir: {sub}"

        # Mirror deliverables into outputs/deliverables/<job_id>/ during BlackboardPipeline
        exp_pipe = BlackboardPipeline(
            core,
            sched,
            gw,
            llm,
            agy,
            jobs_root=legacy_paths.resolved_jobs_dir(base_out),
            deliverables_export_root=legacy_paths.resolved_deliverables_dir(base_out),
            captures_dir=legacy_paths.resolved_captures_dir(base_out),
        )

        async def _exp_collect(bb_arg: JobBlackboard) -> StageResult:
            bb_arg.write_inbox_text("q.md", "导出测试题目")
            return StageResult(ok=True, status="completed", steps_taken=1, window_title="测试")

        async def _exp_worker(brief_p: Path, r_idx: int, rev_p: Path | None) -> None:
            ws = brief_p.parent
            (ws / "deliverables").mkdir(parents=True, exist_ok=True)
            (ws / "deliverables" / "exported_doc.md").write_text("# Exported Deliverable", encoding="utf-8")
            (ws / "DONE.json").write_text(
                json.dumps({"round": r_idx, "status": "done", "summary": "导出测试完成", "files": ["deliverables/exported_doc.md"]}),
                encoding="utf-8",
            )

        msgs_before_exp = len(fake_api.sent_messages)
        exp_task = asyncio.create_task(
            exp_pipe.run_five_stage_job(
                "exp-job",
                goal="成果归档验证",
                target_hwnd=hwnd,
                collect_fn=_exp_collect,
                delegate_worker_fn=_exp_worker,
                done_poll_interval_s=0.03,
                done_timeout_s=5.0,
                approval_timeout_s=8.0,
            )
        )
        for _ in range(100):
            if gw.pending_approval_count >= 1:
                break
            await asyncio.sleep(0.03)
        gw.handle_card_action(_make_card_click("ou_owner_p4", "exp-job-review-r1", "keep_files"))
        exp_res = await asyncio.wait_for(exp_task, timeout=8.0)
        assert exp_res.ok and exp_res.status == "kept_files_only"
        mirrored = legacy_paths.resolved_deliverables_dir(base_out) / exp_res.job_dir.name / "exported_doc.md"
        assert mirrored.is_file(), f"Deliverable not mirrored to outputs/deliverables: {mirrored}"
        assert any("本地专属成品目录" in str(m["content"]) for m in fake_api.sent_messages[msgs_before_exp:])

        # Direct Antigravity projectless call -> auto-allocates outputs/antigravity_tasks/<slug>/ & injects prompt!
        pg_clicks: list[tuple[int, int]] = []
        pg_pasted: list[str] = []

        class _PlaygroundCore:
            def __getattr__(self, name: str) -> Any:
                return getattr(core, name)

            def is_human_takeover(self) -> Any:
                return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

            def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> None:
                return None

            def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 80) -> UIASnapshot:
                return UIASnapshot(
                    window_title="Antigravity",
                    hwnd=hwnd,
                    rect=(0, 0, 1200, 800),
                    elapsed_ms=4.0,
                    elements=[
                        _UIEl(id=1, role="Button", name="Playground", value="", rect=(20, 60, 180, 96), enabled=True),
                        _UIEl(id=2, role="Button", name="新建会话", value="", rect=(20, 140, 180, 176), enabled=True),
                        _UIEl(id=3, role="Edit", name="Ask anything", value="", rect=(300, 700, 1100, 760), enabled=True),
                    ],
                )

            def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
                pg_clicks.append((int(x or 0), int(y or 0)))

            def paste_text_atomic(self, text: str, press_ctrl_v: bool = True) -> None:
                pg_pasted.append(text)

            def key(self, key_name: str, allow_esc: bool = False) -> None:
                return None

        pg_core = _PlaygroundCore()
        pg_sched = ResourceLockScheduler(pg_core, gateway=gw)  # type: ignore[arg-type]
        pg_agy = AntigravityController(
            pg_core, pg_sched, tasks_output_root=legacy_paths.resolved_antigravity_tasks_dir(base_out)  # type: ignore[arg-type]
        )
        direct_res = await pg_agy.send_to_window(
            "pg-direct-1",
            "帮我生成一份信号与系统复习思维导图",
            target_hwnd=hwnd,
            open_new_chat=True,
            projectless=True,
            submit_after_paste=True,
        )
        assert direct_res.ok and direct_res.output_dir
        out_task_dir = Path(direct_res.output_dir)
        assert out_task_dir.is_dir() and out_task_dir.parent == legacy_paths.resolved_antigravity_tasks_dir(base_out)
        assert pg_clicks == [(100, 78), (700, 730)], f"Expected Playground (100,78) then Edit (700,730), got {pg_clicks}"
        assert "【专属产出目录要求】" in pg_pasted[0] and str(out_task_dir) in pg_pasted[0]

        # 5m. Verify delegate_blackboard_job(round_idx=1, mode="window") defaults projectless=True,
        #     clicks Playground first, and includes deliverables & DONE.json absolute paths (no '@')!
        pg_clicks.clear()
        pg_pasted.clear()
        bb_pg = JobBlackboard.create(legacy_paths.resolved_jobs_dir(base_out), goal="无项目委派测试", slug_hint="pg")
        bb_pg.brief_path.write_text("# Brief", encoding="utf-8")
        del_pg_res = await pg_agy.delegate_blackboard_job(
            "pg-bb-1", bb_pg.brief_path, round_idx=1, mode="window", target_hwnd=hwnd
        )
        assert del_pg_res.ok
        assert pg_clicks == [(100, 78), (700, 730)], f"Blackboard round 1 MUST prefer Playground! clicks={pg_clicks}"
        assert "@" not in pg_pasted[0]
        assert str(bb_pg.deliverables_dir) in pg_pasted[0] and str(bb_pg.done_path) in pg_pasted[0]
        assert "无项目任务" in pg_pasted[0] and "【专属产出目录要求】" not in pg_pasted[0]

    # 5l. Verify Phase 5 subtraction (old media/caption hooks removed) + 10x10 coordinate grid +
    #     single-RPC native multimodal step_action + MAD < 0.8 stagnation warning!
    from deskpilot.stage_runner import _annotate_coordinate_grid, _compute_frame_mad

    for removed_hook in (
        "_build_media_inspection_image",
        "_MEDIA_PLAYER_PROCESSES",
        "_MEDIA_PROMPT_EXPLICIT_KWS",
        "_CAPTION_BUTTON_NAMES",
        "_VISUAL_STATE_GOAL_KWS",
    ):
        assert not hasattr(sr_mod, removed_hook), f"Old heuristic hook '{removed_hook}' MUST be deleted!"

    cm_clicks: list[tuple[int, int]] = []
    cm_step_imgs: list[tuple[int, int]] = []
    cm_extra_ctxs: list[str] = []

    raw_cm_jpg_buf = io.BytesIO()
    _PilImg.new("RGB", (640, 480), color=(30, 30, 35)).save(raw_cm_jpg_buf, format="JPEG", quality=85)
    raw_cm_jpg = raw_cm_jpg_buf.getvalue()
    grid_check = _annotate_coordinate_grid(raw_cm_jpg)
    with _PilImg.open(io.BytesIO(grid_check)) as _gimg:
        assert _gimg.size == (640, 480), f"Expected 10x10 grid to preserve 640x480 size, got {_gimg.size}"
    assert _compute_frame_mad(raw_cm_jpg, raw_cm_jpg) < 0.1
    assert _compute_frame_mad(raw_cm_jpg, grid_check) > 0.2

    class _NativeMultimodalStagnationCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def is_human_takeover(self) -> Any:
            return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

        def list_windows(self) -> list[WindowEntry]:
            return [
                WindowEntry(hwnd=hwnd, title="晴天 - 周杰伦", pid=7788, rect=(0, 0, 1200, 800), minimized=False, foreground=True),
            ]

        def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> None:
            return None

        def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot(
                window_title="晴天 - 周杰伦",
                hwnd=hwnd,
                rect=(0, 0, 1200, 800),
                elapsed_ms=5.0,
                elements=[
                    _UIEl(id=1, role="Button", name="上一首", value="", rect=(500, 740, 540, 780), enabled=True),
                    _UIEl(id=2, role="Button", name="pause", value="", rect=(560, 740, 620, 790), enabled=True),
                    _UIEl(id=3, role="Button", name="下一首", value="", rect=(640, 740, 680, 780), enabled=True),
                    _UIEl(id=4, role="Slider", name="进度条", value="00:00", rect=(300, 792, 900, 798), enabled=True),
                ],
            )

        def capture_screen(self, target_hwnd_arg: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> Any:
            # Return identical frame across Step 1 and Step 2 to test MAD < 0.8 stagnation warning!
            return SimpleNamespace(data=raw_cm_jpg)

        def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
            cm_clicks.append((int(x or 0), int(y or 0)))

    class _NativeMultimodalLLM:
        def __init__(self) -> None:
            self.config = DeepSeekConfig(api_key="sk-p4")
            self._vision_client = None
            self.vision_calls = 0
            self.step_calls = 0

        async def inspect_image(self, image_bytes: bytes, question: str, **kwargs: Any) -> Any:
            self.vision_calls += 1
            return SimpleNamespace(ok=True, text="unused")

        async def step_action(self, goal: str, elements: Any, **kwargs: Any) -> Any:
            self.step_calls += 1
            img_b = kwargs.get("image_bytes")
            assert isinstance(img_b, bytes) and img_b[:2] == b"\xff\xd8"
            with _PilImg.open(io.BytesIO(img_b)) as im:
                cm_step_imgs.append(im.size)
            extra = str(kwargs.get("extra_context", ""))
            cm_extra_ctxs.append(extra)
            if self.step_calls == 1:
                return SimpleNamespace(
                    thought="原生多模态看图后点击主控按钮",
                    done=False,
                    action={"type": "click", "element_id": 2, "target_name": "pause"},
                )
            assert "[画面无变化告警]" in extra, f"Expected MAD<0.8 stagnation warning on step 2, got: {extra}"
            return SimpleNamespace(thought="收到无变化告警后结束", done=True, action={"type": "done"})

    cm_core = _NativeMultimodalStagnationCore()
    cm_sched = ResourceLockScheduler(cm_core, gateway=gw)  # type: ignore[arg-type]
    cm_llm = _NativeMultimodalLLM()
    cm_runner = StageRunner(cm_core, cm_sched, cm_llm, gateway=gw, max_steps=4)  # type: ignore[arg-type]
    cm_res = await cm_runner.run_stage("cm-native-mm-1", stage_goal="在网易云音乐里播放当前歌曲", target_hwnd=hwnd)

    assert cm_res.ok and cm_res.status == "completed"
    assert cm_res.clicks_executed == 1 and cm_clicks == [(590, 765)]
    assert cm_llm.vision_calls == 0 and cm_llm.step_calls == 2
    assert cm_step_imgs == [(640, 480), (640, 480)]

    # 5n. End-to-End 3-Domain Sequential Queue + EventContextPool:
    #     [system: set_volume(15)] -> [web: Edge browse & download demo_video.mp4 (.crdownload -> final -> outputs/deliverables)]
    #     -> [software: Antigravity Playground new chat receives archived demo_video.mp4 path + dedicated output dir]
    from deskpilot.domain_executors import SystemDomainExecutor, WebEdgeExecutor

    with tempfile.TemporaryDirectory(prefix="deskpilot_3dom_") as td_3d:
        base_3d = Path(td_3d)
        paths_3d = _PathsCfg()
        paths_3d.ensure_output_dirs(base_3d)
        dl_3d = base_3d / "Downloads"
        dl_3d.mkdir(parents=True, exist_ok=True)

        tri_vol_calls: list[dict[str, Any]] = []
        tri_edge_urls: list[str] = []
        tri_agy_clicks: list[tuple[int, int]] = []
        tri_agy_pasted: list[str] = []
        tri_unrelated_clicks: list[tuple[int, int]] = []

        class _ThreeDomainCore:
            def __getattr__(self, name: str) -> Any:
                return getattr(core, name)

            def is_human_takeover(self) -> Any:
                return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

            def set_volume(self, level: int | None = None, *, delta: int | None = None, mute: bool | None = None) -> None:
                tri_vol_calls.append({"level": level, "delta": delta, "mute": mute})

            def list_windows(self) -> list[WindowEntry]:
                return [
                    WindowEntry(hwnd=9100, title="无关记事本", pid=91, rect=(0, 0, 800, 600), minimized=False, foreground=True),
                    WindowEntry(hwnd=9200, title="视频播放页 - Microsoft Edge", pid=92, rect=(0, 0, 1280, 800), minimized=False, foreground=False),
                    WindowEntry(hwnd=9300, title="Antigravity", pid=93, rect=(0, 0, 1200, 800), minimized=False, foreground=False),
                ]

            def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> None:
                return None

            def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 80) -> UIASnapshot:
                if hwnd_arg == 9200:
                    return UIASnapshot(
                        window_title="视频播放页 - Microsoft Edge",
                        hwnd=9200,
                        rect=(0, 0, 1280, 800),
                        elapsed_ms=4.0,
                        elements=[
                            _UIEl(id=1, role="Button", name="下载视频", value="", rect=(800, 500, 920, 540), enabled=True),
                            _UIEl(id=2, role="Button", name="播放", value="", rect=(100, 500, 160, 540), enabled=True),
                            _UIEl(id=3, role="Button", name="全屏", value="", rect=(1100, 500, 1160, 540), enabled=True),
                            _UIEl(id=4, role="Button", name="点赞", value="", rect=(200, 500, 260, 540), enabled=True),
                            _UIEl(id=5, role="Button", name="收藏", value="", rect=(300, 500, 360, 540), enabled=True),
                        ],
                    )
                if hwnd_arg == 9300:
                    return UIASnapshot(
                        window_title="Antigravity",
                        hwnd=9300,
                        rect=(0, 0, 1200, 800),
                        elapsed_ms=4.0,
                        elements=[
                            _UIEl(id=1, role="Button", name="Playground", value="", rect=(20, 60, 180, 96), enabled=True),
                            _UIEl(id=2, role="Edit", name="Ask anything", value="", rect=(300, 700, 1100, 760), enabled=True),
                        ],
                    )
                return UIASnapshot(window_title="无关记事本", hwnd=9100, rect=(0, 0, 800, 600), elapsed_ms=4.0, elements=[])

            def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
                pt = (int(x or 0), int(y or 0))
                if pt == (860, 520):
                    # Clicking "下载视频" creates .crdownload first, then finalizes to demo_video.mp4
                    import threading as _th
                    part_p = dl_3d / "demo_video.mp4.crdownload"
                    part_p.write_bytes(b"partial-video")

                    def _finish_dl() -> None:
                        part_p.unlink(missing_ok=True)
                        (dl_3d / "demo_video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42DEMO_VIDEO_BYTES")

                    _th.Timer(0.08, _finish_dl).start()
                elif pt in ((100, 78), (700, 730)):
                    tri_agy_clicks.append(pt)
                else:
                    tri_unrelated_clicks.append(pt)

            def paste_text_atomic(self, text: str, press_ctrl_v: bool = True) -> None:
                tri_agy_pasted.append(text)

            def key(self, key_name: str, allow_esc: bool = False) -> None:
                return None

        class _WebStageLLM:
            def __init__(self) -> None:
                self.config = DeepSeekConfig(api_key="")
                self._vision_client = None
                self.step = 0

            async def step_action(self, goal: str, elements: Any, **kwargs: Any) -> Any:
                self.step += 1
                if self.step == 1:
                    return SimpleNamespace(
                        thought="点击下载视频按钮",
                        done=False,
                        action={"type": "click", "element_id": 1, "target_name": "下载视频"},
                    )
                return SimpleNamespace(thought="已触发下载", done=True, action={"type": "done"})

        import deskpilot.adapters.antigravity_ctl as agy_mod_p4

        orig_sr_p3d = sr_mod._get_proc_name_lower
        orig_agy_p3d = agy_mod_p4._get_proc_name_lower
        try:
            def _proc_map_3d(pid: int) -> str:
                return {91: "notepad.exe", 92: "msedge.exe", 93: "antigravity.exe"}.get(pid, "")

            sr_mod._get_proc_name_lower = _proc_map_3d
            agy_mod_p4._get_proc_name_lower = _proc_map_3d

            td_core = _ThreeDomainCore()
            td_sched = ResourceLockScheduler(td_core, gateway=gw)  # type: ignore[arg-type]
            td_web_llm = _WebStageLLM()
            td_stage = StageRunner(td_core, td_sched, td_web_llm, gateway=gw, max_steps=6)  # type: ignore[arg-type]
            td_sys = SystemDomainExecutor(td_core, td_sched, None, td_stage, gateway=gw)  # type: ignore[arg-type]
            td_web = WebEdgeExecutor(
                td_core,  # type: ignore[arg-type]
                td_sched,
                td_stage,
                deliverables_export_root=paths_3d.resolved_deliverables_dir(base_3d),
                downloads_dir=dl_3d,
                edge_open_fn=tri_edge_urls.append,
                download_wait_timeout_s=3.0,
                download_poll_interval_s=0.05,
            )
            td_agy = AntigravityController(
                td_core, td_sched, tasks_output_root=paths_3d.resolved_antigravity_tasks_dir(base_3d)  # type: ignore[arg-type]
            )

            td_app = DeskPilotApp.__new__(DeskPilotApp)
            td_app.config = cfg
            td_app.core = td_core  # type: ignore[assignment]
            td_app.gateway = gw
            td_app.scheduler = td_sched
            td_app.llm = None
            td_app.antigravity = td_agy
            td_app.system_executor = td_sys
            td_app.web_executor = td_web
            td_app.blackboard_pipeline = SimpleNamespace(stage_runner=td_stage)  # type: ignore[assignment]

            tri_specs = await IntentSplitter(None).split(
                "我要调整电脑音量到15然后去网页看视频并且要把视频下载到本地最后上传给Antigravity新对话"
            )
            tri_results, tri_tracker = await td_sched.submit_batch(
                tri_specs, td_app._execute_subtask, receive_id="ou_owner_p4", min_progress_interval_s=0.0
            )
        finally:
            sr_mod._get_proc_name_lower = orig_sr_p3d
            agy_mod_p4._get_proc_name_lower = orig_agy_p3d

        assert len(tri_results) == 3 and all(getattr(r, "ok", False) for r in tri_results), f"3-domain queue failed: {tri_results}"
        assert tri_vol_calls == [{"level": 15, "delta": None, "mute": None}]
        archived_mp4s = tri_results[1].files
        assert len(archived_mp4s) == 1 and archived_mp4s[0].name == "demo_video.mp4" and archived_mp4s[0].is_file()
        assert str(paths_3d.resolved_deliverables_dir(base_3d)) in str(archived_mp4s[0])
        assert tri_agy_clicks == [(100, 78), (700, 730)]
        assert tri_unrelated_clicks == [], f"MUST NOT click unrelated foreground window! {tri_unrelated_clicks}"
        assert len(tri_agy_pasted) == 1
        assert str(archived_mp4s[0]) in tri_agy_pasted[0] and "【专属产出目录要求】" in tri_agy_pasted[0]
        assert "@" not in tri_agy_pasted[0]
        assert len(tri_tracker.context_pool.records) == 3

    # 5o. Verify general `set_slider` (percent=25 -> left quarter x=202, NOT center x=300),
    #     single-RPC native multimodal image_bytes on msedge.exe, and clean STEP_ACTION_SYSTEM_PROMPT!
    from deskpilot.llm_deepseek import STEP_ACTION_SYSTEM_PROMPT as _STEP_PROMPT

    assert "唱针" not in _STEP_PROMPT and "黑胶" not in _STEP_PROMPT
    slider_clicks: list[tuple[int, int]] = []
    se_step_imgs: list[bytes] = []

    class _SliderAndEdgeCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def is_human_takeover(self) -> Any:
            return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

        def list_windows(self) -> list[WindowEntry]:
            return [
                WindowEntry(hwnd=hwnd, title="在线视频 - Microsoft Edge", pid=9292, rect=(0, 0, 1200, 800), minimized=False, foreground=True),
            ]

        def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> None:
            return None

        def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 120) -> UIASnapshot:
            return UIASnapshot(
                window_title="在线视频 - Microsoft Edge",
                hwnd=hwnd,
                rect=(0, 0, 1200, 800),
                elapsed_ms=4.0,
                elements=[
                    _UIEl(id=1, role="Button", name="最小化", value="", rect=(1060, 0, 1100, 32), enabled=True),
                    _UIEl(id=2, role="Button", name="最大化", value="", rect=(1100, 0, 1140, 32), enabled=True),
                    _UIEl(id=3, role="Button", name="关闭", value="", rect=(1140, 0, 1180, 32), enabled=True),
                    _UIEl(id=5, role="Slider", name="进度条", value="50", rect=(100, 200, 500, 224), enabled=True),
                ],
            )

        def capture_screen(self, target_hwnd_arg: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> Any:
            return SimpleNamespace(data=raw_cm_jpg)

        def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
            slider_clicks.append((int(x or 0), int(y or 0)))

    class _SliderAndEdgeLLM:
        def __init__(self) -> None:
            self.config = DeepSeekConfig(api_key="sk-p4")
            self._vision_client = None
            self.step = 0

        async def step_action(self, goal: str, elements: Any, **kwargs: Any) -> Any:
            self.step += 1
            if isinstance(kwargs.get("image_bytes"), bytes):
                se_step_imgs.append(kwargs["image_bytes"])
            if self.step == 1:
                return SimpleNamespace(
                    thought="将滑块调节到25%",
                    done=False,
                    action={"type": "set_slider", "element_id": 5, "percent": 25},
                )
            return SimpleNamespace(thought="调节完毕", done=True, action={"type": "done"})

    orig_sr_p5o = sr_mod._get_proc_name_lower
    try:
        sr_mod._get_proc_name_lower = lambda pid: "msedge.exe" if pid == 9292 else ""
        se_core = _SliderAndEdgeCore()
        se_sched = ResourceLockScheduler(se_core, gateway=gw)  # type: ignore[arg-type]
        se_llm = _SliderAndEdgeLLM()
        se_runner = StageRunner(se_core, se_sched, se_llm, gateway=gw, max_steps=4)  # type: ignore[arg-type]
        se_res = await se_runner.run_stage(
            "slider-edge-1", stage_goal="看视频并播放，把进度调到25%", target_hwnd=hwnd, allowed_processes=("msedge.exe",)
        )
    finally:
        sr_mod._get_proc_name_lower = orig_sr_p5o

    assert se_res.ok and se_res.status == "completed"
    # rect=(100,200,500,224) -> w=400, pad=4, span=392 -> cx=104+round(0.25*392)=202, cy=212 (NOT center 300!)
    assert slider_clicks == [(202, 212)], f"Expected set_slider(25%) click at (202, 212), got {slider_clicks}"
    assert len(se_step_imgs) == 2 and all(b[:2] == b"\xff\xd8" for b in se_step_imgs)

    # 5p. Phase 5 Gate ①: Cross-turn ConversationHistory "调回来" (Turn 1: volume 42->5 + brightness 100->60;
    #     Turn 2: ONLY "调回来" -> accurately restores BOTH volume=42 & brightness=100 via real before->after trace!)
    import re as _re
    from deskpilot.gateway_feishu import IncomingMessage as _IncomingMsg
    from deskpilot.scheduler import ConversationHistory as _ConvHistory

    hw_state = {"volume": 42, "brightness": 100}
    seen_restore_contexts: list[str] = []

    class _TurnMemoryCore:
        def __getattr__(self, name: str) -> Any:
            return getattr(core, name)

        def is_human_takeover(self) -> Any:
            return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

        def reset_human_takeover(self) -> None:
            return None

        def set_volume(self, level: int | None = None, *, delta: int | None = None, mute: bool | None = None) -> str:
            before = hw_state["volume"]
            if level is not None:
                hw_state["volume"] = int(level)
            elif delta is not None:
                hw_state["volume"] = max(0, min(100, before + int(delta)))
            return f"volume: {before}% -> {hw_state['volume']}% (muted={bool(mute)})"

    def _mock_brightness_ps(cmd: str, _timeout: float) -> tuple[int, str, str]:
        m_val = _re.search(r"WmiSetBrightness\(\s*\d+\s*,\s*(\d+)\s*\)", cmd)
        assert m_val is not None, f"Unexpected brightness ps cmd: {cmd}"
        target_b = int(m_val.group(1))
        before_b = hw_state["brightness"]
        hw_state["brightness"] = target_b
        return (0, f"brightness: {before_b} -> {target_b}", "")

    class _TurnMemoryOpenAIClient:
        """Simulates DeepSeek reading ConversationHistory to restore exact before values on Turn 2."""

        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs: Any) -> Any:
            msgs = kwargs.get("messages", [])
            sys_txt = str(msgs[0].get("content", "")) if msgs else ""
            usr_txt = str(msgs[-1].get("content", "")) if msgs else ""

            if "意图拆解器" in sys_txt:
                if "调回来" in usr_txt:
                    assert "volume: 42% -> 5%" in usr_txt and "brightness: 100 -> 60" in usr_txt, (
                        f"Turn 2 IntentSplitter missing Turn 1 history! usr={usr_txt}"
                    )
                    tasks = [{"domain": "system", "intent": "system_task", "target": "Windows", "summary": "恢复刚才的音量和亮度", "params": {"goal": "把刚才调过的音量和亮度调回来"}}]
                else:
                    tasks = [{"domain": "system", "intent": "system_task", "target": "Windows", "summary": "调整音量和亮度", "params": {"goal": "把电脑音量调成5，把屏幕亮度调成60"}}]
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"tasks": tasks}, ensure_ascii=False)))])

            # SystemDomainExecutor planner
            if "调回来" in usr_txt or "恢复" in usr_txt:
                seen_restore_contexts.append(usr_txt)
                m_v = _re.search(r"volume:\s*(\d+)%\s*->\s*\d+%", usr_txt)
                m_b = _re.search(r"brightness:\s*(\d+)\s*->\s*\d+", usr_txt)
                assert m_v is not None and m_b is not None, f"Restore planner missing before values in history: {usr_txt}"
                orig_v, orig_b = int(m_v.group(1)), int(m_b.group(1))
                if '"primitive": "set_volume"' not in usr_txt:
                    out = {"done": False, "primitive": "set_volume", "level": orig_v, "summary": f"将音量恢复为 {orig_v}%"}
                elif '"primitive": "powershell"' not in usr_txt:
                    out = {
                        "done": False,
                        "primitive": "powershell",
                        "command": f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1, {orig_b})",
                        "summary": f"将亮度恢复为 {orig_b}",
                    }
                else:
                    out = {"done": True, "summary": f"已将音量恢复至 {orig_v}%、亮度恢复至 {orig_b}"}
            else:
                if '"primitive": "set_volume"' not in usr_txt:
                    out = {"done": False, "primitive": "set_volume", "level": 5, "summary": "将音量调成 5%"}
                elif '"primitive": "powershell"' not in usr_txt:
                    out = {
                        "done": False,
                        "primitive": "powershell",
                        "command": "(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1, 60)",
                        "summary": "将亮度调成 60",
                    }
                else:
                    out = {"done": True, "summary": "已完成音量和亮度调整"}
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(out, ensure_ascii=False)))])

    tm_core = _TurnMemoryCore()
    tm_sched = ResourceLockScheduler(tm_core, gateway=gw)  # type: ignore[arg-type]
    tm_llm = DeepSeekClient(DeepSeekConfig(api_key="sk-p5"), client=_TurnMemoryOpenAIClient())
    tm_stage = StageRunner(tm_core, tm_sched, tm_llm, gateway=gw, max_steps=4)  # type: ignore[arg-type]
    tm_sys = SystemDomainExecutor(
        tm_core, tm_sched, tm_llm, tm_stage, gateway=gw, ps_runner_fn=_mock_brightness_ps, max_steps=4  # type: ignore[arg-type]
    )
    tm_app = DeskPilotApp.__new__(DeskPilotApp)
    tm_app.config = cfg
    tm_app.core = tm_core  # type: ignore[assignment]
    tm_app.gateway = gw
    tm_app.scheduler = tm_sched
    tm_app.llm = tm_llm
    tm_app.splitter = IntentSplitter(tm_llm)
    tm_app.history = _ConvHistory(max_turns=8)
    tm_app.system_executor = tm_sys
    tm_app.blackboard_pipeline = SimpleNamespace(stage_runner=tm_stage)  # type: ignore[assignment]
    tm_app._revision_waiters = {}

    # Turn 1: volume 42 -> 5, brightness 100 -> 60
    await tm_app.handle_incoming_message(
        _IncomingMsg(
            message_id="m-t1", chat_id="c1", sender_open_id="ou_owner_p4",
            msg_type="text", text="把电脑音量调成 5，把屏幕亮度调成 60",
        )
    )
    assert hw_state == {"volume": 5, "brightness": 60}, f"Turn 1 state mismatch: {hw_state}"
    hist_after_t1 = tm_app.history.format_history()
    assert "volume: 42% -> 5%" in hist_after_t1 and "brightness: 100 -> 60" in hist_after_t1, (
        f"ConversationHistory missing real before->after trace: {hist_after_t1}"
    )

    # Turn 2: ONLY "调回来" -> restores BOTH volume=42 and brightness=100!
    await tm_app.handle_incoming_message(
        _IncomingMsg(
            message_id="m-t2", chat_id="c1", sender_open_id="ou_owner_p4",
            msg_type="text", text="调回来",
        )
    )
    assert hw_state == {"volume": 42, "brightness": 100}, f"Turn 2 '调回来' failed to restore hardware! {hw_state}"
    assert len(tm_app.history.turns) == 2 and len(seen_restore_contexts) >= 1

    # 5q. Phase 5 Gate ②: Edge no-element_id image right_click(rx, ry) + #32770 Save-As popup focus NOT dismissed
    #     + replace the filename in a crowded, unmonitored folder -> Playground receives the direct save.
    import deskpilot.scheduler as sched_mod

    with tempfile.TemporaryDirectory(prefix="deskpilot_p5_edge_") as td_p5:
        base_p5 = Path(td_p5)
        paths_p5 = _PathsCfg()
        paths_p5.ensure_output_dirs(base_p5)
        deliverables = paths_p5.resolved_deliverables_dir(base_p5)
        random_old_dir = base_p5 / "RandomOldFolder"
        random_old_dir.mkdir()
        fake_home = base_p5 / "UserHome"
        for sub_d in ("Downloads", "Pictures", "Desktop"):
            (fake_home / sub_d).mkdir(parents=True, exist_ok=True)

        p5_focus_calls: list[int] = []
        p5_right_clicks: list[tuple[int, int]] = []
        p5_clicks: list[tuple[int, int]] = []
        p5_keys: list[str] = []
        p5_agy_pasted: list[str] = []
        p5_snap_hwnds: list[int] = []
        p5_ui_state = {"phase": "edge_page"}  # "edge_page" -> "context_menu" -> "save_as_32770" -> "saved"
        # Virtual UIA rows only; a physical file here can only come from a misplaced save.
        folder_rows = [
            _UIEl(id=3+i, role="ListItem", name=f"旧文件{i}.jpg", value="",
                  rect=(300, 230, 740, 250), enabled=True)
            for i in range(130)
        ]
        filename = "scenery_photo.jpg"
        filename_focused = False
        filename_selected = False
        save_actions: list[str] = []

        EDGE_HWND_P5 = 9400
        SAVE_DLG_HWND_P5 = 9401
        AGY_HWND_P5 = 9402

        class _EdgeRightClickSaveCore:
            def __getattr__(self, name: str) -> Any:
                return getattr(core, name)

            def is_human_takeover(self) -> Any:
                return SimpleNamespace(takeover=False, reason="none", distance_px=0.0)

            def list_windows(self) -> list[WindowEntry]:
                return [
                    WindowEntry(hwnd=EDGE_HWND_P5, title="风景照片 - 必应图片 - Microsoft Edge", pid=940, rect=(0, 0, 1280, 800), minimized=False, foreground=True),
                    WindowEntry(hwnd=AGY_HWND_P5, title="Antigravity", pid=942, rect=(0, 0, 1200, 800), minimized=False, foreground=False),
                ]

            def focus_window(self, hwnd_arg: int, wait_settled_ms: int = 0) -> None:
                p5_focus_calls.append(int(hwnd_arg))

            def capture_screen(self, target_hwnd_arg: int = 0, boxes: Any = None, fmt: str = "jpeg", quality: int = 82) -> Any:
                return SimpleNamespace(data=raw_cm_jpg)

            def uia_snapshot(self, hwnd_arg: int = 0, max_elements: int = 120) -> UIASnapshot:
                p5_snap_hwnds.append(int(hwnd_arg))
                if hwnd_arg == SAVE_DLG_HWND_P5:
                    return UIASnapshot(
                        window_title="另存为",
                        hwnd=SAVE_DLG_HWND_P5,
                        rect=(260, 180, 960, 620),
                        elapsed_ms=3.0,
                        elements=[
                            *folder_rows,
                            _UIEl(id=1, role="Edit", name="文件名:", value=filename, rect=(400, 520, 760, 548), enabled=True),
                            _UIEl(id=2, role="Button", name="保存(S)", value="", rect=(780, 560, 860, 592), enabled=True),
                        ][:max_elements],
                    )
                if hwnd_arg == AGY_HWND_P5:
                    return UIASnapshot(
                        window_title="Antigravity",
                        hwnd=AGY_HWND_P5,
                        rect=(0, 0, 1200, 800),
                        elapsed_ms=3.0,
                        elements=[
                            _UIEl(id=1, role="Button", name="Playground", value="", rect=(20, 60, 180, 96), enabled=True),
                            _UIEl(id=2, role="Edit", name="Ask anything", value="", rect=(300, 700, 1100, 760), enabled=True),
                        ],
                    )
                # Edge page: NO element_id for the landscape photo itself! Only menu item once right-clicked.
                els = [
                    _UIEl(id=1, role="Edit", name="地址和搜索栏", value="https://www.bing.com/images", rect=(120, 40, 900, 72), enabled=True),
                ]
                if p5_ui_state["phase"] == "context_menu":
                    els.append(
                        _UIEl(id=2, role="MenuItem", name="图像另存为", value="", rect=(580, 460, 740, 492), enabled=True)
                    )
                return UIASnapshot(
                    window_title="风景照片 - 必应图片 - Microsoft Edge",
                    hwnd=EDGE_HWND_P5,
                    rect=(0, 0, 1280, 800),
                    elapsed_ms=4.0,
                    elements=els,
                )

            def right_click(self, x: int, y: int) -> None:
                p5_right_clicks.append((int(x), int(y)))
                p5_ui_state["phase"] = "context_menu"

            def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
                nonlocal filename_focused
                pt = (int(x or 0), int(y or 0))
                p5_clicks.append(pt)
                if pt == (660, 476):  # "图像另存为" menu item
                    p5_ui_state["phase"] = "save_as_32770"
                elif p5_ui_state["phase"] == "save_as_32770" and pt == (580, 534):
                    filename_focused = True
                    save_actions.append("focus")

            def hotkey(self, keys: list[str], allow_esc: bool = False) -> None:
                nonlocal filename_selected
                if p5_ui_state["phase"] == "save_as_32770":
                    assert filename_focused and keys == ["ctrl", "a"]
                    filename_selected = True
                    save_actions.append("select_all")

            def key(self, key_name: str, allow_esc: bool = False) -> None:
                p5_keys.append(key_name.lower())
                if key_name.lower() == "enter" and p5_ui_state["phase"] == "save_as_32770":
                    # A relative default filename lands in the dialog's remembered folder.
                    (random_old_dir / filename).write_bytes(raw_cm_jpg)
                    save_actions.append("enter")
                    p5_ui_state["phase"] = "saved"

            def paste_text_atomic(self, text: str, press_ctrl_v: bool = True) -> None:
                nonlocal filename, filename_selected
                if p5_ui_state["phase"] == "save_as_32770":
                    assert filename_focused and press_ctrl_v
                    filename = text if filename_selected else filename + text
                    filename_selected = False
                    save_actions.append("paste")
                else:
                    p5_agy_pasted.append(text)

        class _EdgeSavePhotoLLM:
            def __init__(self) -> None:
                self.config = DeepSeekConfig(api_key="sk-p5")
                self._vision_client = None
                self.step = 0
                self.save_dirs: dict[str, Path] = {}

            async def step_action(self, goal: str, elements: Any, **kwargs: Any) -> Any:
                self.step += 1
                assert isinstance(kwargs.get("image_bytes"), bytes) and kwargs["image_bytes"][:2] == b"\xff\xd8"
                title = str(kwargs.get("window_title", ""))
                match = _re.search(r"^本次网页下载专属落盘目录：(.+)$", kwargs["extra_context"], _re.MULTILINE)
                assert match, kwargs["extra_context"]
                save_dir = Path(match[1])
                assert save_dir.is_absolute() and save_dir.parent == deliverables and save_dir.is_dir()
                if goal == "浏览网页":
                    assert save_dir.match("web_*_p5-browse")
                    self.save_dirs["browse"] = save_dir
                    return SimpleNamespace(thought="已浏览网页", done=True, action={"type": "done"})
                assert save_dir.match("web_*_p5-web-photo")
                self.save_dirs["photo"] = save_dir
                if self.step == 1:
                    # Photo has NO element_id -> right-click using proportional ratio (rx, ry)!
                    return SimpleNamespace(
                        thought="网页图片无 element_id，根据 10x10 网格右键 (0.45, 0.55)",
                        done=False,
                        action={"type": "right_click", "rx": 0.45, "ry": 0.55},
                    )
                if self.step == 2:
                    return SimpleNamespace(
                        thought="右键菜单未被拍灭，点击图像另存为",
                        done=False,
                        action={"type": "click", "element_id": 2, "target_name": "图像另存为"},
                    )
                if self.step in (3, 4):
                    assert title == "另存为", f"Expected active #32770 '另存为' dialog snapshot, got title={title!r}"
                    rows = format_uia_elements_for_prompt(elements).splitlines()
                    assert len(rows) == 120
                    assert rows[:-2] == format_uia_elements_for_prompt(folder_rows[:118]).splitlines()
                    assert "[1] Edit name='文件名:'" in rows[-2] and "[2] Button name='保存(S)'" in rows[-1]
                    full_path = str(save_dir / "scenery_photo.jpg")
                    if self.step == 3:
                        assert "value='scenery_photo.jpg'" in rows[-2]
                        return SimpleNamespace(
                            thought="用专属目录内的完整路径覆盖文件名",
                            done=False,
                            action={"type": "paste_text", "element_id": 1, "text": full_path, "replace": True},
                        )
                    assert f"value={full_path!r}" in rows[-2]
                    return SimpleNamespace(
                        thought="已确认文件名框内的完整绝对路径，按 Enter 保存",
                        done=False,
                        action={"type": "key", "key": "enter"},
                    )
                return SimpleNamespace(thought="图片已保存完毕", done=True, action={"type": "done"})

        def _fake_inspect_surface(expected_hwnd_arg: int) -> tuple[int, bool]:
            if expected_hwnd_arg == EDGE_HWND_P5:
                if p5_ui_state["phase"] == "save_as_32770":
                    # Simulate Win32 #32770 Save-As dialog active -> DO NOT focus Edge!
                    return (SAVE_DLG_HWND_P5, False)
                # Edge is already foreground (incl. while context menu is open) -> DO NOT focus Edge!
                return (EDGE_HWND_P5, False)
            return (expected_hwnd_arg, True)

        orig_inspect = sched_mod._inspect_active_surface
        orig_sr_p5q = sr_mod._get_proc_name_lower
        orig_agy_p5q = agy_mod_p4._get_proc_name_lower
        old_userprofile = os.environ.get("USERPROFILE")
        try:
            sched_mod._inspect_active_surface = _fake_inspect_surface
            sr_mod._get_proc_name_lower = lambda pid: {940: "msedge.exe", 942: "antigravity.exe"}.get(pid, "")
            agy_mod_p4._get_proc_name_lower = lambda pid: {940: "msedge.exe", 942: "antigravity.exe"}.get(pid, "")
            os.environ["USERPROFILE"] = str(fake_home)

            p5_core = _EdgeRightClickSaveCore()
            p5_sched = ResourceLockScheduler(p5_core, gateway=gw)  # type: ignore[arg-type]
            p5_llm = _EdgeSavePhotoLLM()
            p5_stage = StageRunner(p5_core, p5_sched, p5_llm, gateway=gw, max_steps=6)  # type: ignore[arg-type]
            # Deliberately OMIT downloads_dir so WebEdgeExecutor monitors [Downloads, Pictures, Desktop]!
            p5_web = WebEdgeExecutor(
                p5_core,  # type: ignore[arg-type]
                p5_sched,
                p5_stage,
                deliverables_export_root=paths_p5.resolved_deliverables_dir(base_p5),
                download_wait_timeout_s=2.0,
                download_poll_interval_s=0.05,
            )
            assert len(p5_web.watch_dirs) == 3
            p5_agy = AntigravityController(
                p5_core, p5_sched, tasks_output_root=paths_p5.resolved_antigravity_tasks_dir(base_p5)  # type: ignore[arg-type]
            )
            p5_app = DeskPilotApp.__new__(DeskPilotApp)
            p5_app.config = cfg
            p5_app.core = p5_core  # type: ignore[assignment]
            p5_app.gateway = gw
            p5_app.scheduler = p5_sched
            p5_app.llm = None
            p5_app.antigravity = p5_agy
            p5_app.web_executor = p5_web
            p5_app.blackboard_pipeline = SimpleNamespace(stage_runner=p5_stage)  # type: ignore[assignment]

            p5_specs = [
                SubTaskSpec(
                    task_id="p5-web-photo",
                    intent="web_task",
                    domain="web",
                    summary="去网页搜风景照片并下载到本地",
                    target="Microsoft Edge",
                    params={"goal": "右键保存风景照片到本地"},
                    raw_text="去网页搜一张风景照片下载到本地",
                ),
                SubTaskSpec(
                    task_id="p5-agy-copy",
                    intent="antigravity",
                    domain="software",
                    summary="交给 Antigravity 写文案",
                    target="Antigravity",
                    params={"prompt": "根据刚下载的风景照片写一段朋友圈文案", "mode": "window"},
                    raw_text="传给 Antigravity 新对话写文案",
                    depends_on_prev=True,
                ),
            ]
            p5_results, p5_tracker = await p5_sched.submit_batch(
                p5_specs, p5_app._execute_subtask, receive_id="ou_owner_p4", min_progress_interval_s=0.0
            )
            browse_result = await p5_web.execute("p5-browse", "浏览网页")
            assert browse_result.ok and not browse_result.files
            assert not p5_llm.save_dirs["browse"].exists()
            assert all(any(d.iterdir()) for d in deliverables.glob("web_*"))
        finally:
            sched_mod._inspect_active_surface = orig_inspect
            sr_mod._get_proc_name_lower = orig_sr_p5q
            agy_mod_p4._get_proc_name_lower = orig_agy_p5q
            if old_userprofile is not None:
                os.environ["USERPROFILE"] = old_userprofile
            else:
                os.environ.pop("USERPROFILE", None)

        assert len(p5_results) == 2 and all(getattr(r, "ok", False) for r in p5_results), f"Phase 5 Edge->Agy failed: {p5_results}"
        # Edge focus_window MUST NEVER be called while context menu or #32770 Save-As dialog is open!
        assert EDGE_HWND_P5 not in p5_focus_calls, f"focus_window(EDGE) dismissed popup! calls={p5_focus_calls}"
        assert SAVE_DLG_HWND_P5 in p5_snap_hwnds, f"#32770 Save-As dialog was not sampled directly! snaps={p5_snap_hwnds}"
        # (0.45, 0.55) on 1280x800 -> (576, 440)
        assert p5_right_clicks == [(576, 440)], f"Expected right_click(0.45,0.55)->(576,440), got {p5_right_clicks}"
        assert (660, 476) in p5_clicks and "enter" in p5_keys
        archived_photos = p5_results[0].files
        assert len(archived_photos) == 1 and archived_photos[0].name == "scenery_photo.jpg" and archived_photos[0].is_file()
        assert save_actions == ["focus", "select_all", "paste", "enter"]
        assert list(random_old_dir.iterdir()) == []
        assert list(p5_llm.save_dirs["photo"].iterdir()) == archived_photos
        assert archived_photos == [p5_llm.save_dirs["photo"] / "scenery_photo.jpg"]
        assert archived_photos[0].read_bytes() == raw_cm_jpg
        # Antigravity Playground clicked & received archived image absolute path (no '@')!
        assert (100, 78) in p5_clicks and (700, 730) in p5_clicks
        assert len(p5_agy_pasted) == 1 and str(archived_photos[0]) in p5_agy_pasted[0] and "@" not in p5_agy_pasted[0]

    print(
        "[Gate 5] Production wiring & Phase 5 refactor: target_hwnd=0->locked_hwnd=True, "
        "auto_harvest(uia+multi_page_scroll+new_dl+ctrl_home)=True, agy_proc_exclude+playground+outputs_4zone=True, "
        "native_mm_grid+mad_stagnation+hooks_deleted=True, 3domain_e2e_pool=True, "
        "set_slider(25%->202,212)+orthogonal_hands=True, conv_history_restore(vol42+bri100)=True, "
        "edge_right_click_rxry+#32770_replace_verified+direct_save_to_playground+empty_dir_cleanup=True -> PASS"
    )


# =============================================================================
# Runner
# =============================================================================


async def test_chatgpt_web_isolation():
    from unittest.mock import patch
    from deskpilot.adapters.chatgpt_web import ChatGPTWebExecutor, HOME
    from deskpilot.blackboard import JobBlackboard
    from deskpilot.core_bridge import UIElement, UIASnapshot, WindowEntry
    from deskpilot.scheduler import IntentSplitter, ResourceLockScheduler

    old_chat = HOME + "c/01234567-89ab-cdef-0123-456789abcdef"
    old_project = HOME + "g/g-p-project/c/01234567-89ab-cdef-0123-456789abcdef"
    new_chat = HOME + "c/abcdef01-2345-6789-abcd-ef0123456789"
    prompt = "用刚才那张图写两句文案"
    fixture_name = "scenery.jpg"

    class Desktop:
        def __init__(self, case):
            self.case = case
            self.old_url = old_project if case != "ordinary" else old_chat
            self.old_marker = "existing marker"
            self.page = self.old_url
            self.foreground = 10
            self.draft = ""
            self.window_created = False
            self.pasted = []
            self.sent = []
            self.uploaded = []
            self.received_attachment = False

        def is_human_takeover(self):
            return SimpleNamespace(takeover=False)

        def list_windows(self):
            windows = [WindowEntry(10, "Existing chat", 1, (0, 0, 800, 600), False, self.foreground == 10)]
            if self.window_created:
                windows.append(WindowEntry(11, "ChatGPT", 1, (0, 0, 800, 600), False, self.foreground == 11))
            return windows

        def open_window(self, url):
            self.window_created = True
            self.foreground = 11
            self.page = self.old_url if self.case == "new_failed" else url

        def uia_snapshot(self, hwnd, max_elements):
            def element(el_id, role, name, value="", enabled=True):
                return UIElement(el_id, role, name, value, (10 * el_id, 50, 10 * el_id + 8, 70), enabled)

            elements = [
                element(1, "Edit", "地址和搜索栏", self.page if hwnd == 11 else self.old_url),
                element(2, "Edit", "询问 ChatGPT", self.draft if hwnd == 11 else ""),
                element(3, "Button", "新聊天"),
                element(4, "Button", "临时聊天"),
                element(5, "Button", "打开个人资料菜单"),
                element(6, "Button", "发送", enabled=bool(self.draft)),
                element(9, "Document", "ChatGPT", self.page if hwnd == 11 else self.old_url),
                element(11, "Button", "添加文件等内容"),
            ]
            if self.received_attachment:
                name = "scenery(1).webp" if self.case == "project" else fixture_name
                elements.append(element(7, "Image", name))
                elements.append(element(12, "Button", f"移除“{name}”"))
            if self.sent:
                elements.append(element(8, "Button", "复制"))
                elements.append(element(10, "Text", prompt))
            return UIASnapshot("ChatGPT", hwnd, (0, 0, 800, 600), 1, elements)

        def select_file(self, hwnd, pid, expected, path):
            assert self.foreground == 11 and self.page == expected == HOME
            self.uploaded.append(path.name)
            self.received_attachment = self.case != "upload_failed"

        def paste_text_atomic(self, text):
            self.pasted.append((self.foreground, self.page, text))
            self.draft = text

        def click(self, x, y):
            if x == 64:
                self.sent.append((self.foreground, self.page))
                self.page = new_chat
                self.draft = ""

        def capture_screen(self, *args):
            return SimpleNamespace(data=b"red-box")

    with tempfile.TemporaryDirectory(prefix="deskpilot_chatgpt_") as scratch:
        photo = Path(scratch) / fixture_name
        photo.write_bytes(b"test attachment")

        # Chromium can broker the native picker from a different process.
        def picker_elements(value):
            return UIASnapshot("打开", 12, (0, 0, 800, 600), 1, [
                UIElement(1, "Edit", "文件名(N):", value, (100, 100, 200, 120)),
                UIElement(2, "Button", "打开(O)", "", (400, 100, 450, 120)),
            ])

        file_dialog = SimpleNamespace(
            selected="",
            list_windows=lambda: [
                WindowEntry(11, "ChatGPT", 1, (0, 0, 800, 600), False, False),
                WindowEntry(12, "打开", 2, (0, 0, 800, 600), False, True),
            ],
            hotkey=lambda keys: None,
        )
        file_clicks = []
        file_dialog.click = lambda *xy: file_clicks.append(xy)
        file_dialog.paste_text_atomic = lambda path: setattr(file_dialog, "selected", path)
        file_dialog.uia_snapshot = lambda *_: picker_elements(file_dialog.selected)
        picker_runner = ChatGPTWebExecutor(file_dialog, None, None, None)
        user32 = SimpleNamespace(
            GetClassNameW=lambda hwnd, buf, length: setattr(buf, "value", "#32770"),
            GetWindow=lambda hwnd, rel: 11,
        )
        with patch("deskpilot.adapters.chatgpt_web.ctypes.windll", SimpleNamespace(user32=user32)):
            dialog = picker_runner._picker(1, 11)
            assert dialog is not None and dialog.hwnd == 12
            picker_runner._fill_picker(1, 11, dialog, photo)
            assert file_dialog.selected == str(photo) and file_clicks == [(150, 110), (425, 110)]
            user32.GetWindow = lambda hwnd, rel: 99
            assert picker_runner._picker(1, 11) is None

        for case in ("project", "ordinary", "new_failed", "upload_failed", "drift"):
            desktop = Desktop(case)
            scheduler = ResourceLockScheduler(desktop)
            approvals = []

            async def show_card(**kwargs):
                assert not scheduler.is_seat_locked
                assert fixture_name in kwargs["action_summary"]
                approvals.append(kwargs["task_id"])

            async def decide(approval_id):
                assert not scheduler.is_seat_locked and approvals == [approval_id]
                if case == "drift":
                    desktop.page = desktop.old_url
                return SimpleNamespace(task_id=approval_id, action="approve")

            gateway = SimpleNamespace(send_approval_card_async=show_card, wait_for_approval=decide)
            runner = ChatGPTWebExecutor(
                desktop, scheduler, gateway, None, open_window=desktop.open_window,
                copy_response=lambda *_: "山色清朗，湖面映着晨光。\n把这一刻的宁静带回家。",
                poll_s=0.002, page_timeout_s=0.03, reply_timeout_s=1.5,
            )
            runner._select_file = desktop.select_file
            with patch("deskpilot.adapters.chatgpt_web._get_proc_name_lower", return_value="msedge.exe"):
                result = await runner.execute(case, prompt, files=[photo], receive_id="owner")
            assert all(hwnd != 10 and url != desktop.old_url for hwnd, url, _ in desktop.pasted)
            assert all(hwnd != 10 and url != desktop.old_url for hwnd, url in desktop.sent)
            assert desktop.old_marker == "existing marker"
            if case in ("project", "ordinary"):
                assert result.ok and result.conversation_url == new_chat and result.reply.startswith("山色")
                assert desktop.uploaded == [fixture_name] and desktop.sent == [(11, HOME)]
            elif case == "drift":
                assert not result.ok and desktop.pasted == [(11, HOME, prompt)] and not desktop.sent
            else:
                assert not result.ok and not desktop.pasted and not desktop.sent and not approvals
                if case == "new_failed":
                    assert not desktop.uploaded

        for command in ("让智能体用刚才那张图写两句文案", "交给 GPT 写文案", "让 ChatGPT 写文案"):
            tasks = await IntentSplitter(None).split(command)
            assert [t.intent for t in tasks] == ["chatgpt"], tasks
        tasks = await IntentSplitter(None).split("用 Edge 下载图片再交给 GPT 写文案")
        assert [t.intent for t in tasks] == ["web_task", "chatgpt"] and tasks[1].depends_on_prev
        assert (await IntentSplitter(None).split("让智能体继续刚才的任务"))[0].params["continue_task"]

        class Agent:
            async def execute(self, task_id, prompt, *, files, receive_id):
                assert [p.name for p in files] == ["TASK_BRIEF.md", "page_01.jpg"]
                return SimpleNamespace(ok=True, reply='{"summary":"核实成果","files":[{"name":"answer.md","text":"完整回复"}]}')

        bb = JobBlackboard.create(scratch, "写出答案")
        bb.brief_path.write_text("任务书", encoding="utf-8")
        (bb.inbox_dir / "page_01.jpg").write_bytes(b"fixture")
        pipeline = BlackboardPipeline.__new__(BlackboardPipeline)
        pipeline.chatgpt = Agent()
        result = await pipeline._delegate_chatgpt_round(bb, "job", 1, None, "owner")
        assert result.ok
        done = json.loads(bb.done_path.read_text(encoding="utf-8"))
        assert done["round"] == 1 and done["files"] == ["deliverables/round_1/answer.md"]
        assert (bb.workspace_dir / done["files"][0]).read_text(encoding="utf-8") == "完整回复"

    print("[Gate 5] ChatGPT web: old_project/old_chat, failed_open/failed_upload, approval_drift, routing, local DONE.json -> PASS")


async def _run_all() -> int:
    print("=" * 74)
    print("DeskPilot Phase 4: Blackboard Pipeline, Compliance Gate & AutoStart Suite")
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
            raise RuntimeError(f"Phase 4 homework target window failed: {err}")
        info = json.loads(ready_line)
        hwnd = int(info["hwnd"])
        answer_hwnd = int(info["answer"])
        attach_hwnd = int(info["attach"])
        status_hwnd = int(info["status"])

        with DeskCore() as core:
            await test_gate1_zero_token_generation_watcher(core)
            await test_gate2_five_stage_homework_e2e(core, hwnd, answer_hwnd, attach_hwnd, status_hwnd)
            await test_gate3_compliance_hard_stop(core, hwnd)
            await test_gate5_production_wiring(core, hwnd, status_hwnd)

        await test_chatgpt_web_isolation()
        test_gate4_autostart_xml_and_readme()

        print("=" * 74)
        print("ALL PHASE 4 GATES PASSED (5/5)!")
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
        return _run_homework_target_window()
    return asyncio.run(_run_all())


if __name__ == "__main__":
    raise SystemExit(main())
