"""DeskPilot v2.0 Device & Object Control System (`deskpilot.devices`)."""

from deskpilot.devices.app_catalog import AppCatalog, AppEntry, launch_target_nonblocking
from deskpilot.devices.base import (
    DeviceDriver,
    ObservationFrame,
    ToolExecResult,
    compute_frame_mad,
    compute_roi_mad,
    format_uia_brief,
    norm_to_pixel,
)
from deskpilot.devices.windows_desktop import WindowsDesktopDriver, run_powershell_utf8

__all__ = [
    "AppCatalog",
    "AppEntry",
    "DeviceDriver",
    "ObservationFrame",
    "ToolExecResult",
    "WindowsDesktopDriver",
    "compute_frame_mad",
    "compute_roi_mad",
    "format_uia_brief",
    "launch_target_nonblocking",
    "norm_to_pixel",
    "run_powershell_utf8",
]
