"""Isolated ChatGPT delegation through the visible Edge interface."""

from __future__ import annotations

import asyncio
import ctypes
import json
import re
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from deskpilot.domain_executors import _default_open_in_edge
from deskpilot.guardrails import GuardrailVerdict, RiskLevel, detect_human_handoff_gate, evaluate_action
from deskpilot.stage_runner import _get_proc_name_lower

HOME = "https://chatgpt.com/"
_CHAT = re.compile(r"/c/[a-f0-9-]{36}", re.I)
_ADDRESS = {"address and search bar", "地址和搜索栏", "地址栏和搜索栏"}
_COMPOSER = {"与 chatgpt 聊天", "向 chatgpt 提问", "询问 chatgpt", "询问任何问题", "ask anything", "message chatgpt", "chat with chatgpt"}
_NEW = {"新聊天", "new chat"}
_PROFILE = {"打开个人资料菜单", "open profile menu"}
_TEMPORARY = {"临时聊天", "temporary chat"}
_SEND = {"发送", "send", "发送消息", "send message", "send prompt", "发送提示"}
_ATTACH = {"添加文件等", "添加文件等内容", "add files and more", "添加照片和文件", "add photos and files"}
_UPLOAD = {"上传文件", "upload files", "添加照片和文件", "add photos and files",
           "添加照片和文件 从计算机上传", "add photos and files upload from computer"}
_COPY = {"复制回复", "复制", "copy response", "copy"}
_BUSY = {"停止生成", "停止回复", "stop generating", "stop streaming", "stop response"}
_LOGIN = {"登录", "登录或注册", "免费注册", "log in", "sign up", "log in or sign up"}
_PROJECT = {"项目说明", "项目设置", "project instructions", "project settings", "在此项目中开始聊天",
            "在此项目中开始新聊天", "new chat in project", "start a chat in this project"}
_FILE_ERRORS = {"上传失败", "文件上传失败", "upload failed", "file upload failed"}
_FILE_NAME = {"文件名", "文件名:", "文件名：", "文件名(n):", "文件名(n)：", "file name", "file name:", "file name(n):"}
_OPEN_FILE = {"打开(o)", "open(o)"}
_REMOVE_ATTACHMENT = re.compile(r"^(?:remove\b|移除|删除(?:文件|附件))", re.I)
_IMAGE_FILES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}


def _name(element):
    return element.name.strip().casefold()


def _control(snap, names, *roles):
    controls = [el for el in snap.elements if el.role in roles and _name(el) in names]
    return controls[0] if len(controls) == 1 else None


def _top_level_url(value: str) -> str:
    raw = value.strip()
    try:
        url = urlsplit(raw if "://" in raw else "https://" + raw)
    except ValueError:
        return ""
    if url.scheme != "https" or url.netloc.lower() != "chatgpt.com" or url.query or url.fragment:
        return ""
    path = url.path or "/"
    return HOME.rstrip("/") + path if path == "/" or _CHAT.fullmatch(path) else ""


class DelegationStopped(RuntimeError):
    def __init__(self, message, handoff=None, hwnd=0):
        super().__init__(message)
        self.handoff = handoff
        self.hwnd = hwnd


@dataclass(slots=True)
class ChatGPTResult:
    ok: bool
    status: str
    detail: str
    reply: str = ""
    conversation_url: str = ""


def _copy_response(core, button):
    """Copy full response text and restore the previous OLE clipboard object."""
    ole = ctypes.OleDLL("ole32")
    user = ctypes.WinDLL("user32")
    kernel = ctypes.WinDLL("kernel32")
    user.GetClipboardData.restype = wintypes.HANDLE
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    ole.OleInitialize(None)
    previous = ctypes.c_void_p()
    changed = None
    try:
        if user.CountClipboardFormats():
            ole.OleGetClipboard(ctypes.byref(previous))
        initial = user.GetClipboardSequenceNumber()
        core.click(*button.center)
        for _ in range(30):
            seq = user.GetClipboardSequenceNumber()
            if seq != initial and user.OpenClipboard(None):
                try:
                    changed = seq
                    handle = user.GetClipboardData(13)
                    ptr = kernel.GlobalLock(handle) if handle else None
                    if ptr:
                        try:
                            return ctypes.wstring_at(ptr).strip()
                        finally:
                            kernel.GlobalUnlock(handle)
                finally:
                    user.CloseClipboard()
            time.sleep(0.035)
        raise DelegationStopped("复制回复后未取得完整文本。")
    finally:
        try:
            if changed is not None and user.GetClipboardSequenceNumber() == changed:
                ole.OleSetClipboard(previous)
        finally:
            if previous.value:
                vtable = ctypes.cast(previous, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
                ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])(previous)
            ole.OleUninitialize()


class ChatGPTWebExecutor:
    def __init__(self, core, scheduler, gateway, stage_runner, *, open_window=None, copy_response=None,
                 poll_s=0.25, page_timeout_s=20.0, reply_timeout_s=240.0):
        self.core = core
        self.scheduler = scheduler
        self.gateway = gateway
        self.stage_runner = stage_runner
        self._open_window = open_window or (lambda url: _default_open_in_edge(url, new_window=True))
        self._copy_response = copy_response or _copy_response
        self.poll_s = poll_s
        self.page_timeout_s = page_timeout_s
        self.reply_timeout_s = reply_timeout_s
        self._last_conversation: dict[str, str] = {}
        self._session = asyncio.Lock()

    def _edge_windows(self):
        return [win for win in self.core.list_windows() if _get_proc_name_lower(win.pid) == "msedge.exe"]

    def _page(self, hwnd, pid):
        if not any(w.hwnd == hwnd and w.pid == pid and w.foreground for w in self._edge_windows()):
            raise DelegationStopped("Edge 委派窗口已切换，操作已停止。")
        snap = self.core.uia_snapshot(hwnd, 500)
        if snap.hwnd != hwnd:
            raise DelegationStopped("无法核对当前 Edge 窗口。")
        address = _control(snap, _ADDRESS, "Edit")
        url = _top_level_url(address.value) if address else ""
        if url and not any(el.role == "Document" and _top_level_url(el.value) == url for el in snap.elements):
            url = ""
        verdict = detect_human_handoff_gate(window_title=snap.window_title, elements=snap.elements)
        if verdict is None and address and any(_name(el) in _LOGIN for el in snap.elements
                                                if el.role in ("Button", "Hyperlink", "Text", "Group")):
            verdict = GuardrailVerdict(RiskLevel.HUMAN_HANDOFF_GATE, "ChatGPT 需要用户登录。")
        if verdict:
            raise DelegationStopped(verdict.reason, verdict, hwnd)
        return snap, url

    @staticmethod
    def _composer(snap):
        return _control(snap, _COMPOSER, "Edit", "Document")

    @staticmethod
    def _project_context(snap):
        return any(_name(el) in _PROJECT for el in snap.elements)

    @classmethod
    def _isolated(cls, snap, url, expected):
        if url != expected or cls._project_context(snap) or cls._composer(snap) is None:
            return False
        if expected != HOME:
            return bool(_CHAT.fullmatch(urlsplit(url).path))
        names = {_name(el) for el in snap.elements if el.enabled}
        return bool(names & _TEMPORARY and names & _NEW and names & _PROFILE) and not names & (_COPY | _BUSY)

    def _verified(self, hwnd, pid, expected):
        snap, url = self._page(hwnd, pid)
        if not self._isolated(snap, url, expected):
            raise DelegationStopped("无法核实项目外对话，已停止委派。")
        return snap

    async def _open(self, task_id, url):
        async with self.scheduler.acquire_desktop_seat(f"{task_id}-open"):
            existing = {win.hwnd for win in await asyncio.to_thread(self._edge_windows)}
            await asyncio.to_thread(self._open_window, url)
        deadline = time.monotonic() + self.page_timeout_s
        while time.monotonic() < deadline:
            async with self.scheduler.acquire_desktop_seat(f"{task_id}-new-check"):
                new = [win for win in await asyncio.to_thread(self._edge_windows) if win.hwnd not in existing]
                if len(new) == 1 and new[0].foreground:
                    target = new[0]
                    snap, current = await asyncio.to_thread(self._page, target.hwnd, target.pid)
                    composer = self._composer(snap)
                    if self._isolated(snap, current, url) and not composer.value.strip():
                        return target.hwnd, target.pid
            await asyncio.sleep(self.poll_s)
        raise DelegationStopped("新窗口未显示可核实的独立 ChatGPT 对话。")

    def _picker(self, pid, hwnd):
        user = ctypes.windll.user32
        windows = self.core.list_windows()
        if not any(win.hwnd == hwnd and win.pid == pid for win in windows):
            return None
        for win in windows:
            if not win.foreground or win.hwnd == hwnd or win.title.casefold() not in ("打开", "open"):
                continue
            class_name = ctypes.create_unicode_buffer(32)
            user.GetClassNameW(wintypes.HWND(win.hwnd), class_name, len(class_name))
            user.GetWindow.restype = wintypes.HWND
            if class_name.value == "#32770" and user.GetWindow(wintypes.HWND(win.hwnd), 4) == hwnd:
                return self.core.uia_snapshot(win.hwnd, 500)
        return None

    def _select_file(self, hwnd, pid, expected, file):
        snap = self._verified(hwnd, pid, expected)
        attach = _control(snap, _ATTACH, "Button")
        if attach is None or not attach.enabled:
            raise DelegationStopped("无法定位 ChatGPT 文件上传入口。")
        self.core.click(*attach.center)
        menu_clicked = False
        for _ in range(50):
            dialog = self._picker(pid, hwnd)
            if dialog is not None:
                self._fill_picker(pid, hwnd, dialog, file)
                return
            if not menu_clicked:
                snap = self._verified(hwnd, pid, expected)
                upload = _control(snap, _UPLOAD, "MenuItem", "Button")
                if upload is not None and upload.enabled and upload.center != attach.center:
                    self.core.click(*upload.center)
                    menu_clicked = True
            time.sleep(0.05)
        raise DelegationStopped("无法核实 ChatGPT 文件选择框及附件路径。")

    def _fill_picker(self, pid, hwnd, dialog, file):
        edit = _control(dialog, _FILE_NAME, "Edit")
        if edit is None:
            raise DelegationStopped("无法定位文件选择框的文件名输入框。")
        self.core.click(*edit.center)
        self.core.hotkey(["ctrl", "a"])
        self.core.paste_text_atomic(str(file))
        checked = self._picker(pid, hwnd)
        if checked is None or checked.hwnd != dialog.hwnd:
            raise DelegationStopped("文件选择框已切换。")
        current = _control(checked, _FILE_NAME, "Edit")
        confirm = _control(checked, _OPEN_FILE, "Button") or _control(checked, {"打开", "open"}, "Button")
        if current is None or current.value.strip('"') != str(file) or confirm is None or not confirm.enabled:
            raise DelegationStopped("文件选择框中的文件路径或打开按钮无法核对。")
        self.core.click(*confirm.center)

    @staticmethod
    def _attachment_matches(snap, file):
        names = {_name(el) for el in snap.elements if el.role in ("Button", "Image", "Text", "Group", "Hyperlink")}
        images = {_name(el) for el in snap.elements if el.role == "Image"}
        buttons = {_name(el) for el in snap.elements if el.role == "Button"}
        name = file.name.casefold()
        if name in names:
            return {name}
        if file.suffix.lower() not in _IMAGE_FILES:
            return set()
        # The preview chip can be renamed to stem(n).webp when the upload is transcoded.
        stem = re.escape(file.stem.casefold())
        return {
            preview for preview in images
            if re.fullmatch(stem + r"(?: ?\([1-9][0-9]*\))?\.webp", preview)
            and buttons & {preview, f"移除“{preview}”", f"remove “{preview}”", f'remove "{preview}"'}
        }

    @classmethod
    def _attachments(cls, snap, files):
        if any(_name(el) in _FILE_ERRORS or (
            el.role == "ProgressBar" and ("上传" in el.name or "upload" in _name(el))
        ) for el in snap.elements):
            return False
        matches = [cls._attachment_matches(snap, file) for file in files]
        return all(len(found) == 1 for found in matches) and len(set().union(*matches)) == len(files)

    @classmethod
    def _attachment_signature(cls, snap, files):
        expected = set().union(*(cls._attachment_matches(snap, f) for f in files))
        return sorted((el.role, _name(el), el.value) for el in snap.elements
                      if (_name(el) in expected or _REMOVE_ATTACHMENT.match(_name(el))
                          or any(_name(el) in (f"remove {name}", f"移除 {name}") for name in expected)))

    async def _upload(self, task_id, hwnd, pid, expected, files):
        for file in files:
            deadline = time.monotonic() + self.page_timeout_s
            while time.monotonic() < deadline:
                async with self.scheduler.acquire_desktop_seat(f"{task_id}-file"):
                    snap = await asyncio.to_thread(self._verified, hwnd, pid, expected)
                    attach = _control(snap, _ATTACH, "Button")
                    if attach is not None and attach.enabled:
                        await asyncio.to_thread(self._select_file, hwnd, pid, expected, file)
                        break
                await asyncio.sleep(self.poll_s)
            else:
                raise DelegationStopped("ChatGPT 文件上传入口未就绪。")
            deadline = time.monotonic() + self.page_timeout_s
            while time.monotonic() < deadline:
                async with self.scheduler.acquire_desktop_seat(f"{task_id}-file-check"):
                    if await asyncio.to_thread(self._picker, pid, hwnd) is None:
                        snap = await asyncio.to_thread(self._verified, hwnd, pid, expected)
                        if self._attachments(snap, (file,)):
                            break
                await asyncio.sleep(self.poll_s)
            else:
                raise DelegationStopped(f"未核实附件「{file.name}」上传成功。")

    def _draft(self, hwnd, pid, expected, prompt, files):
        snap = self._verified(hwnd, pid, expected)
        composer = self._composer(snap)
        if composer.value.strip() or not self._attachments(snap, files):
            raise DelegationStopped("输入框或附件状态已变化，未粘贴任务正文。")
        self.core.click(*composer.center)
        self._verified(hwnd, pid, expected)
        self.core.paste_text_atomic(prompt)

    def _checked_send(self, hwnd, pid, expected, prompt, files):
        snap = self._verified(hwnd, pid, expected)
        composer = self._composer(snap)
        send = _control(snap, _SEND, "Button")
        normalize = lambda text: text.replace("\r\n", "\n").strip()
        if (normalize(composer.value) != normalize(prompt)
                or send is None or not send.enabled or not self._attachments(snap, files)):
            raise DelegationStopped("发送目标、正文或附件无法复核，已停止发送。")
        return send, snap

    def _submit(self, hwnd, pid, expected, prompt, files, approved_attachments):
        send, fresh = self._checked_send(hwnd, pid, expected, prompt, files)
        if self._attachment_signature(fresh, files) != approved_attachments:
            raise DelegationStopped("审批后附件状态已变化，已停止发送。")
        self.core.click(*send.center)

    async def _reply(self, task_id, hwnd, pid, expected, initial_copy_count, prompt):
        deadline = time.monotonic() + self.reply_timeout_s
        last_url = expected if expected != HOME else ""
        stable = 0
        observed_turn = False
        while time.monotonic() < deadline:
            async with self.scheduler.acquire_desktop_seat(f"{task_id}-reply"):
                snap, url = await asyncio.to_thread(self._page, hwnd, pid)
                if self._project_context(snap) or (last_url and url != last_url):
                    raise DelegationStopped("等待回复时已离开获批的对话。")
                if url and url != HOME:
                    last_url = url
                    controls = [el for el in snap.elements if el.role == "Button"]
                    copies = [el for el in controls if _name(el) in _COPY and el.enabled]
                    busy = any(_name(el) in _BUSY for el in controls)
                    observed_turn = observed_turn or busy or any(
                        el.role in ("Text", "Group", "ListItem") and el.name.strip() == prompt.strip()
                        for el in snap.elements
                    )
                    stable = stable + 1 if observed_turn and len(copies) > initial_copy_count and not busy else 0
                    if stable >= 2:
                        text = await asyncio.to_thread(self._copy_response, self.core, copies[-1])
                        if text:
                            return ChatGPTResult(True, "completed", "已取得 ChatGPT 回复。", text, url)
            await asyncio.sleep(max(self.poll_s, 0.5))
        raise DelegationStopped("未能核实本轮完整回复。")

    async def execute(self, task_id, prompt, *, files=(), receive_id, continue_task=False, conversation_url=""):
        async with self._session:
            try:
                expected = HOME
                if continue_task:
                    recorded = self._last_conversation.get(receive_id, "")
                    expected = conversation_url or recorded
                    if expected != recorded or not _CHAT.fullmatch(urlsplit(expected).path):
                        raise DelegationStopped("没有可核实属于该任务的对话。")
                paths = tuple(dict.fromkeys(Path(f).resolve(strict=True) for f in files))
                if any(not f.is_file() or f.name.casefold() == "config.toml" for f in paths):
                    raise DelegationStopped("附件路径无效。")
                if len({f.name.casefold() for f in paths}) != len(paths) or not prompt.strip():
                    raise DelegationStopped("附件名称无法唯一核验，或任务正文为空。")
                hwnd, pid = await self._open(task_id, expected)
                await self._upload(task_id, hwnd, pid, expected, paths)
                async with self.scheduler.acquire_desktop_seat(f"{task_id}-draft"):
                    await asyncio.to_thread(self._draft, hwnd, pid, expected, prompt, paths)
                    send, snap = await asyncio.to_thread(self._checked_send, hwnd, pid, expected, prompt, paths)
                    approved_attachments = self._attachment_signature(snap, paths)
                    initial_copy_count = sum(el.role == "Button" and _name(el) in _COPY for el in snap.elements)
                    verdict = evaluate_action({"type": "click", "intent": "发送"}, target_element=send,
                                              window_title=snap.window_title, elements=snap.elements, action_intent="发送")
                    if verdict.level != RiskLevel.RED_LIGHT:
                        raise DelegationStopped("未能进入发送红灯审批。")
                    preview = await asyncio.to_thread(self.core.capture_screen, hwnd, [send.to_som_box()])
                approval_id = f"{task_id}-chatgpt-{uuid4().hex}"
                payload = json.dumps({"对话": expected, "正文": prompt, "附件": [p.name for p in paths]},
                                     ensure_ascii=False).replace(chr(96), r"\u0060").replace("<", r"\u003c")
                fence = chr(96) * 3
                await self.gateway.send_approval_card_async(
                    task_id=approval_id, action_summary=f"等待发送审批（ChatGPT）\n{fence}json\n{payload}\n{fence}",
                    red_box_jpeg_bytes=preview.data, receive_id=receive_id,
                )
                try:
                    decision = await self.gateway.wait_for_approval(approval_id)
                except asyncio.TimeoutError as exc:
                    raise DelegationStopped("发送审批超时。") from exc
                if decision.task_id != approval_id or decision.action.lower() not in ("approve", "confirm", "submit", "ok"):
                    raise DelegationStopped("发送审批未通过。")
                async with self.scheduler.acquire_desktop_seat(f"{task_id}-send"):
                    await asyncio.to_thread(self._submit, hwnd, pid, expected, prompt, paths, approved_attachments)
                result = await self._reply(task_id, hwnd, pid, expected, initial_copy_count, prompt)
                self._last_conversation[receive_id] = result.conversation_url
                return result
            except DelegationStopped as exc:
                if exc.handoff is not None:
                    await self.stage_runner._notify_human_handoff(task_id, exc.hwnd, exc.handoff, receive_id=receive_id)
                    return ChatGPTResult(False, "human_handoff", str(exc))
                return ChatGPTResult(False, "error", str(exc))
            except (OSError, RuntimeError):
                return ChatGPTResult(False, "error", "ChatGPT 网页委派未完成，已停止操作。")

