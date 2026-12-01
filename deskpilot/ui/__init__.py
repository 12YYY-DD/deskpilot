"""Phase 6 Zero-VRAM Desktop Control Center (`tkinter`/`ttk` + Pillow + Win32 ctypes)."""

from __future__ import annotations

__all__ = ["run_desktop_ui"]


def run_desktop_ui(config_path: str | None = None) -> int:
    from deskpilot.ui.app import run_desktop_ui as _run

    return _run(config_path=config_path)
