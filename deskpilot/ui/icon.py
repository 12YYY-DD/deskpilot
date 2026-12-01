"""Multi-size application icon generator (`deskpilot/assets/deskpilot.ico`, pure Pillow CPU)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ICON_SIZES: tuple[tuple[int, int], ...] = ((16, 16), (32, 32), (48, 48), (256, 256))


def default_icon_path() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "deskpilot.ico"


def _render_dp_emblem(size: int = 256) -> Image.Image:
    """Render a crisp dark-navy tech DP emblem at 256x256 for multi-size ICO export."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(size * 0.06)
    radius = int(size * 0.22)

    # Outer deep-navy rounded tile
    draw.rounded_rectangle(
        [(pad, pad), (size - pad, size - pad)],
        radius=radius,
        fill=(12, 24, 46, 255),
        outline=(38, 132, 255, 255),
        width=max(2, size // 32),
    )

    # Subtle inner tech frame
    pad2 = int(size * 0.13)
    draw.rounded_rectangle(
        [(pad2, pad2), (size - pad2, size - pad2)],
        radius=int(size * 0.15),
        fill=(18, 36, 68, 255),
        outline=(0, 212, 255, 160),
        width=max(1, size // 64),
    )

    # Top-right cyan status beacon dot
    dot_r = max(4, int(size * 0.045))
    dot_cx = int(size * 0.78)
    dot_cy = int(size * 0.24)
    draw.ellipse(
        [(dot_cx - dot_r, dot_cy - dot_r), (dot_cx + dot_r, dot_cy + dot_r)],
        fill=(0, 232, 198, 255),
    )

    # Geometric bold "D" (left) in crisp white
    stroke = max(4, int(size * 0.075))
    top_y = int(size * 0.30)
    bot_y = int(size * 0.72)
    d_left = int(size * 0.22)
    d_mid = int(size * 0.38)
    d_right = int(size * 0.50)

    # D vertical stem
    draw.rectangle([(d_left, top_y), (d_left + stroke, bot_y)], fill=(242, 248, 255, 255))
    # D top & bottom bars
    draw.rectangle([(d_left, top_y), (d_mid, top_y + stroke)], fill=(242, 248, 255, 255))
    draw.rectangle([(d_left, bot_y - stroke), (d_mid, bot_y)], fill=(242, 248, 255, 255))
    # D curved arc
    draw.arc(
        [(d_mid - (d_right - d_mid), top_y), (d_right, bot_y)],
        start=-90,
        end=90,
        fill=(242, 248, 255, 255),
        width=stroke,
    )

    # Geometric bold "P" (right) in electric cyan
    p_left = int(size * 0.55)
    p_mid = int(size * 0.70)
    p_right = int(size * 0.80)
    p_bowl_bot = int(size * 0.54)
    cyan = (56, 208, 255, 255)

    draw.rectangle([(p_left, top_y), (p_left + stroke, bot_y)], fill=cyan)
    draw.rectangle([(p_left, top_y), (p_mid, top_y + stroke)], fill=cyan)
    draw.rectangle([(p_left, p_bowl_bot - stroke), (p_mid, p_bowl_bot)], fill=cyan)
    draw.arc(
        [(p_mid - (p_right - p_mid), top_y), (p_right, p_bowl_bot)],
        start=-90,
        end=90,
        fill=cyan,
        width=stroke,
    )

    # Bottom accent bar
    bar_y = int(size * 0.80)
    draw.rounded_rectangle(
        [(int(size * 0.24), bar_y), (int(size * 0.76), bar_y + max(3, int(size * 0.032)))],
        radius=max(1, size // 64),
        fill=(38, 132, 255, 220),
    )
    return img


def ensure_app_icon(path: str | Path | None = None, *, force: bool = False) -> Path:
    """Generate `deskpilot/assets/deskpilot.ico` (16/32/48/256 px) if missing or forced."""
    target = Path(path) if path is not None else default_icon_path()
    if target.is_file() and not force:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    base = _render_dp_emblem(256)
    base.save(str(target), format="ICO", sizes=list(ICON_SIZES))
    return target


if __name__ == "__main__":
    out = ensure_app_icon(force=True)
    print(f"[OK] Generated icon: {out} ({out.stat().st_size} bytes)")
