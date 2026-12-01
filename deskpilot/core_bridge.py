"""Zero-overhead ctypes bridge for DeskPilot's C++20 native engine (deskcore.dll).

Architecture Layers:
- Layer 1 (Observer): DXGI/GDI screen capture, SIMD MAD frame-settled detector,
  single-shot IUIAutomationCacheRequest tree snapshot with IoU merge & Z-order occlusion culling.
- Layer 3 (Executor): DPI Per-Monitor v2 SendInput with magic extraInfo signature (0x41475901),
  reliable window focus, atomic clipboard transactions, and <0.1ms physical takeover hook.
"""

from __future__ import annotations

import ctypes
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

DESKCORE_MAGIC_EXTRA_INFO: int = 0x41475901


class DeskCoreError(RuntimeError):
    """Raised when a native deskcore.dll call fails."""

    def __init__(self, message: str, code: int = -1) -> None:
        super().__init__(f"[deskcore err={code}] {message}")
        self.code = code


@dataclass(slots=True)
class UIElement:
    id: int
    role: str
    name: str
    value: str
    rect: tuple[int, int, int, int]
    enabled: bool = True
    z_layer: int = 0

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.rect
        return ((x1 + x2) // 2, (y1 + y2) // 2)

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])

    def to_som_box(self, color: str = "red") -> dict[str, Any]:
        return {"id": self.id, "rect": list(self.rect), "color": color}


@dataclass(slots=True)
class UIASnapshot:
    window_title: str
    hwnd: int
    rect: tuple[int, int, int, int]
    elapsed_ms: float
    elements: list[UIElement] = field(default_factory=list)
    occluder_count: int = 0
    culled_count: int = 0

    def find_by_name(self, name: str, role: str | None = None, exact: bool = True) -> UIElement | None:
        for el in self.elements:
            if role is not None and el.role != role:
                continue
            if exact:
                if el.name == name:
                    return el
            else:
                if name in el.name:
                    return el
        return None


@dataclass(slots=True)
class WindowEntry:
    hwnd: int
    title: str
    pid: int
    rect: tuple[int, int, int, int]
    minimized: bool
    foreground: bool


@dataclass(slots=True)
class CaptureResult:
    data: bytes
    width: int
    height: int
    origin_x: int
    origin_y: int
    backend: str
    format: str
    boxes_drawn: int
    elapsed_ms: float


@dataclass(slots=True)
class FrameSettledResult:
    final_mad: float
    settled: bool
    elapsed_ms: float


@dataclass(slots=True)
class TakeoverState:
    takeover: bool
    reason: str
    distance_px: float
    timestamp_ms: int


def default_dll_path() -> Path:
    env_override = os.environ.get("DESKCORE_DLL")
    if env_override:
        return Path(env_override)
    return Path(__file__).resolve().parent / "_bin" / "deskcore.dll"


class DeskCore:
    """Thread-safe ctypes wrapper around deskcore.dll with automatic buffer cleanup."""

    def __init__(self, dll_path: str | Path | None = None, auto_init: bool = False, enable_takeover_hook: bool = True) -> None:
        self.dll_path = Path(dll_path) if dll_path else default_dll_path()
        if not self.dll_path.is_file():
            raise FileNotFoundError(
                f"deskcore.dll not found at {self.dll_path}. Run scripts\\Build-Native.ps1 first."
            )

        # Python 3.8+ default winmode enforces safe DLL loading without PATH scanning,
        # which directly validates that MinGW runtime libraries were statically linked.
        self._lib = ctypes.CDLL(str(self.dll_path))
        self._bind_signatures()
        self._initialized = False

        if auto_init:
            self.init(enable_takeover_hook=enable_takeover_hook)

    def _bind_signatures(self) -> None:
        lib = self._lib

        lib.deskcore_init.argtypes = [ctypes.c_int]
        lib.deskcore_init.restype = ctypes.c_int

        lib.deskcore_shutdown.argtypes = []
        lib.deskcore_shutdown.restype = None

        lib.deskcore_free_buffer.argtypes = [ctypes.c_void_p]
        lib.deskcore_free_buffer.restype = None

        lib.deskcore_capture_screen.argtypes = [
            ctypes.c_int64,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.deskcore_capture_screen.restype = ctypes.c_int

        lib.deskcore_wait_frame_settled.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_double]
        lib.deskcore_wait_frame_settled.restype = ctypes.c_double

        lib.deskcore_uia_snapshot.argtypes = [
            ctypes.c_int64,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.deskcore_uia_snapshot.restype = ctypes.c_int

        lib.deskcore_list_windows.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.deskcore_list_windows.restype = ctypes.c_int

        lib.deskcore_focus_window.argtypes = [ctypes.c_int64, ctypes.c_int]
        lib.deskcore_focus_window.restype = ctypes.c_int

        lib.deskcore_input_action.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        lib.deskcore_input_action.restype = ctypes.c_int

        lib.deskcore_get_volume.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        lib.deskcore_get_volume.restype = ctypes.c_int

        lib.deskcore_paste_text_atomic.argtypes = [ctypes.c_char_p, ctypes.c_int]
        lib.deskcore_paste_text_atomic.restype = ctypes.c_int

        lib.deskcore_paste_image_atomic.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        lib.deskcore_paste_image_atomic.restype = ctypes.c_int

        lib.deskcore_paste_files_atomic.argtypes = [ctypes.c_char_p, ctypes.c_int]
        lib.deskcore_paste_files_atomic.restype = ctypes.c_int

        lib.deskcore_is_human_takeover.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.deskcore_is_human_takeover.restype = ctypes.c_int

        lib.deskcore_reset_human_takeover.argtypes = []
        lib.deskcore_reset_human_takeover.restype = None

    def _consume_cstr(self, ptr: ctypes.c_void_p) -> str:
        if not ptr.value:
            return ""
        try:
            raw = ctypes.string_at(ptr.value)
            return raw.decode("utf-8", errors="replace")
        finally:
            self._lib.deskcore_free_buffer(ptr)

    def init(self, enable_takeover_hook: bool = True) -> None:
        rc = self._lib.deskcore_init(1 if enable_takeover_hook else 0)
        if rc != 0:
            raise DeskCoreError("deskcore_init failed", rc)
        self._initialized = True

    def shutdown(self) -> None:
        if self._initialized:
            self._lib.deskcore_shutdown()
            self._initialized = False

    def __enter__(self) -> "DeskCore":
        if not self._initialized:
            self.init(enable_takeover_hook=True)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.shutdown()

    # --- Layer 1: High-Speed Observer ---

    def capture_screen(
        self,
        target_hwnd: int = 0,
        boxes: Sequence[dict[str, Any]] | None = None,
        fmt: str = "jpeg",
        quality: int = 82,
    ) -> CaptureResult:
        boxes_bytes = json.dumps(list(boxes), ensure_ascii=False).encode("utf-8") if boxes else None
        out_bytes = ctypes.c_void_p()
        out_len = ctypes.c_int(0)
        out_meta = ctypes.c_void_p()

        rc = self._lib.deskcore_capture_screen(
            int(target_hwnd),
            boxes_bytes,
            fmt.encode("ascii"),
            int(quality),
            ctypes.byref(out_bytes),
            ctypes.byref(out_len),
            ctypes.byref(out_meta),
        )
        try:
            meta_str = self._consume_cstr(out_meta)
            if rc != 0:
                raise DeskCoreError(f"deskcore_capture_screen failed (meta={meta_str})", rc)
            if not out_bytes.value or out_len.value <= 0:
                raise DeskCoreError("deskcore_capture_screen returned empty buffer", -99)
            data = ctypes.string_at(out_bytes.value, out_len.value)
        finally:
            if out_bytes.value:
                self._lib.deskcore_free_buffer(out_bytes)

        meta = json.loads(meta_str) if meta_str else {}
        return CaptureResult(
            data=data,
            width=int(meta.get("width", 0)),
            height=int(meta.get("height", 0)),
            origin_x=int(meta.get("origin_x", 0)),
            origin_y=int(meta.get("origin_y", 0)),
            backend=str(meta.get("backend", "unknown")),
            format=str(meta.get("format", fmt)),
            boxes_drawn=int(meta.get("boxes_drawn", 0)),
            elapsed_ms=float(meta.get("elapsed_ms", 0.0)),
        )

    def wait_frame_settled(
        self,
        timeout_ms: int = 1000,
        poll_interval_ms: int = 80,
        mad_threshold: float = 1.6,
    ) -> FrameSettledResult:
        t0 = time.perf_counter()
        mad = float(
            self._lib.deskcore_wait_frame_settled(
                int(timeout_ms), int(poll_interval_ms), float(mad_threshold)
            )
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        if mad < 0.0:
            raise DeskCoreError("deskcore_wait_frame_settled capture error", int(mad))
        return FrameSettledResult(
            final_mad=mad,
            settled=(mad <= mad_threshold),
            elapsed_ms=elapsed,
        )

    def uia_snapshot(self, target_hwnd: int = 0, max_elements: int = 80) -> UIASnapshot:
        out_json = ctypes.c_void_p()
        rc = self._lib.deskcore_uia_snapshot(int(target_hwnd), int(max_elements), ctypes.byref(out_json))
        raw = self._consume_cstr(out_json)
        if rc != 0:
            raise DeskCoreError("deskcore_uia_snapshot failed", rc)

        obj = json.loads(raw)
        rect_list = obj.get("rect", [0, 0, 0, 0])
        elements: list[UIElement] = []
        for item in obj.get("elements", []):
            r = item.get("rect", [0, 0, 0, 0])
            elements.append(
                UIElement(
                    id=int(item["id"]),
                    role=str(item["role"]),
                    name=str(item.get("name", "")),
                    value=str(item.get("value", "")),
                    rect=(int(r[0]), int(r[1]), int(r[2]), int(r[3])),
                    enabled=bool(item.get("enabled", True)),
                    z_layer=int(item.get("z_layer", 0)),
                )
            )

        return UIASnapshot(
            window_title=str(obj.get("window_title", "")),
            hwnd=int(obj.get("hwnd", 0)),
            rect=(int(rect_list[0]), int(rect_list[1]), int(rect_list[2]), int(rect_list[3])),
            elapsed_ms=float(obj.get("elapsed_ms", 0.0)),
            elements=elements,
            occluder_count=int(obj.get("occluder_count", 0)),
            culled_count=int(obj.get("culled_count", 0)),
        )

    # --- Layer 3: Native Executor & Physical Takeover ---

    def list_windows(self) -> list[WindowEntry]:
        out_json = ctypes.c_void_p()
        rc = self._lib.deskcore_list_windows(ctypes.byref(out_json))
        raw = self._consume_cstr(out_json)
        if rc != 0:
            raise DeskCoreError("deskcore_list_windows failed", rc)

        obj = json.loads(raw)
        result: list[WindowEntry] = []
        for w in obj.get("windows", []):
            r = w.get("rect", [0, 0, 0, 0])
            result.append(
                WindowEntry(
                    hwnd=int(w["hwnd"]),
                    title=str(w["title"]),
                    pid=int(w["pid"]),
                    rect=(int(r[0]), int(r[1]), int(r[2]), int(r[3])),
                    minimized=bool(w.get("minimized", False)),
                    foreground=bool(w.get("foreground", False)),
                )
            )
        return result

    def focus_window(self, hwnd: int, wait_settled_ms: int = 0) -> int:
        rc = self._lib.deskcore_focus_window(int(hwnd), int(wait_settled_ms))
        if rc < 0:
            raise DeskCoreError(f"deskcore_focus_window failed for hwnd={hwnd}", rc)
        return rc

    def input_action(self, action: dict[str, Any]) -> None:
        payload = json.dumps(action, ensure_ascii=False).encode("utf-8")
        out_err = ctypes.c_void_p()
        rc = self._lib.deskcore_input_action(payload, ctypes.byref(out_err))
        err_msg = self._consume_cstr(out_err)
        if rc != 0:
            raise DeskCoreError(err_msg or f"deskcore_input_action failed for {action}", rc)

    def click(self, x: int, y: int, button: str = "left") -> None:
        self.input_action({"type": "click", "x": int(x), "y": int(y), "button": button})

    def double_click(self, x: int, y: int) -> None:
        self.input_action({"type": "double_click", "x": int(x), "y": int(y)})

    def right_click(self, x: int, y: int) -> None:
        self.input_action({"type": "right_click", "x": int(x), "y": int(y)})

    def move(self, x: int, y: int) -> None:
        self.input_action({"type": "move", "x": int(x), "y": int(y)})

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 10) -> None:
        self.input_action(
            {"type": "drag", "x1": int(x1), "y1": int(y1), "x2": int(x2), "y2": int(y2), "steps": int(steps)}
        )

    def scroll(self, delta: int, x: int | None = None, y: int | None = None) -> None:
        act: dict[str, Any] = {"type": "scroll", "delta": int(delta)}
        if x is not None and y is not None:
            act["x"] = int(x)
            act["y"] = int(y)
        self.input_action(act)

    def key(self, key_name: str, allow_esc: bool = False) -> None:
        self.input_action({"type": "key", "key": key_name, "allow_esc": bool(allow_esc)})

    def hotkey(self, keys: Sequence[str], allow_esc: bool = False) -> None:
        self.input_action({"type": "hotkey", "keys": list(keys), "allow_esc": bool(allow_esc)})

    def paste_text_atomic(self, text: str, restore_clipboard: bool = True) -> None:
        rc = self._lib.deskcore_paste_text_atomic(text.encode("utf-8"), 1 if restore_clipboard else 0)
        if rc != 0:
            raise DeskCoreError("deskcore_paste_text_atomic failed", rc)

    def paste_image_atomic(self, img_bytes: bytes, restore_clipboard: bool = True) -> None:
        if not img_bytes:
            raise ValueError("img_bytes must not be empty")
        buf = ctypes.create_string_buffer(img_bytes, len(img_bytes))
        rc = self._lib.deskcore_paste_image_atomic(buf, len(img_bytes), 1 if restore_clipboard else 0)
        if rc != 0:
            raise DeskCoreError("deskcore_paste_image_atomic failed", rc)

    def paste_files_atomic(self, file_paths: Sequence[str | Path], restore_clipboard: bool = True) -> None:
        norm = [str(Path(p)) for p in file_paths if str(p).strip()]
        if not norm:
            raise ValueError("file_paths must not be empty")
        payload = json.dumps(norm, ensure_ascii=False).encode("utf-8")
        rc = self._lib.deskcore_paste_files_atomic(payload, 1 if restore_clipboard else 0)
        if rc != 0:
            raise DeskCoreError("deskcore_paste_files_atomic failed", rc)

    def get_volume(self) -> tuple[int, bool]:
        out_level = ctypes.c_int(0)
        out_muted = ctypes.c_int(0)
        rc = self._lib.deskcore_get_volume(ctypes.byref(out_level), ctypes.byref(out_muted))
        if rc != 0:
            raise DeskCoreError("deskcore_get_volume failed (no default audio render endpoint)", rc)
        return (int(out_level.value), bool(out_muted.value != 0))

    def set_volume(
        self,
        level: int | None = None,
        *,
        delta: int | None = None,
        mute: bool | None = None,
    ) -> str:
        before: tuple[int, bool] | None = None
        try:
            before = self.get_volume()
        except DeskCoreError:
            before = None

        act: dict[str, Any] = {"type": "set_volume"}
        if level is not None:
            act["level"] = max(0, min(100, int(level)))
        if delta is not None:
            act["delta"] = max(-100, min(100, int(delta)))
        if mute is not None:
            act["mute"] = bool(mute)
        self.input_action(act)

        after: tuple[int, bool] | None = None
        try:
            after = self.get_volume()
        except DeskCoreError:
            after = None

        if before is not None and after is not None:
            if before[1] != after[1]:
                return f"volume: {before[0]}% -> {after[0]}% (muted={after[1]}, was_muted={before[1]})"
            return f"volume: {before[0]}% -> {after[0]}% (muted={after[1]})"
        if after is not None:
            return f"volume: {after[0]}% (muted={after[1]})"
        return "volume: updated"

    def is_human_takeover(self) -> TakeoverState:
        out_json = ctypes.c_void_p()
        flag = self._lib.deskcore_is_human_takeover(ctypes.byref(out_json))
        raw = self._consume_cstr(out_json)
        data = json.loads(raw) if raw else {}
        return TakeoverState(
            takeover=bool(flag != 0 or data.get("takeover", False)),
            reason=str(data.get("reason", "")),
            distance_px=float(data.get("distance_px", 0.0)),
            timestamp_ms=int(data.get("timestamp_ms", 0)),
        )

    def reset_human_takeover(self) -> None:
        self._lib.deskcore_reset_human_takeover()
