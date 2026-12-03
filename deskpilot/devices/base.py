"""Abstract DeviceDriver protocol, unified 0..1000 coordinate mapping, and observation primitives."""

from __future__ import annotations

import io
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Sequence

from PIL import Image, ImageChops, ImageStat

from deskpilot.core_bridge import UIElement


@dataclass(slots=True)
class ObservationFrame:
    jpeg_bytes: bytes
    width: int
    height: int
    origin_x: int = 0
    origin_y: int = 0
    scope: str = "full"  # "full" | "window"
    hwnd: int = 0
    window_title: str = ""
    uia_elements: list[UIElement] = field(default_factory=list)
    foreground_hwnd: int = 0
    foreground_title: str = ""


@dataclass(slots=True)
class ToolExecResult:
    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    observation: ObservationFrame | None = None
    deliverables: list[str] = field(default_factory=list)
    effect_mad: float | None = None
    local_mad: float | None = None
    mapped_px: tuple[int, int] | None = None


def norm_to_pixel(x_norm: float, y_norm: float, frame: ObservationFrame) -> tuple[int, int]:
    """Map unified 0..1000 normalized coordinates into real screen pixels for `frame`."""
    xn = max(0.0, min(1000.0, float(x_norm)))
    yn = max(0.0, min(1000.0, float(y_norm)))
    w = max(1, int(frame.width))
    h = max(1, int(frame.height))
    px = int(frame.origin_x) + int(round((xn / 1000.0) * (w - 1)))
    py = int(frame.origin_y) + int(round((yn / 1000.0) * (h - 1)))
    return (px, py)


def compute_frame_mad(prev_jpeg: bytes, cur_jpeg: bytes) -> float:
    """Compute mean absolute grayscale difference (0..255) on 160x100 CPU thumbnails."""
    if not prev_jpeg or not cur_jpeg:
        return 255.0
    try:
        with Image.open(io.BytesIO(prev_jpeg)) as im1, Image.open(io.BytesIO(cur_jpeg)) as im2:
            g1 = im1.convert("L").resize((160, 100), Image.Resampling.BILINEAR)
            g2 = im2.convert("L").resize((160, 100), Image.Resampling.BILINEAR)
            diff = ImageChops.difference(g1, g2)
            return float(ImageStat.Stat(diff).mean[0])
    except Exception:
        return 255.0


def compute_roi_mad(
    before_jpeg: bytes,
    after_jpeg: bytes,
    px: int,
    py: int,
    obs: ObservationFrame,
    *,
    box_w: int = 320,
    box_h: int = 160,
) -> float:
    """Compute mean absolute grayscale difference (0..255) inside a local ROI around screen pixel (px, py)."""
    if not before_jpeg or not after_jpeg:
        return 0.0
    try:
        with Image.open(io.BytesIO(before_jpeg)) as im1, Image.open(io.BytesIO(after_jpeg)) as im2:
            g1 = im1.convert("L")
            g2 = im2.convert("L")
            if g1.size != g2.size:
                g2 = g2.resize(g1.size, Image.Resampling.BILINEAR)
            iw, ih = g1.size
            if iw <= 1 or ih <= 1:
                return 0.0
            sx = iw / float(max(1, int(obs.width)))
            sy = ih / float(max(1, int(obs.height)))
            lx = int(round((px - int(obs.origin_x)) * sx))
            ly = int(round((py - int(obs.origin_y)) * sy))
            hw = max(8, int(round(box_w * sx)) // 2)
            hh = max(8, int(round(box_h * sy)) // 2)
            x1 = max(0, min(iw - 1, lx - hw))
            y1 = max(0, min(ih - 1, ly - hh))
            x2 = max(x1 + 1, min(iw, lx + hw))
            y2 = max(y1 + 1, min(ih, ly + hh))
            diff = ImageChops.difference(g1.crop((x1, y1, x2, y2)), g2.crop((x1, y1, x2, y2)))
            return float(ImageStat.Stat(diff).mean[0])
    except Exception:
        return 0.0


def format_uia_brief(elements: Sequence[UIElement], frame: ObservationFrame, limit: int = 40) -> str:
    """Format compact UIA control summaries with unified 0..1000 normalized `@(nx,ny)` coordinates."""
    if not elements:
        return "(无可见 UIA 控件，请直接依据截图 0..1000 坐标操作)"
    w = max(1, int(frame.width))
    h = max(1, int(frame.height))
    lines: list[str] = []
    for el in elements[:limit]:
        cx, cy = el.center
        nx = max(0, min(1000, int(round(((cx - frame.origin_x) / w) * 1000))))
        ny = max(0, min(1000, int(round(((cy - frame.origin_y) / h) * 1000))))
        name = (el.name or "").strip().replace("\n", " ")[:48]
        val = (el.value or "").strip().replace("\n", " ")[:32]
        val_part = f" val={val!r}" if val else ""
        lines.append(f"[{el.role}] {name!r}{val_part} @({nx},{ny})")
    return "\n".join(lines)


class DeviceDriver(ABC):
    """Abstract control interface for any electronic device (Windows desktop, Android ADB, Browser CDP)."""

    device_name: str = "generic_device"

    @property
    @abstractmethod
    def last_observation(self) -> ObservationFrame | None:
        ...

    @abstractmethod
    def tool_schemas(self) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def observe_screen(
        self,
        *,
        scope: str = "full",
        target_hint: str = "",
        include_uia: bool = True,
    ) -> ObservationFrame:
        ...

    @abstractmethod
    async def execute_tool(self, tool_name: str, args: dict[str, Any]) -> ToolExecResult:
        ...
