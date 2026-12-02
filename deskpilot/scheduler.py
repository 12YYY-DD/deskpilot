"""Layer 2: Intent Splitter & Dual-Track Resource Lock Scheduler (`CAP_BG` + `DesktopSeatLock`).

Concurrency invariants:
1. `CAP_BG` (`asyncio.Semaphore`): bounds background parallel work (game polling, `agy` CLI,
   file watchers, HTTP/LLM calls) with ZERO contention on desktop input focus.
2. `DesktopSeatLock` (`asyncio.Lock`): short-slice exclusive guard ONLY around physical
   focus + UIA snapshot + input injection (~0.1–1.2 s).
   - IRON RULE: NEVER hold `DesktopSeatLock` across LLM network calls, `wait_for_approval`
     human cards, or `asyncio.sleep(> 0.5)`.
   - Every acquisition checks `core.is_human_takeover()` FIRST; if human moved/clicked mouse
     or double-tapped Esc, immediately releases `DesktopSeatLock`, suspends the task, and
     pushes a Feishu takeover recovery card.
   - Records every seat hold duration and logs a warning if any hold exceeds `3.0 s`.
3. Shared Multi-Task Progress Card (`ProgressCardTracker`):
   - Batched subtasks share one Feishu interactive progress card updated via a throttled
     coalescer (`>= 0.4 s` minimum interval between `im.v1.message.patch` calls).
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Awaitable, Callable, Sequence

from deskpilot.core_bridge import DeskCore, TakeoverState, UIASnapshot
from deskpilot.gateway_feishu import FeishuGateway
from deskpilot.llm_deepseek import DeepSeekClient

logger = logging.getLogger(__name__)

# Private 64-bit-safe user32 handle for non-destructive foreground surface inspection
_SURFACE_U32 = ctypes.WinDLL("user32")
_SURFACE_U32.GetForegroundWindow.argtypes = []
_SURFACE_U32.GetForegroundWindow.restype = wintypes.HWND
_SURFACE_U32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
_SURFACE_U32.GetWindow.restype = wintypes.HWND
_SURFACE_U32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_SURFACE_U32.GetWindowThreadProcessId.restype = wintypes.DWORD
_SURFACE_U32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_SURFACE_U32.GetClassNameW.restype = ctypes.c_int
_SURFACE_U32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_SURFACE_U32.GetWindowLongW.restype = ctypes.c_long
_SURFACE_U32.IsIconic.argtypes = [wintypes.HWND]
_SURFACE_U32.IsIconic.restype = wintypes.BOOL


def _inspect_active_surface(expected_hwnd: int) -> tuple[int, bool]:
    """Non-destructive Win32 foreground check to preserve open context menus & '#32770' Save-As dialogs.

    Returns `(surface_hwnd, need_focus)`:
    - `(expected_hwnd, False)`: target window is already foreground (skip focus_window so open menus stay alive)
    - `(fg_hwnd, False)`: foreground is an owned popup, same-process popup/dialog, or Win32 `#32770` dialog
    - `(expected_hwnd, True)`: foreground drifted to an unrelated window; caller must call focus_window
    """
    if expected_hwnd <= 0:
        return (0, False)
    try:
        if _SURFACE_U32.IsIconic(wintypes.HWND(expected_hwnd)):
            return (expected_hwnd, True)

        fg_hwnd = int(_SURFACE_U32.GetForegroundWindow() or 0)
        if fg_hwnd == 0:
            return (expected_hwnd, True)
        if fg_hwnd == expected_hwnd:
            return (expected_hwnd, False)

        # Condition 1: Owned popup / dialog whose GW_OWNER is expected_hwnd
        GW_OWNER = 4
        owner_hwnd = int(_SURFACE_U32.GetWindow(wintypes.HWND(fg_hwnd), GW_OWNER) or 0)
        if owner_hwnd == expected_hwnd:
            return (fg_hwnd, False)

        # Condition 3: Windows standard Save As / Open file dialog (`#32770`)
        cls_buf = ctypes.create_unicode_buffer(64)
        cls_len = int(_SURFACE_U32.GetClassNameW(wintypes.HWND(fg_hwnd), cls_buf, 64) or 0)
        class_name = cls_buf.value[:cls_len] if cls_len > 0 else ""
        if class_name == "#32770":
            return (fg_hwnd, False)

        # Condition 2: Same-process spawned popup/menu/dialog (without mis-binding sibling main windows)
        fg_pid = wintypes.DWORD(0)
        exp_pid = wintypes.DWORD(0)
        _SURFACE_U32.GetWindowThreadProcessId(wintypes.HWND(fg_hwnd), ctypes.byref(fg_pid))
        _SURFACE_U32.GetWindowThreadProcessId(wintypes.HWND(expected_hwnd), ctypes.byref(exp_pid))
        if fg_pid.value != 0 and exp_pid.value != 0 and fg_pid.value == exp_pid.value:
            GWL_STYLE = -16
            GWL_EXSTYLE = -20
            WS_POPUP = 0x80000000
            WS_MAXIMIZEBOX = 0x00010000
            WS_EX_DLGMODALFRAME = 0x00000001
            WS_EX_TOPMOST = 0x00000008
            WS_EX_TOOLWINDOW = 0x00000080
            style = int(_SURFACE_U32.GetWindowLongW(wintypes.HWND(fg_hwnd), GWL_STYLE)) & 0xFFFFFFFF
            ex_style = int(_SURFACE_U32.GetWindowLongW(wintypes.HWND(fg_hwnd), GWL_EXSTYLE)) & 0xFFFFFFFF
            is_popup_like = (
                bool(style & WS_POPUP)
                or owner_hwnd != 0
                or not bool(style & WS_MAXIMIZEBOX)
                or bool(ex_style & (WS_EX_TOOLWINDOW | WS_EX_DLGMODALFRAME | WS_EX_TOPMOST))
                or class_name in ("#32768", "Chrome_WidgetWin_2")
            )
            if is_popup_like:
                return (fg_hwnd, False)
    except Exception as exc:
        logger.debug("[Scheduler] _inspect_active_surface fallback to focus: %s", exc)
    return (expected_hwnd, True)


class HumanTakeoverPauseError(RuntimeError):
    """Raised when human physical takeover pauses/aborts a desktop task."""

    def __init__(self, state: TakeoverState, message: str = "") -> None:
        super().__init__(message or f"Human physical takeover active (reason={state.reason})")
        self.state = state


class SeatVerificationError(RuntimeError):
    """Raised when expected window title or handle is invalid upon acquiring DesktopSeatLock."""


@dataclass(slots=True)
class SubTaskSpec:
    task_id: str
    intent: str  # "system_task" | "web_task" | "screenshot" | "status" | "reset_takeover" | "launch_app" | "send_im" | "antigravity" | "complex_job" | "gui_task"
    summary: str
    domain: str = "software"  # "system" | "web" | "software"
    target: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    raw_text: str = ""
    image_bytes: bytes | None = None
    zero_token: bool = False
    depends_on_prev: bool = False


@dataclass(slots=True)
class EventArtifactRecord:
    task_id: str
    index: int
    domain: str
    intent: str
    summary: str
    ok: bool
    window_title: str = ""
    output_note: str = ""
    extracted_texts: list[str] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    screenshot_path: Path | None = None
    image_bytes: bytes | None = None


class EventContextPool:
    """Shared in-memory context & artifact pool across sequential subtasks in one batch."""

    def __init__(self) -> None:
        self.records: list[EventArtifactRecord] = []

    def record(
        self,
        *,
        task_id: str,
        domain: str,
        intent: str,
        summary: str,
        ok: bool,
        index: int | None = None,
        window_title: str = "",
        output_note: str = "",
        extracted_texts: Sequence[str] = (),
        files: Sequence[str | Path] = (),
        screenshot_path: str | Path | None = None,
        image_bytes: bytes | None = None,
    ) -> EventArtifactRecord:
        norm_files: list[Path] = []
        for f in files:
            p = Path(f)
            if str(p).strip():
                norm_files.append(p)
        rec = EventArtifactRecord(
            task_id=task_id,
            index=(int(index) if index is not None else len(self.records) + 1),
            domain=(domain or "software"),
            intent=(intent or ""),
            summary=summary,
            ok=bool(ok),
            window_title=window_title,
            output_note=output_note,
            extracted_texts=[str(t).strip() for t in extracted_texts if str(t).strip()],
            files=norm_files,
            screenshot_path=(Path(screenshot_path) if screenshot_path else None),
            image_bytes=image_bytes,
        )
        self.records.append(rec)
        return rec

    def latest_files(self) -> list[Path]:
        for rec in reversed(self.records):
            if rec.files:
                return list(rec.files)
        return []

    def latest_image_bytes(self) -> bytes | None:
        for rec in reversed(self.records):
            if rec.image_bytes:
                return rec.image_bytes
        return None

    def format_upstream_context(self, max_chars: int = 1200) -> str:
        if not self.records:
            return ""
        domain_labels = {"system": "系统", "web": "网页-Edge", "software": "软件"}
        lines: list[str] = []
        for rec in self.records:
            dlabel = domain_labels.get(rec.domain, rec.domain)
            st = "成功" if rec.ok else "未完成"
            head = f"{rec.index}. [{dlabel}] {rec.summary}（{st}）"
            details: list[str] = []
            if rec.window_title:
                details.append(f"窗口={rec.window_title}")
            if rec.output_note:
                details.append(rec.output_note.strip())
            if rec.extracted_texts:
                details.append("提取文本：" + " / ".join(rec.extracted_texts[:3]))
            if rec.files:
                details.append("产物文件：" + "、".join(str(p) for p in rec.files))
            if rec.screenshot_path is not None:
                details.append(f"截图={rec.screenshot_path}")
            if details:
                lines.append(head + " | " + "；".join(details))
            else:
                lines.append(head)
        joined = "\n".join(lines)
        if len(joined) > max_chars:
            return joined[: max(0, max_chars - 3)] + "..."
        return joined


@dataclass(slots=True)
class ConversationTurn:
    turn_index: int
    user_text: str
    timestamp: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)


class ConversationHistory:
    """Short-term cross-message episodic memory retaining recent turns, real outputs, and archived paths."""

    def __init__(self, max_turns: int = 8) -> None:
        self.max_turns = max(1, int(max_turns))
        self._turns: list[ConversationTurn] = []
        self._seq: int = 0

    @property
    def turns(self) -> list[ConversationTurn]:
        return list(self._turns)

    def add_turn(self, user_text: str, pool: EventContextPool | None = None) -> ConversationTurn:
        self._seq += 1
        steps: list[dict[str, Any]] = []
        files: list[Path] = []
        if pool is not None:
            for rec in pool.records:
                rec_files = list(rec.files)
                if rec.screenshot_path is not None and rec.screenshot_path not in rec_files:
                    rec_files.append(rec.screenshot_path)
                steps.append(
                    {
                        "domain": rec.domain,
                        "intent": rec.intent,
                        "summary": rec.summary,
                        "ok": rec.ok,
                        "output": rec.output_note,
                        "window_title": rec.window_title,
                        "files": [str(p) for p in rec_files],
                    }
                )
                for p in rec_files:
                    if p not in files:
                        files.append(p)
        turn = ConversationTurn(
            turn_index=self._seq,
            user_text=(user_text or "").strip(),
            timestamp=time.strftime("%H:%M:%S"),
            steps=steps,
            files=files,
        )
        self._turns.append(turn)
        if len(self._turns) > self.max_turns:
            self._turns = self._turns[-self.max_turns :]
        return turn

    def latest_files(self) -> list[Path]:
        for turn in reversed(self._turns):
            if turn.files:
                return list(turn.files)
        return []

    def format_history(self, max_chars: int = 2000) -> str:
        if not self._turns:
            return ""
        domain_labels = {"system": "系统", "web": "网页-Edge", "software": "软件"}
        lines: list[str] = []
        for t in self._turns:
            lines.append(f"[第 {t.turn_index} 轮 {t.timestamp}] 用户：{t.user_text}")
            for st in t.steps:
                dlabel = domain_labels.get(str(st.get("domain", "")), str(st.get("domain", "")))
                ok_txt = "成功" if st.get("ok") else "未完成"
                parts = [f"  - [{dlabel}] {st.get('summary', '')}（{ok_txt}）"]
                out = str(st.get("output") or "").strip()
                if out:
                    parts.append(f"输出={out}")
                f_list = st.get("files") or []
                if f_list:
                    parts.append("归档文件=" + "、".join(str(p) for p in f_list))
                lines.append(" | ".join(parts))
        joined = "\n".join(lines)
        if len(joined) > max_chars:
            return "..." + joined[-(max(0, max_chars - 3)) :]
        return joined


@dataclass(slots=True)
class SeatContext:
    task_id: str
    core: DeskCore
    snapshot: UIASnapshot | None
    acquired_at: float


@dataclass(slots=True)
class SeatHoldRecord:
    task_id: str
    hold_seconds: float
    warned: bool


# =============================================================================
# IntentSplitter: 0-Token Fast Filter + Multi-Intent LLM Decomposition
# =============================================================================

_SCREENSHOT_EXACT = {"截屏", "截图", "桌面截图", "看看电脑", "看屏幕", "看下屏幕", "屏幕截图", "screenshot"}
_STATUS_EXACT = {"任务状态", "状态", "进度", "当前任务", "查看进度", "在干嘛", "status"}
_RESET_TAKEOVER_EXACT = {"复位接管", "解除让权", "恢复控制", "继续执行", "reset_takeover"}
_CHATGPT_DELEGATE = re.compile(r"(?:交给|让|请|叫|委派给)\s*(?:chat\s*gpt|gpt|(?:默认)?智能体)", re.I)
_CHATGPT_CONTINUE = re.compile(r"继续(?:刚才|上次|同一|这个|之前)|接着聊|续聊|继续\s*(?:chatgpt|gpt|智能体)", re.I)

_MULTI_CLAUSE_SPLIT_RE = re.compile(
    r"[；;。\n]|(?:顺便|同时|并且|另外|最后|接着|随后|完了再|下载完后?|然后再?|再帮我)|(?:并(?=[播截打发写看点查关停暂切下上]))"
)


_IM_RECIPIENT_RE = re.compile(
    r"(?:给|向)(?:微信|QQ|qq|飞书)?(?:里的|里的好友|好友)?(?P<rec>[\u4e00-\u9fffA-Za-z0-9_-]{1,12}?)"
    r"(?:发(?:一?句|一?条|个)?(?:消息|信息|话|张图)?(?:说|内容是)?[:：]?\s*)(?P<body>.+)?$"
)
_IM_COLON_RE = re.compile(
    r"(?:微信|QQ|qq|飞书)?(?:发给|告诉)(?P<rec>[\u4e00-\u9fffA-Za-z0-9_-]{1,12}?)[:：\s]+(?P<body>.+)$"
)
_COMPLEX_JOB_SOURCE_KWS = (
    "作业",
    "学习通",
    "超星",
    "课程",
    "实验报告",
    "论文",
    "网页采集",
    "大作业",
    "逐一截图",
    "逐页截图",
    "信号与系统",
    "题目",
)
_COMPLEX_JOB_DELEGATE_KWS = (
    "chatgpt",
    "让智能体",
    "交给 gpt",
    "antigravity",
    "agy",
    "新对话",
    "新建对话",
    "新建会话",
    "草稿",
    "预填",
    "发我确认",
    "审阅",
    "做好后",
)
_SYSTEM_DOMAIN_KWS = (
    "音量",
    "静音",
    "取消静音",
    "屏幕亮度",
    "调亮度",
    "亮度调",
    "亮度到",
    "调暗",
    "调亮",
    "蓝牙",
    "wi-fi",
    "wifi",
    "夜间模式",
    "护眼模式",
    "深色模式",
    "浅色模式",
    "暗黑模式",
    "节能模式",
    "电源模式",
    "声音输出",
    "输出设备",
    "快捷设置",
    "系统设置",
    "控制中心",
    "调回来",
    "调回原来",
    "恢复刚才",
    "恢复原来",
    "恢复原状",
    "撤销刚才",
    "改回来",
    "变回来",
)
_WEB_DOMAIN_KWS = (
    "网页",
    "网站",
    "浏览器",
    "edge",
    "看视频",
    "播放视频",
    "刷视频",
    "视频下载",
    "下载视频",
    "百度",
    "bing",
    "必应",
    "google",
    "b站",
    "bilibili",
    "youtube",
    "github",
    "http://",
    "https://",
    "www.",
    "上网",
    "搜一下",
    "搜索一下",
)
_WEB_CONTINUATION_KWS = (
    "下载",
    "保存到本地",
    "存到本地",
    "看视频",
    "播放视频",
    "翻页",
    "搜索",
    "点击链接",
    "网页",
)
_WEB_VIDEO_DOWNLOAD_KWS = (
    "看视频",
    "播放视频",
    "刷视频",
    "下载视频",
    "视频下载",
    "把视频下载",
    "b站",
    "bilibili",
    "youtube",
)
_DOWNSTREAM_ARTIFACT_CUES = (
    "上传",
    "传给",
    "发过去",
    "把视频",
    "把文件",
    "把刚才",
    "下载完",
    "下载的",
    "交给他",
    "交给",
)
_VALID_DOMAINS = frozenset({"system", "web", "software"})
_DOMAIN_PREFIX_MAP = {"system": "[系统] ", "web": "[网页-Edge] ", "software": "[软件] "}


def _is_complex_cross_app_job(text: str) -> bool:
    low = (text or "").lower()
    if any(k in low for k in _SYSTEM_DOMAIN_KWS):
        return False
    if any(k in low for k in _WEB_VIDEO_DOWNLOAD_KWS):
        return False
    return any(k in low for k in _COMPLEX_JOB_SOURCE_KWS) and any(
        k in low for k in _COMPLEX_JOB_DELEGATE_KWS
    )


def _infer_domain(intent: str, explicit_domain: str = "") -> str:
    if intent == "chatgpt":
        return "software"
    dom = (explicit_domain or "").strip().lower()
    if dom in _VALID_DOMAINS:
        if intent == "system_task":
            return "system"
        if intent == "web_task":
            return "web"
        return dom
    if intent == "system_task":
        return "system"
    if intent == "web_task":
        return "web"
    return "software"


def _normalize_subtask_specs(specs: list[SubTaskSpec]) -> list[SubTaskSpec]:
    """Normalize domain/intent labels, merge adjacent web_task events, and infer sequential deps."""
    if not specs:
        return []

    normalized: list[SubTaskSpec] = []
    for spec in specs:
        intent = (spec.intent or "gui_task").strip().lower()
        dom = _infer_domain(intent, spec.domain)
        if dom == "system" and intent not in ("system_task", "screenshot", "status", "reset_takeover"):
            intent = "system_task"
        elif dom == "web" and intent != "web_task":
            intent = "web_task"
        spec.intent = intent
        spec.domain = dom
        if spec.intent == "web_task" and not spec.target:
            spec.target = "Microsoft Edge"
        elif spec.intent == "system_task" and not spec.target:
            spec.target = "Windows"

        # Same-domain aggregation iron rule: merge adjacent web_task events into a single Edge event
        if normalized and normalized[-1].intent == "web_task" and spec.intent == "web_task":
            prev = normalized[-1]
            if spec.summary and spec.summary not in prev.summary:
                prev.summary = f"{prev.summary}，{spec.summary}"[:48]
            if spec.raw_text and spec.raw_text not in prev.raw_text:
                prev.raw_text = f"{prev.raw_text}，{spec.raw_text}"
            prev_goal = str(prev.params.get("goal") or prev.raw_text).strip()
            cur_goal = str(spec.params.get("goal") or spec.raw_text).strip()
            if cur_goal and cur_goal not in prev_goal:
                prev.params["goal"] = f"{prev_goal}，{cur_goal}"
            if not prev.params.get("url") and spec.params.get("url"):
                prev.params["url"] = spec.params["url"]
            if not prev.params.get("query") and spec.params.get("query"):
                prev.params["query"] = spec.params["query"]
            if prev.image_bytes is None and spec.image_bytes is not None:
                prev.image_bytes = spec.image_bytes
            continue

        normalized.append(spec)

    # Infer cross-event sequential dependencies without forcing independent parallel tasks (e.g. launch + send_im)
    for i in range(1, len(normalized)):
        prev = normalized[i - 1]
        cur = normalized[i]
        if cur.depends_on_prev:
            continue
        if prev.intent == "launch_app" and cur.intent in ("gui_task", "screenshot"):
            cur.depends_on_prev = True
            continue
        if prev.intent == "web_task" and cur.intent in ("chatgpt", "antigravity", "send_im", "gui_task"):
            cur.depends_on_prev = True
            continue
        if prev.intent == "system_task" and cur.intent in ("web_task", "antigravity", "gui_task"):
            cur.depends_on_prev = True
            continue
        cur_low = (cur.raw_text or cur.summary or "").lower()
        if any(cue in cur_low for cue in _DOWNSTREAM_ARTIFACT_CUES):
            cur.depends_on_prev = True

    return normalized


def _extract_im_recipient_and_body(clause: str) -> tuple[str, str]:
    for pat in (_IM_RECIPIENT_RE, _IM_COLON_RE):
        m = pat.search(clause)
        if m:
            rec = (m.group("rec") or "").strip(" 的里的")
            body = (m.group("body") or "").strip(" 「」\"'")
            if rec:
                return rec, body
    return "", clause


class IntentSplitter:
    """Routes single-utterance instructions via 0-token rules first, then LLM multi-intent split."""

    def __init__(self, llm: DeepSeekClient | None = None) -> None:
        self._llm = llm

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:8]}"

    def try_fast_split(self, text: str, *, image_bytes: bytes | None = None) -> list[SubTaskSpec] | None:
        """0-Token deterministic fast path for instant system queries and commands."""
        clean = re.sub(r"^[请帮我给我把]+", "", (text or "").strip()).strip(" 。！!？?，,")
        low = clean.lower()

        if clean in _SCREENSHOT_EXACT or low in _SCREENSHOT_EXACT:
            return [
                SubTaskSpec(
                    task_id=self._new_id("shot"),
                    intent="screenshot",
                    summary="截取当前桌面画面",
                    raw_text=text,
                    zero_token=True,
                )
            ]
        if clean in _STATUS_EXACT or low in _STATUS_EXACT:
            return [
                SubTaskSpec(
                    task_id=self._new_id("stat"),
                    intent="status",
                    summary="查询当前多任务状态",
                    raw_text=text,
                    zero_token=True,
                )
            ]
        if clean in _RESET_TAKEOVER_EXACT or low in _RESET_TAKEOVER_EXACT:
            return [
                SubTaskSpec(
                    task_id=self._new_id("rst"),
                    intent="reset_takeover",
                    summary="复位真人物理让权状态",
                    raw_text=text,
                    zero_token=True,
                )
            ]
        return None

    def _heuristic_split(self, text: str, *, image_bytes: bytes | None = None) -> list[SubTaskSpec]:
        """Offline/fallback clause splitter when LLM is unavailable."""
        if _is_complex_cross_app_job(text):
            return [
                SubTaskSpec(
                    task_id=self._new_id("job"),
                    intent="complex_job",
                    summary=(text or "跨软件复杂长任务").strip()[:48],
                    target="BlackboardPipeline",
                    params={"goal": text.strip()},
                    raw_text=text,
                    image_bytes=image_bytes,
                )
            ]

        delegation = _CHATGPT_DELEGATE.search(text)
        prefix = re.sub(r"[，,、\s]*(?:然后|随后|再)?\s*$", "", text[:delegation.start()]) if delegation else ""
        if delegation and (not prefix or any(k in prefix.lower() for k in _WEB_DOMAIN_KWS)):
            raw_clauses = ([prefix] if prefix else []) + [text[delegation.start():]]
        else:
            raw_clauses = [c.strip(" ，,、") for c in _MULTI_CLAUSE_SPLIT_RE.split(text or "") if c.strip(" ，,、")]
        if not raw_clauses:
            raw_clauses = [text.strip() or "桌面交互任务"]

        specs: list[SubTaskSpec] = []
        for idx, clause in enumerate(raw_clauses):
            attach_img = image_bytes if idx == len(raw_clauses) - 1 else None
            prev_was_launch = bool(specs and specs[-1].intent == "launch_app")
            prev_was_web = bool(specs and specs[-1].intent == "web_task")
            cl_low = clause.lower()
            if _CHATGPT_DELEGATE.search(clause) or _CHATGPT_CONTINUE.search(clause) and "chatgpt" in cl_low:
                explicit_agent = "chatgpt" if ("chatgpt" in cl_low or "gpt" in cl_low) else ""
                specs.append(SubTaskSpec(
                    task_id=self._new_id("gpt"), intent="chatgpt", domain="software",
                    summary=clause[:40], target="ChatGPT" if explicit_agent else "智能体", raw_text=clause, image_bytes=attach_img,
                    params={
                        "prompt": clause,
                        "continue_task": bool(_CHATGPT_CONTINUE.search(text)),
                        "explicit_agent": explicit_agent,
                    },
                ))
            elif any(k in cl_low for k in _SYSTEM_DOMAIN_KWS):
                specs.append(
                    SubTaskSpec(
                        task_id=self._new_id("sys"),
                        intent="system_task",
                        domain="system",
                        summary=clause[:40],
                        target="Windows",
                        params={"goal": clause},
                        raw_text=clause,
                    )
                )
            elif any(k in clause for k in ("微信", "QQ", "qq", "发消息", "发给", "发一句", "发张图")):
                app_name = "QQ" if ("qq" in cl_low) else "微信"
                rec, body = _extract_im_recipient_and_body(clause)
                specs.append(
                    SubTaskSpec(
                        task_id=self._new_id("im"),
                        intent="send_im",
                        domain="software",
                        summary=clause[:40],
                        target=app_name,
                        params={"app": app_name, "recipient": rec, "text": body, "instruction": clause},
                        raw_text=clause,
                        image_bytes=attach_img,
                    )
                )
            elif any(k in cl_low for k in ("antigravity", "agy")):
                specs.append(
                    SubTaskSpec(
                        task_id=self._new_id("agy"),
                        intent="antigravity",
                        domain="software",
                        summary=clause[:40],
                        target="Antigravity",
                        params={"prompt": clause, "mode": "window"},
                        raw_text=clause,
                        image_bytes=attach_img,
                    )
                )
            elif any(k in cl_low for k in _WEB_DOMAIN_KWS) or (
                prev_was_web and any(k in cl_low for k in _WEB_CONTINUATION_KWS)
            ):
                specs.append(
                    SubTaskSpec(
                        task_id=self._new_id("web"),
                        intent="web_task",
                        domain="web",
                        summary=clause[:40],
                        target="Microsoft Edge",
                        params={"goal": clause},
                        raw_text=clause,
                        image_bytes=attach_img,
                    )
                )
            elif any(k in clause for k in ("启动", "打开", "更新", "星铁", "崩铁", "原神", "Steam", "游戏")):
                clean_app = re.sub(r"^[请帮我给我把先]+", "", clause).strip()
                clean_app = re.sub(r"^(?:打开|启动|开启|运行)", "", clean_app).strip() or clause
                specs.append(
                    SubTaskSpec(
                        task_id=self._new_id("app"),
                        intent="launch_app",
                        domain="software",
                        summary=clause[:40],
                        target=clean_app,
                        params={"app_name": clean_app},
                        raw_text=clause,
                    )
                )
            elif any(k in clause for k in ("截屏", "截图")):
                specs.append(
                    SubTaskSpec(
                        task_id=self._new_id("shot"),
                        intent="screenshot",
                        domain="software",
                        summary="截取当前桌面画面",
                        raw_text=clause,
                        zero_token=True,
                        depends_on_prev=prev_was_launch,
                    )
                )
            else:
                specs.append(
                    SubTaskSpec(
                        task_id=self._new_id("gui"),
                        intent="gui_task",
                        domain="software",
                        summary=clause[:40],
                        target=(specs[-1].target if prev_was_launch else ""),
                        raw_text=(f"{specs[-1].target}：{clause}" if prev_was_launch and specs[-1].target else clause),
                        image_bytes=attach_img,
                        depends_on_prev=prev_was_launch,
                    )
                )
        return _normalize_subtask_specs(specs)

    async def split(
        self,
        text: str,
        *,
        image_bytes: bytes | None = None,
        recent_history: str = "",
    ) -> list[SubTaskSpec]:
        fast = self.try_fast_split(text, image_bytes=image_bytes)
        if fast is not None:
            return fast

        # Unified routing guard: cross-app academic homework capture + Antigravity solving -> single complex_job
        if _is_complex_cross_app_job(text):
            return [
                SubTaskSpec(
                    task_id=self._new_id("job"),
                    intent="complex_job",
                    domain="software",
                    summary=(text or "跨软件复杂长任务").strip()[:48],
                    target="BlackboardPipeline",
                    params={"goal": text.strip()},
                    raw_text=text,
                    image_bytes=image_bytes,
                )
            ]

        if self._llm is not None:
            try:
                raw_tasks = await self._llm.split_intents(
                    text, has_image=bool(image_bytes), recent_history=recent_history
                )
                if raw_tasks:
                    specs: list[SubTaskSpec] = []
                    for i, item in enumerate(raw_tasks):
                        intent = str(item.get("intent", "gui_task") or "gui_task").strip()
                        explicit_domain = str(item.get("domain", "") or "").strip()
                        target = str(item.get("target", "") or "").strip()
                        summary = str(item.get("summary", "") or target or intent).strip()
                        params = item.get("params") if isinstance(item.get("params"), dict) else {}
                        if intent == "chatgpt":
                            params = {**params, "continue_task": bool(_CHATGPT_CONTINUE.search(text)),
                                      "use_recent_files": any(k in text for k in ("刚才", "刚刚", "上一轮", "那张", "下的图"))}
                        dep = bool(item.get("depends_on_prev", False))
                        attach_img = (
                            image_bytes
                            if (intent in ("send_im", "chatgpt", "antigravity", "gui_task", "web_task") and i == 0)
                            else None
                        )
                        raw_task_text = (
                            text
                            if (intent == "send_im" and not params.get("text"))
                            else str(params.get("goal") or params.get("prompt") or summary or text)
                        )
                        specs.append(
                            SubTaskSpec(
                                task_id=self._new_id(intent[:4] or "task"),
                                intent=intent,
                                domain=_infer_domain(intent, explicit_domain),
                                summary=summary,
                                target=target,
                                params=dict(params),
                                raw_text=raw_task_text,
                                image_bytes=attach_img,
                                depends_on_prev=dep,
                            )
                        )
                    if _CHATGPT_DELEGATE.search(text):
                        offline = self._heuristic_split(text, image_bytes=image_bytes)
                        if not any(s.intent == "chatgpt" for s in specs) or (
                            any(s.intent == "web_task" for s in offline) and not any(s.intent == "web_task" for s in specs)
                        ):
                            return offline
                    return _normalize_subtask_specs(specs)
            except Exception as exc:
                logger.warning("[IntentSplitter] LLM split failed, using heuristic fallback: %s", exc)

        return self._heuristic_split(text, image_bytes=image_bytes)


# =============================================================================
# Throttled Shared Multi-Task Feishu Progress Card Tracker
# =============================================================================

class ProgressCardTracker:
    """Coalesces concurrent subtask state updates onto one shared Feishu card (>= 0.4s throttle)."""

    def __init__(
        self,
        gateway: FeishuGateway | None,
        title: str,
        subtasks: Sequence[SubTaskSpec],
        *,
        min_interval_s: float = 0.4,
        receive_id: str | None = None,
    ) -> None:
        self._gateway = gateway
        self._title = title
        self._min_interval_s = min_interval_s
        self._receive_id = receive_id
        self._message_id: str = ""
        self._last_flush_ts: float = 0.0
        self._pending_timer: asyncio.Task[None] | None = None
        self._dirty: bool = False
        self.patch_count: int = 0
        self.context_pool = EventContextPool()

        self._order: list[str] = [s.task_id for s in subtasks]
        self._states: dict[str, dict[str, str]] = {}
        for s in subtasks:
            prefix = _DOMAIN_PREFIX_MAP.get(s.domain, "[软件] ")
            display_name = s.summary if s.summary.startswith(("[系统]", "[网页-Edge]", "[软件]")) else f"{prefix}{s.summary}"
            self._states[s.task_id] = {"icon": "⏳", "name": display_name, "status": "排队中", "detail": ""}

    def _snapshot_rows(self) -> list[dict[str, str]]:
        return [dict(self._states[tid]) for tid in self._order if tid in self._states]

    async def start(self) -> str:
        if self._gateway is None:
            return ""
        try:
            self._message_id = await asyncio.to_thread(
                self._gateway.send_progress_card,
                self._title,
                self._snapshot_rows(),
                receive_id=self._receive_id,
            )
            self._last_flush_ts = time.monotonic()
        except Exception as exc:
            logger.warning("[ProgressCardTracker] Failed to create initial progress card: %s", exc)
        return self._message_id

    async def update(
        self,
        task_id: str,
        *,
        status: str,
        icon: str = "⏳",
        detail: str = "",
        force: bool = False,
    ) -> None:
        row = self._states.get(task_id)
        if row is None:
            self._order.append(task_id)
            row = {"icon": icon, "name": task_id, "status": status, "detail": detail}
            self._states[task_id] = row
        else:
            row["icon"] = icon
            row["status"] = status
            row["detail"] = detail

        self._dirty = True
        if self._gateway is None or not self._message_id:
            return

        now = time.monotonic()
        elapsed = now - self._last_flush_ts
        if force or elapsed >= self._min_interval_s:
            await self.flush(force=True)
        elif self._pending_timer is None or self._pending_timer.done():
            delay = max(0.02, self._min_interval_s - elapsed)
            self._pending_timer = asyncio.create_task(self._delayed_flush(delay))

    async def _delayed_flush(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            if self._dirty:
                await self.flush(force=True)
        except asyncio.CancelledError:
            pass

    async def flush(self, *, force: bool = False) -> None:
        if self._gateway is None or not self._message_id:
            return
        if not self._dirty and not force:
            return
        if self._pending_timer is not None and not self._pending_timer.done():
            current = asyncio.current_task()
            if self._pending_timer is not current:
                self._pending_timer.cancel()
        self._dirty = False
        self._last_flush_ts = time.monotonic()
        try:
            await self._gateway.update_progress_card_async(
                self._message_id,
                self._title,
                self._snapshot_rows(),
            )
            self.patch_count += 1
        except Exception as exc:
            logger.warning("[ProgressCardTracker] Patch failed: %s", exc)


# =============================================================================
# ResourceLockScheduler: CAP_BG Parallel Pool + DesktopSeatLock Short-Slice Mutex
# =============================================================================

class ResourceLockScheduler:
    """Dual-track resource lock scheduler isolating background concurrency from desktop focus."""

    def __init__(
        self,
        core: DeskCore,
        *,
        gateway: FeishuGateway | None = None,
        max_bg_concurrency: int = 4,
        seat_warn_threshold_s: float = 3.0,
        takeover_recovery_timeout_s: float = 600.0,
    ) -> None:
        self.core = core
        self.gateway = gateway
        self.max_bg_concurrency = max(1, int(max_bg_concurrency))
        self.seat_warn_threshold_s = float(seat_warn_threshold_s)
        self.takeover_recovery_timeout_s = float(takeover_recovery_timeout_s)

        self._bg_semaphore = asyncio.Semaphore(self.max_bg_concurrency)
        self._seat_lock = asyncio.Lock()

        # Telemetry & live task registry
        self.seat_hold_history: list[SeatHoldRecord] = []
        self.takeover_pauses: int = 0
        self.active_tasks: dict[str, str] = {}
        self._bg_active_count: int = 0

    @property
    def is_seat_locked(self) -> bool:
        return self._seat_lock.locked()

    @property
    def bg_active_count(self) -> int:
        return self._bg_active_count

    @asynccontextmanager
    async def acquire_bg_slot(self, task_id: str) -> AsyncIterator[None]:
        """Acquire one slot in the `CAP_BG` parallel pool (never contends with DesktopSeatLock)."""
        async with self._bg_semaphore:
            self._bg_active_count += 1
            try:
                yield
            finally:
                self._bg_active_count -= 1

    async def _await_takeover_recovery(self, task_id: str, state: TakeoverState) -> bool:
        """Push Feishu human-takeover recovery card while holding ZERO locks. Returns True to resume."""
        if self.gateway is None:
            return False

        recovery_id = f"takeover-{task_id}-{uuid.uuid4().hex[:6]}"
        reason_desc = {
            "mouse_move": f"检测到真人移动物理鼠标（{state.distance_px:.0f} px）",
            "mouse_click": "检测到真人点击物理鼠标",
            "double_esc": "检测到真人连按两下物理 Esc",
        }.get(state.reason, f"检测到真人接管电脑（{state.reason}）")

        summary = (
            f"{reason_desc}，任务 `{task_id}` 已自动让出桌面控制权并释放焦点锁。\n"
            "你操作完电脑后点击下方按钮即可恢复自动执行。"
        )
        options = [
            {"action": "resume", "label": "▶️ 我已用完，恢复自动执行", "type": "primary"},
            {"action": "cancel", "label": "⏹️ 终止当前任务", "type": "danger"},
        ]

        await self.gateway.send_approval_card_async(
            task_id=recovery_id,
            action_summary=summary,
            red_box_jpeg_bytes=None,
            options=options,
            title="✋ 真人物理让权暂停",
            header_template="orange",
        )
        try:
            decision = await self.gateway.wait_for_approval(
                recovery_id, timeout_seconds=self.takeover_recovery_timeout_s
            )
            return decision.action.lower() in ("resume", "approve", "continue")
        except asyncio.TimeoutError:
            return False

    @asynccontextmanager
    async def acquire_desktop_seat(
        self,
        task_id: str,
        *,
        expected_hwnd: int = 0,
        expected_title_substr: str | None = None,
        wait_settled_ms: int = 0,
        take_snapshot: bool = False,
        uia_max_elements: int = 120,
    ) -> AsyncIterator[SeatContext]:
        """Acquire exclusive short-slice `DesktopSeatLock` with takeover check & non-destructive surface check."""
        while True:
            await self._seat_lock.acquire()
            try:
                takeover = await asyncio.to_thread(self.core.is_human_takeover)
            except Exception:
                self._seat_lock.release()
                raise

            if not takeover.takeover:
                break

            # IMMEDIATELY release seat lock before suspending for human takeover recovery!
            self._seat_lock.release()
            self.takeover_pauses += 1
            logger.warning(
                "[Scheduler] Human takeover detected (%s) for task=%s; seat released immediately.",
                takeover.reason,
                task_id,
            )
            resumed = await self._await_takeover_recovery(task_id, takeover)
            if not resumed:
                raise HumanTakeoverPauseError(takeover)
            await asyncio.to_thread(self.core.reset_human_takeover)

        hold_t0 = time.perf_counter()
        snap: UIASnapshot | None = None
        max_elems = max(1, int(uia_max_elements))
        try:
            if expected_hwnd != 0:
                surface_hwnd, need_focus = await asyncio.to_thread(_inspect_active_surface, expected_hwnd)
                if need_focus or wait_settled_ms > 0:
                    await asyncio.to_thread(self.core.focus_window, expected_hwnd, wait_settled_ms)
                    surface_hwnd = expected_hwnd
                snap = await asyncio.to_thread(self.core.uia_snapshot, surface_hwnd, max_elems)
                if (
                    expected_title_substr
                    and surface_hwnd == expected_hwnd
                    and expected_title_substr not in snap.window_title
                ):
                    raise SeatVerificationError(
                        f"Window hwnd={expected_hwnd} title mismatch: expected '{expected_title_substr}', "
                        f"got '{snap.window_title}'"
                    )
            elif take_snapshot:
                snap = await asyncio.to_thread(self.core.uia_snapshot, 0, max_elems)

            yield SeatContext(
                task_id=task_id,
                core=self.core,
                snapshot=snap,
                acquired_at=hold_t0,
            )
        finally:
            hold_s = time.perf_counter() - hold_t0
            warned = hold_s > self.seat_warn_threshold_s
            self.seat_hold_history.append(
                SeatHoldRecord(task_id=task_id, hold_seconds=hold_s, warned=warned)
            )
            if warned:
                logger.warning(
                    "[Scheduler] DesktopSeatLock held for %.2fs (> %.1fs threshold) by task=%s!",
                    hold_s,
                    self.seat_warn_threshold_s,
                    task_id,
                )
            self._seat_lock.release()

    async def submit_batch(
        self,
        subtasks: Sequence[SubTaskSpec],
        runner: Callable[[SubTaskSpec, ProgressCardTracker], Awaitable[Any]],
        *,
        batch_title: str = "⚡ DeskPilot 多任务并行进度",
        receive_id: str | None = None,
        min_progress_interval_s: float = 0.4,
    ) -> tuple[list[Any], ProgressCardTracker]:
        """Run all subtasks concurrently with one shared throttled Feishu progress card."""
        tracker = ProgressCardTracker(
            self.gateway,
            batch_title,
            subtasks,
            min_interval_s=min_progress_interval_s,
            receive_id=receive_id,
        )
        if len(subtasks) > 1 or self.gateway is not None:
            await tracker.start()

        done_events = [asyncio.Event() for _ in subtasks]
        succeeded = [False for _ in subtasks]

        async def _wrapped(idx: int, spec: SubTaskSpec) -> Any:
            if spec.depends_on_prev and idx > 0:
                await done_events[idx - 1].wait()
                if not succeeded[idx - 1]:
                    await tracker.update(
                        spec.task_id, icon="⏭️", status="已跳过", detail="前置应用未就绪，已跳过"
                    )
                    done_events[idx].set()
                    return SimpleNamespace(
                        ok=False, status="skipped", reason="前置应用未就绪，已跳过"
                    )

            self.active_tasks[spec.task_id] = spec.summary
            try:
                await tracker.update(spec.task_id, icon="🔄", status="执行中")
                res = await runner(spec, tracker)
                if getattr(res, "ok", True) is False:
                    res_status = str(getattr(res, "status", "") or "").strip().lower()
                    res_reason = str(
                        getattr(res, "reason", "") or getattr(res, "detail", "") or ""
                    ).strip()[:60]
                    if res_status in ("cancelled",):
                        await tracker.update(
                            spec.task_id, icon="⏹️", status="已取消", detail=res_reason
                        )
                    elif res_status == "superseded":
                        await tracker.update(
                            spec.task_id, icon="🔄", status="已撤回改单", detail=res_reason
                        )
                    elif res_status == "human_handoff":
                        await tracker.update(
                            spec.task_id, icon="⏸️", status="待人工处理", detail=res_reason
                        )
                    else:
                        await tracker.update(
                            spec.task_id, icon="⚠️", status="未完成", detail=res_reason
                        )
                    succeeded[idx] = False
                else:
                    await tracker.update(spec.task_id, icon="✅", status="已完成")
                    succeeded[idx] = True
                return res
            except HumanTakeoverPauseError as exc:
                succeeded[idx] = False
                await tracker.update(spec.task_id, icon="✋", status="真人接管暂停", detail=exc.state.reason)
                return exc
            except Exception as exc:
                succeeded[idx] = False
                logger.exception("[Scheduler] Subtask %s failed: %s", spec.task_id, exc)
                await tracker.update(spec.task_id, icon="❌", status="执行失败", detail=str(exc)[:60])
                return exc
            finally:
                self.active_tasks.pop(spec.task_id, None)
                done_events[idx].set()

        results = list(await asyncio.gather(*(_wrapped(i, s) for i, s in enumerate(subtasks))))
        await tracker.flush(force=True)
        return results, tracker

    def status_summary(self) -> str:
        lines = [
            f"活跃任务数：{len(self.active_tasks)}",
            f"CAP_BG 并发槽位占用：{self._bg_active_count}/{self.max_bg_concurrency}",
            f"DesktopSeatLock 状态：{'占用中' if self._seat_lock.locked() else '空闲'}",
            f"累计让权暂停次数：{self.takeover_pauses}",
        ]
        if self.active_tasks:
            lines.append("运行中任务：" + "；".join(f"{k}({v})" for k, v in self.active_tasks.items()))
        return "\n".join(lines)
