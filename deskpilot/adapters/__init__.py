"""High-frequency desktop scenario adapters (Layer 2 & 3)."""

from deskpilot.adapters.antigravity_ctl import AntigravityController, AntigravityResult
from deskpilot.adapters.app_launcher import AppCatalog, AppEntry, AppLauncher, LaunchResult
from deskpilot.adapters.im_messenger import IMMessenger, IMSendResult

__all__ = [
    "AntigravityController",
    "AntigravityResult",
    "AppCatalog",
    "AppEntry",
    "AppLauncher",
    "LaunchResult",
    "IMMessenger",
    "IMSendResult",
]
