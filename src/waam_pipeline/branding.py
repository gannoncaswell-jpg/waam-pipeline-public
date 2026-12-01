import base64
from functools import lru_cache
from pathlib import Path
import struct


NAME = "Fred"
LOGO_DARK = "fred-logo-dark.png"
LOGO_PRINT = "fred-logo-print.png"
ICON_32 = "fred-icon-32.png"
ICON_128 = "fred-icon-128.png"

DIMENSIONS = {
    LOGO_DARK: (320, 120),
    LOGO_PRINT: (640, 240),
    ICON_32: (32, 32),
    ICON_128: (128, 128),
}


def path(name: str) -> Path:
    if name not in DIMENSIONS:
        raise ValueError(f"unknown Fred brand asset: {name}")
    return Path(__file__).with_name("brand") / name


@lru_cache(maxsize=None)
def png(name: str) -> bytes:
    return path(name).read_bytes()


@lru_cache(maxsize=None)
def data_uri(name: str) -> str:
    encoded = base64.b64encode(png(name)).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def logo_img(variant: str, *, height: int, extra_class: str = "") -> str:
    if variant == "dark":
        name = LOGO_DARK
    elif variant == "print":
        name = LOGO_PRINT
    else:
        raise ValueError(f"unknown Fred logo variant: {variant}")

    source_width, source_height = DIMENSIONS[name]
    width = round(height * source_width / source_height)
    classes = f"brand-logo brand-logo-{variant}"
    if extra_class:
        classes += f" {extra_class}"
    return (
        f'<img class="{classes}" src="{data_uri(name)}" alt="" '
        f'width="{width}" height="{height}">'
    )


@lru_cache(maxsize=1)
def typography_style() -> str:

    font = Path(__file__).with_name("brand") / "ibm-plex-sans-latin.woff2"
    encoded = base64.b64encode(font.read_bytes()).decode("ascii")
    css = Path(__file__).with_name("workbench_type.css").read_text(encoding="utf-8")
    return '<style id="fred-typography">' + css.replace("__FONT_DATA__", encoded) + '</style>'


def favicon_link() -> str:
    return (
        '<link rel="icon" type="image/png" sizes="32x32" '
        f'href="{data_uri(ICON_32)}">'
    )


@lru_cache(maxsize=None)
def favicon_ico() -> bytes:
    icon_32 = png(ICON_32)
    icon_128 = png(ICON_128)
    image_offset = 6 + 2 * 16
    header = struct.pack("<HHH", 0, 1, 2)
    entries = b"".join((
        struct.pack("<BBBBHHII", 32, 32, 0, 0, 1, 32,
                    len(icon_32), image_offset),
        struct.pack("<BBBBHHII", 128, 128, 0, 0, 1, 32,
                    len(icon_128), image_offset + len(icon_32)),
    ))
    return header + entries + icon_32 + icon_128
