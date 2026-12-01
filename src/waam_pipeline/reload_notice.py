import re
from pathlib import Path


def active_notice(saves: Path) -> dict:
    root = saves / ".reload-notices"
    try:
        attempts = list(root.iterdir())
    except OSError:
        return {}
    for attempt in attempts:
        if not re.fullmatch(r"[A-Za-z0-9]{12}", attempt.name):
            continue
        try:
            owner = attempt / "owner"
            pid = int(owner.read_text(encoding="ascii"))
            if pid <= 1 or not owner.samefile(Path("/proc") / str(pid) / "fd/8"):
                continue
            done, total = 0, 0
            groups = attempt / "groups"
            if groups.exists():
                done, total = map(int, groups.read_text(encoding="ascii").split())
            if 0 <= done <= total:
                return {"id": attempt.name, "phase": "ready" if (attempt / "ready").exists() else "checking",
                        "done": done, "total": total}
        except (OSError, ValueError, OverflowError):
            continue
    return {}
