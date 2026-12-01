"""Module entrypoint for `pythonw.exe -X utf8 -B -s -E -m deskpilot.ui`."""

from __future__ import annotations

import argparse
from deskpilot.ui.app import run_desktop_ui


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DeskPilot Zero-VRAM Desktop Control Center")
    parser.add_argument("--config", default=None, help="Optional path to config.toml")
    args = parser.parse_args(argv)
    return run_desktop_ui(config_path=args.config)


if __name__ == "__main__":
    raise SystemExit(main())
