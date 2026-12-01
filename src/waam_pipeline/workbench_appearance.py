from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def palette_styles() -> str:
    return Path(__file__).with_name("studio_palette.css").read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def record_styles() -> str:
    screen = Path(__file__).with_name("run_log_appearance.css").read_text(encoding="utf-8")
    return "@media screen {\n" + palette_styles() + "\n" + screen + "\n}"


@lru_cache(maxsize=1)
def record_script() -> str:
    return Path(__file__).with_name("run_log_appearance.js").read_text(encoding="utf-8")
