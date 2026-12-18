"""Home card icons: Tabler SVGs drawn as teal tiles, and nothing breaks without them."""
import tkinter as tk

import pytest

from rig_control.ui.common import icons
from rig_control.ui.common.theme_v2 import ACCENT, ACCENT_SOFT
from rig_control.ui.home.window_v2 import _TILES

ICON_NAMES = [tile[-1] for tile in _TILES]


@pytest.fixture
def root():
    try:
        root = tk.Tk()
    except tk.TclError as error:
        pytest.skip(f"no display: {error}")
    root.withdraw()
    yield root
    root.destroy()


def hex_colour(rgb):
    return "#%02x%02x%02x" % tuple(rgb)


def test_each_card_icon_ships_with_the_licence():
    for name in ICON_NAMES:
        assert (icons.ICON_DIR / f"{name}.svg").is_file()
    assert (icons.ICON_DIR / "TABLER_LICENSE.txt").is_file()


def test_the_tile_recolours_the_icon_to_the_accent():
    svg = icons.tile_svg((icons.ICON_DIR / "chart-line.svg").read_text(encoding="utf-8"))
    assert "currentColor" not in svg
    assert f'stroke="{ACCENT}"' in svg and f'fill="{ACCENT_SOFT}"' in svg


@pytest.mark.parametrize("scale", [1, 2])
def test_tiles_render_at_the_display_scale(root, scale):
    for name in ICON_NAMES:
        image = icons.icon_tile(root, name, scale=scale)
        assert image is not None
        assert (image.width(), image.height()) == (icons.TILE_SIZE * scale, icons.TILE_SIZE * scale)
        assert hex_colour(image.get(icons.TILE_SIZE // 2 * scale, 2 * scale)) == ACCENT_SOFT  # tile background
        assert image.transparency_get(0, 0)  # rounded corner


def test_a_missing_or_broken_icon_gives_none(root, tmp_path, monkeypatch):
    assert icons.icon_tile(root, "no-such-icon") is None
    (tmp_path / "broken.svg").write_text("not svg", encoding="utf-8")
    monkeypatch.setattr(icons, "ICON_DIR", tmp_path)
    assert icons.icon_tile(root, "broken") is None
