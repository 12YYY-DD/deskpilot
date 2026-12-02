"""Abstract DeviceDriver protocol, unified 0..1000 coordinate mapping, and observation primitives."""

from __future__ import annotations

import io
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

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


@dataclass(slots=True)
class ToolExecResult:
    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    observation: ObservationFrame | None = None
    deliverables: list[str] = field(default_factory=list)
    effect_mad: float | None = None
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
