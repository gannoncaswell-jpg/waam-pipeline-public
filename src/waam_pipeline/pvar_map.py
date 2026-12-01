from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class OldRange:
    first: int
    last: int


@dataclass(frozen=True)
class VariableRange:
    name: str
    kind: str
    first: int
    last: int
    fred_writes: bool
    old: OldRange | None = None

    @property
    def size(self) -> int:
        return self.last - self.first + 1


RANGES = (
    VariableRange("plate_corners", "P", 40, 43, False),
    VariableRange("plate_sense", "P", 44, 64, True),
    VariableRange("reindex_setup", "P", 65, 72, False, OldRange(40, 47)),
    VariableRange("reindex_reference", "P", 73, 80, True, OldRange(44, 51)),
    VariableRange("width_sense", "P", 81, 96, True),
    VariableRange("lab", "P", 100, 119, False),
    VariableRange("layer_sense", "P", 120, 199, True),
    VariableRange("platter_map", "P", 200, 219, True, OldRange(44, 63)),
    VariableRange("touch_calibration", "P", 220, 239, True, OldRange(40, 59)),
    VariableRange("touch_detect", "B", 0, 0, True),
    VariableRange("hold_release", "B", 60, 60, True),
    VariableRange("width_sense_flags", "B", 61, 76, True),
    VariableRange("hold_timeout", "B", 78, 78, True),


    VariableRange("cycle_advance", "B", 79, 79, True),
    VariableRange("layer_sense_flags", "B", 80, 159, True),
    VariableRange("weld_macros", "B", 160, 199, False),
    VariableRange("cycle_counter", "I", 50, 50, True),
    VariableRange("master_waits", "I", 51, 51, True),

    VariableRange("lab_counters", "I", 90, 99, False),
)

_BY_NAME = {item.name: item for item in RANGES}
_INSTRUCTION_TOKEN = re.compile(
    r'"[^"\r\n]*"|(?<!\S)//[^\r\n]*|(?:JOB:|\*)[A-Z0-9_-]+'
    r'|[$A-Z_][$A-Z0-9_]*(?:\[[^\]\r\n]*\])?', re.IGNORECASE)
_GLOBAL_REF = re.compile(r"(PX?|B)([0-9]+)", re.IGNORECASE)
_INDIRECT_REF = re.compile(r"(?:PX?|B)\[", re.IGNORECASE)


def get(name: str) -> VariableRange:

    try:
        return _BY_NAME[name]
    except (KeyError, TypeError):
        raise ValueError(f"unknown controller variable range {name!r}") from None


def base(name: str) -> int:
    return get(name).first


def size(name: str) -> int:
    return get(name).size


def _label(kind: str, first: int, count: int) -> str:
    last = first + count - 1
    return f"{kind}{first:03d}" if last == first else f"{kind}{first:03d}-{kind}{last:03d}"


def label(name: str, count: int | None = None, *, old: bool = False) -> str:

    item = get(name)
    span = item.old if old else item
    if span is None:
        raise ValueError(f"{name} has no old controller variable range")
    span_size = span.last - span.first + 1
    if count is None:
        count = span_size
    if type(count) is not int or not 1 <= count <= span_size:
        raise ValueError(f"count for {name} must be a whole number from 1 to {span_size}")
    return _label(item.kind, span.first, count)


def all_ranges() -> list[VariableRange]:
    return list(RANGES)


def as_json() -> dict[str, dict]:
    return {
        item.name: {
            "kind": item.kind,
            "first": item.first,
            "last": item.last,
            "size": item.size,
            "label": label(item.name),
            "old": None if item.old is None else label(item.name, old=True),
        }
        for item in RANGES
    }


def job_refs(text: str) -> tuple[set[int], set[int]]:

    if not isinstance(text, str):
        raise TypeError("job text must be a string")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    try:
        begin = next(i for i, line in enumerate(lines) if line.strip().upper() == "NOP")
        end = next(i for i in range(begin + 1, len(lines)) if lines[i].strip().upper() == "END")
    except StopIteration:
        raise ValueError("job text must contain a NOP..END instruction block") from None
    pvars: set[int] = set()
    bvars: set[int] = set()
    for line in lines[begin + 1:end]:
        if line.lstrip().startswith("'") or line.upper().split(None, 1)[:1] == ["COMM"]:
            continue
        for token in _INSTRUCTION_TOKEN.findall(line):
            if _INDIRECT_REF.match(token):
                raise ValueError("indirect P/B references cannot prove job range ownership")
            match = _GLOBAL_REF.fullmatch(token)
            if match is not None:
                target = bvars if match[1].upper() == "B" else pvars
                target.add(int(match[2]))
    return pvars, bvars


def check_job(text: str, purpose: str, *, flags: str | None = None, hold: bool = False) -> None:

    owned = get(purpose)
    if owned.kind != "P" or not owned.fred_writes or owned.name == "lab":
        raise ValueError(f"{purpose!r} is not a P-variable range Fred jobs may write")
    allowed_b = {base("touch_detect")}
    if type(hold) is not bool or (hold and (purpose != "layer_sense" or flags != "layer_sense_flags")):
        raise ValueError("only a layer_sense cycle with flags may use the hold variables")
    if hold:
        allowed_b.update((base("hold_release"), base("hold_timeout")))
    flag_range = None
    if flags is not None:
        if (purpose, flags) not in (("layer_sense", "layer_sense_flags"),
                                    ("width_sense", "width_sense_flags")):
            raise ValueError("only layer_sense and width_sense jobs may use their matching sense flags")
        flag_range = get(flags)
        if flag_range.kind != "B" or not flag_range.fred_writes or flag_range.name == "weld_macros":
            raise ValueError(f"{flags!r} is not a B-variable range Fred jobs may write")
        allowed_b.update(range(flag_range.first, flag_range.last + 1))
    pvars, bvars = job_refs(text)
    lab = get("lab")
    weld = get("weld_macros")
    for number in sorted(pvars):
        if lab.first <= number <= lab.last:
            raise ValueError(f"P{number:03d} is reserved for the lab's own jobs")
        if not owned.first <= number <= owned.last:
            raise ValueError(f"P{number:03d} is outside {purpose} ({label(purpose)})")
    for number in sorted(bvars):
        if weld.first <= number <= weld.last:
            raise ValueError(f"B{number:03d} is reserved for the weld macros")
        if number not in allowed_b:
            expected = label("touch_detect")
            if flag_range is not None:
                expected += f" or {label(flag_range.name)}"
            raise ValueError(f"B{number:03d} is outside {expected}")


def _validate() -> None:
    if len(_BY_NAME) != len(RANGES):
        raise RuntimeError("duplicate controller variable range name")
    for item in RANGES:
        if item.kind not in ("P", "B", "I") or not 0 <= item.first <= item.last <= 249:
            raise RuntimeError(f"invalid controller variable range {item.name}")
        if item.old is not None and not 0 <= item.old.first <= item.old.last <= 249:
            raise RuntimeError(f"invalid old controller variable range {item.name}")
    for kind in ("P", "B", "I"):
        ordered = sorted((item for item in RANGES if item.kind == kind), key=lambda item: item.first)
        for left, right in zip(ordered, ordered[1:]):
            if left.last >= right.first:
                raise RuntimeError(f"controller variable ranges {left.name} and {right.name} overlap")
    for reserved_name in ("lab", "weld_macros", "lab_counters"):
        reserved = get(reserved_name)
        for item in RANGES:
            if (item.fred_writes and item.kind == reserved.kind
                    and item.first <= reserved.last and reserved.first <= item.last):
                raise RuntimeError(f"Fred range {item.name} overlaps reserved {reserved.name}")


_validate()
