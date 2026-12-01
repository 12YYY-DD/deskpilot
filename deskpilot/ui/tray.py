"""Pure Win32 ctypes System Tray Icon (zero third-party dependencies, 64-bit handle safe).

Features:
- Left double-click: restore / raise DeskPilot main window
- Right-click native popup menu:
    1. 打开 DeskPilot
    2. 复位真人接管
    3. 退出软件
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import threading
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_COMMAND = 0x0111
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100

MENU_ID_OPEN = 1001
MENU_ID_RESET_TAKEOVER = 1002
MENU_ID_EXIT = 1003

LRESULT = ctypes.c_ssize_t
WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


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


def _setup_win32_apis() -> tuple[Any, Any, Any]:
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    s32 = ctypes.WinDLL("shell32", use_last_error=True)

    u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.DefWindowProcW.restype = LRESULT
    u32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    u32.RegisterClassExW.restype = wintypes.ATOM
    u32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    u32.CreateWindowExW.restype = wintypes.HWND
    u32.DestroyWindow.argtypes = [wintypes.HWND]
    u32.DestroyWindow.restype = wintypes.BOOL
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.PostMessageW.restype = wintypes.BOOL
    u32.PostQuitMessage.argtypes = [ctypes.c_int]
    u32.PostQuitMessage.restype = None
    u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    u32.GetMessageW.restype = wintypes.BOOL
    u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u32.TranslateMessage.restype = wintypes.BOOL
    u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u32.DispatchMessageW.restype = LRESULT
    u32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    u32.LoadImageW.restype = wintypes.HANDLE
    u32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    u32.LoadIconW.restype = wintypes.HICON
    u32.DestroyIcon.argtypes = [wintypes.HICON]
    u32.DestroyIcon.restype = wintypes.BOOL
    u32.CreatePopupMenu.argtypes = []
    u32.CreatePopupMenu.restype = wintypes.HMENU
    u32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    u32.AppendMenuW.restype = wintypes.BOOL
    u32.DestroyMenu.argtypes = [wintypes.HMENU]
    u32.DestroyMenu.restype = wintypes.BOOL
    u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    u32.GetCursorPos.restype = wintypes.BOOL
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    u32.SetForegroundWindow.restype = wintypes.BOOL
    u32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
    ]
    u32.TrackPopupMenu.restype = wintypes.BOOL

    k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k32.GetModuleHandleW.restype = wintypes.HMODULE

    s32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    s32.Shell_NotifyIconW.restype = wintypes.BOOL
    return u32, k32, s32


class Win32TrayIcon:
    """Background Win32 message-window thread managing DeskPilot's system tray icon."""

    def __init__(
        self,
        *,
        icon_path: Path | None = None,
        tooltip: str = "DeskPilot 桌面控制中心",
        on_open: Callable[[], None] | None = None,
        on_reset_takeover: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self.icon_path = Path(icon_path) if icon_path else None
        self.tooltip = tooltip[:120]
        self._on_open = on_open
        self._on_reset_takeover = on_reset_takeover
        self._on_exit = on_exit

        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._hicon: int = 0
        self._owns_hicon: bool = False
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._wndproc_ref: object | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._stopped.clear()
        self._thread = threading.Thread(target=self._run_loop, name="deskpilot-win32-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        self._stopped.set()
        hwnd = self._hwnd
        if hwnd:
            try:
                u32 = ctypes.WinDLL("user32")
                u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                u32.PostMessageW.restype = wintypes.BOOL
                u32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        try:
            u32, k32, s32 = _setup_win32_apis()
        except Exception as exc:
            logger.warning("[Tray] Failed binding Win32 APIs: %s", exc)
            self._ready.set()
            return

        hinst = k32.GetModuleHandleW(None)
        class_name = f"DeskPilotTrayMsgWin_{id(self)}"

        def _dispatch_cb(cb: Callable[[], None] | None) -> None:
            if cb is not None:
                try:
                    cb()
                except Exception as exc:
                    logger.debug("[Tray] Callback error: %s", exc)

        def _show_context_menu(hwnd: int) -> None:
            hmenu = u32.CreatePopupMenu()
            if not hmenu:
                return
            try:
                u32.AppendMenuW(hmenu, MF_STRING, MENU_ID_OPEN, "打开 DeskPilot")
                u32.AppendMenuW(hmenu, MF_STRING, MENU_ID_RESET_TAKEOVER, "复位真人接管")
                u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
                u32.AppendMenuW(hmenu, MF_STRING, MENU_ID_EXIT, "退出软件")

                pt = wintypes.POINT()
                u32.GetCursorPos(ctypes.byref(pt))
                u32.SetForegroundWindow(wintypes.HWND(hwnd))
                cmd = int(
                    u32.TrackPopupMenu(
                        hmenu,
                        TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_RETURNCMD,
                        pt.x,
                        pt.y,
                        0,
                        wintypes.HWND(hwnd),
                        None,
                    )
                )
                u32.PostMessageW(wintypes.HWND(hwnd), 0, 0, 0)
                if cmd == MENU_ID_OPEN:
                    _dispatch_cb(self._on_open)
                elif cmd == MENU_ID_RESET_TAKEOVER:
                    _dispatch_cb(self._on_reset_takeover)
                elif cmd == MENU_ID_EXIT:
                    _dispatch_cb(self._on_exit)
            finally:
                u32.DestroyMenu(hmenu)

        def _wnd_proc(hwnd: int, msg: int, wp: int, lp: int) -> int:
            if msg == WM_TRAYICON:
                event_id = lp & 0xFFFF
                if event_id == WM_LBUTTONDBLCLK:
                    _dispatch_cb(self._on_open)
                elif event_id == WM_RBUTTONUP:
                    _show_context_menu(hwnd)
                return 0
            if msg == WM_CLOSE:
                u32.DestroyWindow(wintypes.HWND(hwnd))
                return 0
            if msg == WM_DESTROY:
                u32.PostQuitMessage(0)
                return 0
            return int(u32.DefWindowProcW(wintypes.HWND(hwnd), msg, wp, lp))

        cb = WNDPROCTYPE(_wnd_proc)
        self._wndproc_ref = cb

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = cb
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        u32.RegisterClassExW(ctypes.byref(wc))

        hwnd = int(
            u32.CreateWindowExW(
                0, class_name, "DeskPilotTrayHidden", 0,
                0, 0, 0, 0, 0, 0, hinst, None,
            )
            or 0
        )
        if not hwnd:
            self._ready.set()
            return
        self._hwnd = hwnd

        hicon = 0
        if self.icon_path and self.icon_path.is_file():
            hicon = int(
                u32.LoadImageW(
                    None,
                    str(self.icon_path),
                    IMAGE_ICON,
                    0,
                    0,
                    LR_LOADFROMFILE | LR_DEFAULTSIZE,
                )
                or 0
            )
            if hicon:
                self._owns_hicon = True
        if not hicon:
            hicon = int(u32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR)) or 0)
        self._hicon = hicon

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = wintypes.HWND(hwnd)
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = wintypes.HICON(hicon)
        nid.szTip = self.tooltip
        s32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        self._ready.set()

        try:
            msg = wintypes.MSG()
            while not self._stopped.is_set() and u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            try:
                s32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            except Exception:
                pass
            if self._owns_hicon and self._hicon:
                try:
                    u32.DestroyIcon(wintypes.HICON(self._hicon))
                except Exception:
                    pass
            self._hwnd = 0
            self._hicon = 0
