"""Small icon tiles for the v2 look, drawn from Tabler outline SVGs.

The icons live in ``rig_control/assets/icons`` (Tabler Icons, MIT; see
``TABLER_LICENSE.txt`` there).  Tk 9 renders SVG itself, so each icon is
wrapped in a rounded ``ACCENT_SOFT`` tile, its ``currentColor`` stroke set
to ``ACCENT``, and rendered at the display's scale so it stays sharp.

An icon is decoration: if it cannot be read or rendered, ``icon_tile``
returns ``None`` and the caller carries on without it.  The caller must
keep the returned image referenced, or Tk drops it.
"""

import logging
import re
import tkinter as tk
from pathlib import Path

from rig_control.ui.common.theme_v2 import ACCENT, ACCENT_SOFT

ICON_DIR = Path(__file__).resolve().parent.parent.parent / "assets" / "icons"

TILE_SIZE = 48
TILE_RADIUS = 10
ICON_SIZE = 28

# Root attributes that paint the strokes; carried onto the group that holds the paths.
_PAINT_ATTRIBUTES = ("fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin")

_logger = logging.getLogger(__name__)


def display_scale(widget: tk.Misc) -> float:
    """The display's scale relative to 96 dpi, never below 1."""
    try:
        return max(1.0, float(widget.winfo_fpixels("1i")) / 96.0)
    except (tk.TclError, ValueError):
        return 1.0


def tile_svg(icon_svg: str, colour: str = ACCENT, background: str = ACCENT_SOFT) -> str:
    """The tile SVG: a rounded background with the icon centred in it at ICON_SIZE."""
    match = re.search(r"<svg\b([^>]*)>(.*)</svg>", icon_svg, re.DOTALL)
    if match is None:
        raise ValueError("not an SVG document")
    attributes = dict(re.findall(r'([\w:-]+)="([^"]*)"', match.group(1)))
    view_box = attributes.get("viewBox", "0 0 24 24").split()
    source_size = float(view_box[2]) if len(view_box) == 4 else 24.0
    paint = " ".join(f'{name}="{attributes[name]}"' for name in _PAINT_ATTRIBUTES if name in attributes)
    body = match.group(2)
    offset = (TILE_SIZE - ICON_SIZE) / 2
    scale = ICON_SIZE / source_size
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{TILE_SIZE}" height="{TILE_SIZE}" '
        f'viewBox="0 0 {TILE_SIZE} {TILE_SIZE}">'
        f'<rect width="{TILE_SIZE}" height="{TILE_SIZE}" rx="{TILE_RADIUS}" ry="{TILE_RADIUS}" '
        f'fill="{background}"/>'
        f'<g transform="translate({offset:g} {offset:g}) scale({scale:.6f})" {paint}>{body}</g>'
        "</svg>"
    )
    return svg.replace("currentColor", colour)


def icon_tile(widget: tk.Misc, name: str, scale: float | None = None) -> tk.PhotoImage | None:
    """The named icon as a tile image, or None if it cannot be loaded."""
    try:
        text = (ICON_DIR / f"{name}.svg").read_text(encoding="utf-8")
        factor = display_scale(widget) if scale is None else scale
        return tk.PhotoImage(master=widget, data=tile_svg(text), format=f"svg -scale {factor:g}")
    except Exception:  # decoration only: never stop a window opening
        _logger.warning("Could not load icon %r", name, exc_info=True)
        return None
