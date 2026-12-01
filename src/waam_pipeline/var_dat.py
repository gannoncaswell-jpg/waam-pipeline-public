from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re

from . import pvar_map

_TYPED = re.compile(r'^"(?P<type>[^"]*)"(?P<rest>.*)$')
_PULSE_FIELDS = 14
_AXES = slice(6, 12)

SENSE_BASE = pvar_map.base("layer_sense")
FLAG_BASE = pvar_map.base("layer_sense_flags")
MAX_POINTS = pvar_map.size("layer_sense")
_INT32_MIN = -(2 ** 31)
_INT32_MAX = 2 ** 31 - 1
_HSES_KEYS = {"source", "elapsed_ms", "p", "b"}
_HSES_P_KEYS = {
    "index", "data_type", "figure", "tool", "user_frame", "ext_figure", "axes",
}
_HSES_B_KEYS = {"index", "value"}


@dataclass(frozen=True, slots=True)
class HsesPosition:
    index: int
    data_type: int
    figure: int
    tool: int
    user_frame: int
    ext_figure: int
    axes: tuple[int, int, int, int, int, int, int, int]

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "data_type": self.data_type,
            "figure": self.figure,
            "tool": self.tool,
            "user_frame": self.user_frame,
            "ext_figure": self.ext_figure,
            "axes": list(self.axes),
        }


@dataclass(frozen=True, slots=True)
class HsesByte:
    index: int
    value: int

    def as_dict(self) -> dict:
        return {"index": self.index, "value": self.value}


@dataclass(frozen=True, slots=True)
class HsesVariables:
    source: str
    elapsed_ms: int | float
    p: tuple[HsesPosition, ...]
    b: tuple[HsesByte, ...]

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "elapsed_ms": self.elapsed_ms,
            "p": [record.as_dict() for record in self.p],
            "b": [record.as_dict() for record in self.b],
        }


def _int32(value, label: str) -> int:
    if type(value) is not int or not _INT32_MIN <= value <= _INT32_MAX:
        raise ValueError(f"{label} must be a signed 32-bit whole number")
    return value


def from_hses(obj) -> HsesVariables:

    if not isinstance(obj, dict) or set(obj) != _HSES_KEYS:
        raise ValueError("HSES variables must be an object with exactly source, elapsed_ms, p and b")
    if obj["source"] != "hses":
        raise ValueError("HSES variable source must be hses")
    elapsed_ms = obj["elapsed_ms"]
    if (type(elapsed_ms) not in (int, float)
            or (type(elapsed_ms) is float and not math.isfinite(elapsed_ms))
            or not 0 <= elapsed_ms <= 60000):
        raise ValueError("HSES elapsed_ms must be a finite number from 0 to 60000")

    raw_positions = obj["p"]
    if type(raw_positions) is not list or len(raw_positions) > 250:
        raise ValueError("HSES p must be a list of at most 250 position records")
    positions = []
    previous = -1
    for offset, raw in enumerate(raw_positions):
        if not isinstance(raw, dict) or set(raw) != _HSES_P_KEYS:
            raise ValueError(f"HSES p record {offset} must have exactly the required fields")
        index = _int32(raw["index"], f"HSES p record {offset} index")
        if not 0 <= index <= 249:
            raise ValueError("HSES P index must be from 0 to 249")
        if index <= previous:
            raise ValueError("HSES P indexes must be strictly increasing")
        previous = index
        axes = raw["axes"]
        if type(axes) is not list or len(axes) != 8:
            raise ValueError(f"HSES P{index:03d} axes must contain exactly 8 integers")
        frozen_axes = tuple(_int32(value, f"HSES P{index:03d} axis") for value in axes)
        positions.append(HsesPosition(
            index=index,
            data_type=_int32(raw["data_type"], f"HSES P{index:03d} data_type"),
            figure=_int32(raw["figure"], f"HSES P{index:03d} figure"),
            tool=_int32(raw["tool"], f"HSES P{index:03d} tool"),
            user_frame=_int32(raw["user_frame"], f"HSES P{index:03d} user_frame"),
            ext_figure=_int32(raw["ext_figure"], f"HSES P{index:03d} ext_figure"),
            axes=frozen_axes,
        ))

    raw_bytes = obj["b"]
    if type(raw_bytes) is not list or len(raw_bytes) > 256:
        raise ValueError("HSES b must be a list of at most 256 byte records")
    byte_records = []
    previous = -1
    for offset, raw in enumerate(raw_bytes):
        if not isinstance(raw, dict) or set(raw) != _HSES_B_KEYS:
            raise ValueError(f"HSES b record {offset} must have exactly index and value")
        index = _int32(raw["index"], f"HSES b record {offset} index")
        value = _int32(raw["value"], f"HSES B{index:03d} value")
        if not 0 <= index <= 255:
            raise ValueError("HSES B index must be from 0 to 255")
        if index <= previous:
            raise ValueError("HSES B indexes must be strictly increasing")
        if not 0 <= value <= 255:
            raise ValueError(f"HSES B{index:03d} value must be from 0 to 255")
        previous = index
        byte_records.append(HsesByte(index=index, value=value))

    return HsesVariables(
        source="hses", elapsed_ms=elapsed_ms, p=tuple(positions), b=tuple(byte_records),
    )


def _read_text(source) -> str:

    if isinstance(source, Path):
        return source.read_text(encoding="latin-1")
    if isinstance(source, str) and "\n" not in source and "\r" not in source:
        p = Path(source)
        if p.exists():
            return p.read_text(encoding="latin-1")
    if not isinstance(source, str):
        raise TypeError("var_dat source must be a path or the file text")
    return source


def _position_lines(text: str) -> list[str]:

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start = None
    for i, ln in enumerate(lines):
        if ln.strip() == "///P":
            start = i + 1
            break
    if start is None:
        raise ValueError("VAR.DAT: no ///P position-variable section found")
    out: list[str] = []
    for ln in lines[start:]:
        if ln.startswith("///"):
            break
        out.append(ln)
    return out


def position_lines(text: str) -> list[str]:

    if not isinstance(text, str):
        raise TypeError("VAR.DAT text must be a string")
    return _position_lines(text)


def parse_position_pulses(source) -> dict[int, list[int]]:


    if isinstance(source, HsesVariables):
        return {
            record.index: list(record.axes[:6])
            for record in source.p
            if record.data_type == 0
        }

    pulses: dict[int, list[int]] = {}
    for idx, raw in enumerate(_position_lines(_read_text(source))):
        ln = raw.strip()
        if not ln:
            continue
        m = _TYPED.match(ln)
        if not m:
            raise ValueError(f"VAR.DAT: P{idx:03d}: unrecognised record {raw!r}")
        kind = m.group("type")
        if kind == "UNUSED":
            continue
        if kind != "PULSE":
            continue
        fields = m.group("rest").split(",")
        if len(fields) != _PULSE_FIELDS:
            raise ValueError(
                f"VAR.DAT: P{idx:03d}: expected {_PULSE_FIELDS} PULSE fields, got "
                f"{len(fields)} -- the parser is pinned to the AR1440 R1 export "
                "(see docs/cell-data/var-exports); re-verify before trusting it")
        try:
            pulses[idx] = [int(v) for v in fields[_AXES]]
        except ValueError:
            raise ValueError(f"VAR.DAT: P{idx:03d}: non-integer PULSE axis in {raw!r}") from None
    return pulses


def _non_pulse(index: int, data_type: int) -> ValueError:
    frames = {16: "base frame", 17: "robot frame", 18: "user frame", 19: "tool frame"}
    if data_type in frames:
        return ValueError(
            f"P{index:03d} holds a Cartesian position ({frames[data_type]}); record it in pulses."
        )
    return ValueError(
        f"P{index:03d} holds a non-pulse position (data type {data_type}); record it in pulses."
    )


def _hses_positions(source: HsesVariables) -> dict[int, HsesPosition]:
    return {record.index: record for record in source.p}


def _refuse_text_cartesian(lines: list[str], index: int) -> None:
    if index >= len(lines):
        return
    match = _TYPED.match(lines[index].strip())
    if match is None:
        return
    kind = match["type"]
    data_type = {"BASE": 16, "ROBOT": 17, "TOOL": 19}.get(kind)
    if re.fullmatch(r"USER#\([0-9]+\)", kind):
        data_type = 18
    if data_type is not None:
        raise _non_pulse(index, data_type)


def probe_records(source, base: int, count: int) -> list[list[int]]:


    if not isinstance(base, int) or isinstance(base, bool) or base < 0:
        raise ValueError("base must be a non-negative P-variable index")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ValueError("count must be a positive number of probes")
    if isinstance(source, HsesVariables):
        positions = _hses_positions(source)
        out = []
        for i in range(base, base + count):
            record = positions.get(i)
            if record is None:
                raise ValueError(
                    f"VAR.DAT: P{i:03d} is not a usable PULSE position variable "
                    "(unused, a Cartesian frame, or beyond the exported range)"
                )
            if record.data_type != 0:
                raise _non_pulse(i, record.data_type)
            out.append(list(record.axes[:6]))
        return out

    text = _read_text(source)
    pulses = parse_position_pulses(text)
    lines = _position_lines(text)
    out: list[list[int]] = []
    for i in range(base, base + count):
        if i not in pulses:
            _refuse_text_cartesian(lines, i)
            raise ValueError(
                f"VAR.DAT: P{i:03d} is not a usable PULSE position variable "
                "(unused, a Cartesian frame, or beyond the exported range)")
        out.append(pulses[i])
    return out


def slot_empty(source, index: int) -> bool:

    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise ValueError("index must be a non-negative P-variable index")
    if isinstance(source, HsesVariables):
        record = _hses_positions(source).get(index)
        return record is not None and record.data_type == 0 and not any(record.axes[:6])

    lines = _position_lines(_read_text(source))
    if index >= len(lines):
        return False
    raw = lines[index]
    match = _TYPED.match(raw.strip())
    if not match:
        raise ValueError(f"VAR.DAT: P{index:03d}: unrecognised record {raw!r}")
    kind = match.group("type")
    if kind == "UNUSED":
        return True
    if kind != "PULSE":
        return False
    fields = match.group("rest").split(",")
    if len(fields) != _PULSE_FIELDS:
        raise ValueError(f"VAR.DAT: P{index:03d}: expected {_PULSE_FIELDS} PULSE fields, "
                         f"got {len(fields)}")
    try:
        return all(int(value) == 0 for value in fields[_AXES])
    except ValueError:
        raise ValueError(f"VAR.DAT: P{index:03d}: non-integer PULSE axis in {raw!r}") from None


def read_range(source, name: str, count: int) -> tuple[list[list[int]], str | None]:

    item = pvar_map.get(name)
    if item.kind != "P":
        raise ValueError(f"{name} is not a P-variable range")
    if type(count) is not int or not 1 <= count <= item.size:
        raise ValueError(f"count for {name} must be a whole number from 1 to {item.size}")
    data = source if isinstance(source, HsesVariables) else _read_text(source)
    if item.old is not None and all(slot_empty(data, item.first + i) for i in range(item.size)):
        try:
            old_records = probe_records(data, item.old.first, count)
        except ValueError:
            old_records = []
        if old_records and all(any(axis != 0 for axis in record) for record in old_records):
            old_label = pvar_map.label(name, count, old=True)
            new_label = pvar_map.label(name, count)
            note = (f"These touches are in the old layout ({old_label}). Imported anyway; "
                    f"new jobs use {new_label}.")
            return old_records, note
    records = probe_records(data, item.first, count)
    for i in range(count):
        if slot_empty(data, item.first + i):
            raise ValueError(f"VAR.DAT: P{item.first + i:03d} is empty")
    return records, None


def _byte_values(text: str) -> list[int]:

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == "///B") + 1
    except StopIteration:
        raise ValueError("VAR.DAT: no ///B byte-variable section found") from None
    values: list[int] = []
    for ln in lines[start:]:
        if ln.startswith("///"):
            break
        if not ln.strip():
            continue
        try:
            values += [int(v) for v in ln.split(",")]
        except ValueError:
            raise ValueError(f"VAR.DAT: B{len(values):03d}: non-integer byte value in {ln!r}") from None
    return values


def byte_values(text) -> list[int]:

    if isinstance(text, HsesVariables):


        values = []
        for record in text.b:
            if record.index != len(values):
                break
            values.append(record.value)
        return values
    if not isinstance(text, str):
        raise TypeError("VAR.DAT text must be a string")
    return _byte_values(text)


def probe_hits(source, base: int, count: int, *, flag_base: int) -> tuple[list[list[int] | None], list[int]]:


    if not isinstance(base, int) or isinstance(base, bool) or base < 0:
        raise ValueError("base must be a non-negative variable index")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ValueError("count must be a positive number of probes")
    if not isinstance(flag_base, int) or isinstance(flag_base, bool) or flag_base < 0:
        raise ValueError("flag_base must be a non-negative B-variable index")
    if isinstance(source, HsesVariables):
        byte_records = {record.index: record.value for record in source.b}
        flags = []
        for index in range(flag_base, flag_base + count):
            if index not in byte_records:
                raise ValueError(f"VAR.DAT: B{flag_base + count - 1:03d} is beyond the exported ///B section")
            flags.append(byte_records[index])
        positions = _hses_positions(source)
    else:
        text = _read_text(source)
        values = byte_values(text)
        if flag_base + count > len(values):
            raise ValueError(f"VAR.DAT: B{flag_base + count - 1:03d} is beyond the exported ///B section")
        flags = values[flag_base:flag_base + count]
        positions = None
    for i, flag in enumerate(flags):
        if flag not in (0, 1):
            raise ValueError(f"VAR.DAT: B{flag_base + i:03d} = {flag} is not a touch flag (0 or 1)")
    pulses = parse_position_pulses(source if isinstance(source, HsesVariables) else text)
    records: list[list[int] | None] = []
    for i, flag in enumerate(flags):
        if not flag:
            records.append(None)
        elif positions is not None and base + i in positions and positions[base + i].data_type != 0:
            raise _non_pulse(base + i, positions[base + i].data_type)
        elif base + i not in pulses:
            if positions is None:
                _refuse_text_cartesian(_position_lines(text), base + i)
            raise ValueError(f"VAR.DAT: P{base + i:03d} is flagged touched but is not a usable PULSE position variable")
        else:
            records.append(pulses[base + i])
    return records, flags
