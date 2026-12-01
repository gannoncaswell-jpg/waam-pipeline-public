from functools import lru_cache
from pathlib import Path


_HERE = Path(__file__).resolve().parent


def _script_safe(source: str) -> str:

    return source.replace("</script", "<\\/script")


@lru_cache(maxsize=1)
def three_source() -> str:

    three = (_HERE / "_vendor" / "three-r180.cjs").read_text(encoding="utf-8")
    return _script_safe(
        "window.WaamThree = (function () {\n  const exports = {};\n"
        + three
        + "\n  return exports;\n})();\n"
    )


@lru_cache(maxsize=1)
def studio_renderer_source() -> str:

    return _script_safe((_HERE / "studio-renderer.js").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def renderer_source() -> str:

    return three_source() + studio_renderer_source()
