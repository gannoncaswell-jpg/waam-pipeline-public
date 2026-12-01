from __future__ import annotations

from dataclasses import dataclass, field
import re

MAX_BYTES = 2 * 1024 * 1024
TEAM_SLOTS = frozenset(range(81, 101))

PROTECTED = {"asf": frozenset({12}), "aef": frozenset({12}), "wev": frozenset()}
PENDING = "pending pendant verification"


class ConditionFileError(ValueError):
    pass


class EditRefused(ValueError):
    pass


_ASF_SHAPE = (1, 1, "C", 2, 2, 4, 4, 4, 4, 5, 2, 2, 3, 3, 3, 3, 3, 3, 3, 2, "X", 4, 4, 4, 4, 4, 4, 6)
_AEF_SHAPE = (1, 1, "C", 2, 1, 4, 4, 4, 4, 4, 1, 2, 3, 3, 3, 3, 3, 3, 2, "X", 4, 4, 4, 4, 4, 4, 6)
_WEV_SHAPE = (3, "B", 6, 8, 6)


def _blocks(shape: tuple) -> tuple[tuple[str, int], ...]:

    out, block, row = [], "head" if "C" in shape else "body", 0
    for item in shape:
        if item == "C":
            out.append(("comment", 1))
            block, row = "body", 0
        elif item == "X":
            out.append(("marker", 1))
            block, row = "extdata", 0
        else:
            row += 1
            out.append((block, row))
    return tuple(out)


@dataclass(frozen=True)
class Kind:
    key: str
    file: str
    tag: str
    count: int
    shape: tuple
    blocks: tuple = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "blocks", _blocks(self.shape))

    def header(self, number: int) -> str:
        return f"//{self.tag} {number}"

    @property
    def size(self) -> int:
        return 1 + len(self.shape)


KINDS = {
    "asf": Kind("asf", "ARCSRT.CND", "ARCSRT EN", 1000, _ASF_SHAPE),
    "aef": Kind("aef", "ARCEND.CND", "ARCEND EN", 1000, _AEF_SHAPE),
    "wev": Kind("wev", "WEAV.CND", "WEAV", 255, _WEV_SHAPE),
}
_HEADER = re.compile(r"//(ARCSRT EN|ARCEND EN|WEAV) ([1-9][0-9]{0,3})")
_NUMBER = r"-?[0-9]+(?:\.[0-9]+)?"
_ROWS = {n: re.compile(_NUMBER + ("," + _NUMBER) * (n - 1)) for n in range(1, 9)}
_COMMENT = re.compile(r"///COMMENT(?: [\x20-\x7e]*)?")
_BITS = re.compile(r"[01]{8}")
_UNSIGNED = re.compile(r"0|[1-9][0-9]{0,5}")
_INTEGER = re.compile(r"-?[0-9]{1,6}")
_BAD_TEXT = re.compile(r"[^\x20-\x7e\r\n]|\r(?!\n)|(?<!\r)\n")


@dataclass(frozen=True)
class Entry:
    number: int
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Table:
    kind: str
    entries: tuple[Entry, ...]

    @property
    def spec(self) -> Kind:
        return KINDS[self.kind]

    def entry(self, number: int) -> Entry:
        if type(number) is not int or not 1 <= number <= len(self.entries):
            raise ValueError(f"{self.kind.upper()}# must be a whole number from 1 to {len(self.entries)}")
        return self.entries[number - 1]


@dataclass(frozen=True)
class Field:
    kind: str
    block: str
    row: int
    col: int
    label: str
    unit: str
    evidence: str
    verified: bool
    processes: frozenset | None = None
    editable: bool = False
    limits: dict | None = None


_PINS = ("EXTDATA row 4 cols 1/3 correspond to MAIN WFS (in/min) and trim on processes 1 and 2 "
         "in reference condition saves, but are not independently verified; " + PENDING)
_SLOT = ("col 6 matches WELDPROC.DAT PROCINFO line 2 col 3 for slot p (signed 16-bit) "
         "against the pendant PROCESS SELECTION table; -1 = cleared, 0 = never configured")


_WFS_LIMITS = {1: (75, 800), 2: (50, 800)}
_TRIM_LIMITS = {1: (50, 150), 2: (50, 150)}

FIELDS = (
    Field("asf", "extdata", 4, 1, "MAIN WFS", "in/min", _PINS, False, frozenset({1, 2}), False, _WFS_LIMITS),
    Field("asf", "extdata", 4, 3, "MAIN trim", "raw; WELDPROC gives 2 decimals (90 = 0.90)", _PINS, False,
          frozenset({1, 2}), False, _TRIM_LIMITS),
    Field("asf", "extdata", 4, 1, "MAIN WFS", "in/min",
          "WELDPROC names control 1 WFS on every configured process, but no pendant value pins this "
          "column outside processes 1 and 2; " + PENDING, False),
    Field("asf", "extdata", 4, 3, "MAIN control 2", "process-dependent",
          "WELDPROC's control 2 is Trim on processes 1-2, Peak (A) on STT and Volts on CV; no pendant "
          "value pins it here; " + PENDING, False),
    Field("asf", "extdata", 7, 1, "process slot", "WELDPROC #", _SLOT, True),
    Field("asf", "extdata", 7, 6, "process code", "WELDPROC checksum", _SLOT, True),
    Field("aef", "extdata", 7, 1, "process slot", "WELDPROC #", _SLOT, True),
    Field("aef", "extdata", 7, 6, "process code", "WELDPROC checksum", _SLOT, True),
)


def _fail(kind: Kind | None, line: int, what: str) -> ConditionFileError:
    name = kind.file if kind else "condition file"
    return ConditionFileError(f"{name} line {line}: {what}. Only the layout of the LC controller's own "
                              "saves is accepted; nothing was stored.")


def _check_row(kind: Kind, item, text: str, line: int) -> None:
    if item == "C":
        ok = _COMMENT.fullmatch(text)
    elif item == "X":
        ok = text == "///EXTDATA"
    elif item == "B":
        ok = _BITS.fullmatch(text)
    else:
        ok = _ROWS[item].fullmatch(text)
    if not ok:
        want = {"C": "///COMMENT", "X": "///EXTDATA", "B": "8 bit flags"}.get(item, f"{item} numbers")
        raise _fail(kind, line, f"expected {want}, found {text[:60]!r}")


def _check_entry(kind: Kind, number: int, lines, first_line: int) -> Entry:
    if lines[0] != kind.header(number):
        raise _fail(kind, first_line, f"expected {kind.header(number)!r}, found {lines[0][:60]!r}")
    for offset, (item, text) in enumerate(zip(kind.shape, lines[1:]), 1):
        _check_row(kind, item, text, first_line + offset)
    return Entry(number, tuple(lines))


def parse(data, kind: str | None = None) -> Table:

    if isinstance(data, str):
        try:
            data = data.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ConditionFileError(f"condition files are ASCII; found a non-ASCII character at {exc.start}") from None
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("parse() takes the file's bytes")
    if len(data) > MAX_BYTES:
        raise ConditionFileError(f"condition file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    if not data:
        raise ConditionFileError("condition file is empty")
    try:
        text = bytes(data).decode("ascii")
    except UnicodeDecodeError as exc:
        raise ConditionFileError(f"condition files are ASCII; found byte 0x{data[exc.start]:02x} at {exc.start}") from None
    bad = _BAD_TEXT.search(text)
    if bad is not None:
        raise _fail(None, text.count("\r\n", 0, bad.start()) + 1,
                    "every line must end with CRLF and hold printable ASCII only")
    if not text.endswith("\r\n"):
        raise ConditionFileError("condition file does not end with CRLF (truncated or re-saved by an editor?)")
    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    lines = text[:-2].split("\r\n")
    match = _HEADER.fullmatch(lines[0])
    if match is None:
        raise _fail(None, 1, f"expected //ARCSRT EN 1, //ARCEND EN 1 or //WEAV 1, found {lines[0][:60]!r}")
    spec = next(k for k in KINDS.values() if k.tag == match.group(1))
    if kind is not None and kind != spec.key:
        raise ConditionFileError(f"expected {KINDS[kind].file}, but this is {spec.file}")
    entries = []
    for index in range(spec.count):
        start = index * spec.size
        block = lines[start:start + spec.size]
        if len(block) < spec.size:
            raise _fail(spec, len(lines), f"file ends inside entry {index + 1} of {spec.count} (truncated)")
        entries.append(_check_entry(spec, index + 1, block, start + 1))
    if len(lines) != spec.count * spec.size:
        raise _fail(spec, spec.count * spec.size + 1, f"unexpected content after entry {spec.count}")
    return Table(spec.key, tuple(entries))


def serialize(table: Table) -> bytes:
    return "".join(line + "\r\n" for entry in table.entries for line in entry.lines).encode("ascii")


def process_slot(table: Table, entry: Entry) -> int | None:

    slot = entry.lines[-1].split(",")[0]
    return int(slot) if table.kind != "wev" and _INTEGER.fullmatch(slot) else None


def fields_for(kind: str, process: int | None) -> list[Field]:

    taken, out = set(), []
    for f in FIELDS:
        address = (f.block, f.row, f.col)
        if f.kind != kind or address in taken:
            continue
        if f.processes is None or process in f.processes:
            taken.add(address)
            out.append(f)
    return out


def _line_index(spec: Kind, block: str, row: int) -> int:
    return 1 + spec.blocks.index((block, row))


def describe(table: Table, number: int) -> dict:

    spec, entry = table.spec, table.entry(number)
    process = process_slot(table, entry)
    verified, unverified = [], []
    for f in fields_for(table.kind, process):
        value = entry.lines[_line_index(spec, f.block, f.row)].split(",")[f.col - 1]
        item = {"label": f.label, "value": value, "unit": f.unit, "evidence": f.evidence,
                "block": f.block, "row": f.row, "col": f.col}
        (verified if f.verified else unverified).append(item)
    rows = [{"block": "header", "row": 0, "text": entry.lines[0]}]
    rows += [{"block": block, "row": row, "text": text}
             for (block, row), text in zip(spec.blocks, entry.lines[1:])]
    return {"kind": table.kind, "file": spec.file, "number": number, "process": process,
            "verified": verified, "unverified": unverified, "rows": rows}


@dataclass(frozen=True)
class Policy:

    asf: frozenset = TEAM_SLOTS
    aef: frozenset = TEAM_SLOTS
    wev: frozenset = frozenset()


DEFAULT_POLICY = Policy()


def _field_at(kind: str, process, block: str, row: int, col: int) -> Field | None:
    for f in fields_for(kind, process):
        if (f.block, f.row, f.col) == (block, row, col):
            return f
    return None


def check_edit(table: Table, number: int, new_rows, policy: Policy = DEFAULT_POLICY) -> Entry:

    spec = table.spec
    if type(number) is not int:
        raise EditRefused("The entry number must be a whole number.")
    if number in PROTECTED[spec.key]:
        raise EditRefused(f"{spec.key.upper()}#{number} is protected and is never authored here.")
    if number not in getattr(policy, spec.key):
        raise EditRefused(f"{spec.key.upper()}#{number} is outside the numbers this policy may author.")
    old = table.entry(number)
    rows = list(new_rows) if isinstance(new_rows, (list, tuple)) else None
    if rows is None or len(rows) != len(spec.shape) or not all(isinstance(r, str) for r in rows):
        raise EditRefused(f"An {spec.file} entry has {len(spec.shape)} rows after its header.")
    for text in rows:
        if not text.isascii() or any(ord(c) < 0x20 or ord(c) == 0x7f for c in text):
            raise EditRefused("Rows hold printable ASCII only, without line breaks.")
    try:
        new = _check_entry(spec, number, [old.lines[0], *rows], 1)
    except ConditionFileError as exc:
        raise EditRefused(str(exc)) from None
    process = process_slot(table, old)
    for (block, row), before, after in zip(spec.blocks, old.lines[1:], new.lines[1:]):
        if before == after:
            continue
        if block in ("comment", "marker"):
            raise EditRefused(f"The {block} line is not an editable field.")
        for col, (a, b) in enumerate(zip(before.split(","), after.split(",")), 1):
            if a == b:
                continue
            f = _field_at(spec.key, process, block, row, col)
            where = f"{block} row {row} col {col}"
            if f is None or not f.verified:
                raise EditRefused(f"{where} is not a verified field for process {process}; it stays as saved.")
            if not f.editable:
                raise EditRefused(f"{f.label} ({where}) is read-only: the slot and its code move together.")
            low, high = f.limits[process]
            if not _UNSIGNED.fullmatch(b) or not low <= int(b) <= high:
                raise EditRefused(f"{f.label} must be a whole number from {low} to {high} for process {process}.")
    return new


def replace_entry(table: Table, number: int, new_rows, *, policy: Policy = DEFAULT_POLICY) -> Table:

    new = check_edit(table, number, new_rows, policy)
    entries = list(table.entries)
    entries[number - 1] = new
    return Table(table.kind, tuple(entries))


def diff(old: Table, new: Table) -> list[dict]:

    if old.kind != new.kind or len(old.entries) != len(new.entries):
        raise ValueError("Only two saves of the same condition file can be compared.")
    spec, out = old.spec, []
    for index, (a, b) in enumerate(zip(old.entries, new.entries)):
        if a == b:
            continue
        labels = (("header", 0), *spec.blocks)
        changes = [{"line": index * spec.size + i + 1, "block": block, "row": row, "old": x, "new": y}
                   for i, ((block, row), x, y) in enumerate(zip(labels, a.lines, b.lines)) if x != y]
        out.append({"number": a.number, "changes": changes})
    return out


def _configured(process: int | None) -> bool:
    return process is not None and process > 0


def compare(old: Table, new: Table) -> list[dict]:


    if old.kind != new.kind:
        raise ValueError("Only two saves of the same condition file can be compared.")
    spec, out = old.spec, []
    labels = (("header", 0), *spec.blocks)
    for index in range(max(len(old.entries), len(new.entries))):
        a = old.entries[index] if index < len(old.entries) else None
        b = new.entries[index] if index < len(new.entries) else None
        if a == b:
            continue
        before = process_slot(old, a) if a is not None else None
        after = process_slot(new, b) if b is not None else None
        if a is None or (old.kind != "wev" and not _configured(before) and _configured(after)):
            change = "added"
        elif b is None or (old.kind != "wev" and _configured(before) and not _configured(after)):
            change = "removed"
        else:
            change = "changed"
        fields = []
        lines_a = a.lines if a is not None else ("",) * spec.size
        lines_b = b.lines if b is not None else ("",) * spec.size
        for (block, row), x, y in zip(labels, lines_a, lines_b):
            if x == y:
                continue
            xs, ys = x.split(","), y.split(",")
            numeric = block in ("head", "body", "extdata") and len(xs) == len(ys)
            if not numeric:
                fields.append({"block": block, "row": row, "col": None, "label": "whole line",
                               "verified": False, "old": x, "new": y})
                continue
            for col, (u, v) in enumerate(zip(xs, ys), 1):
                if u == v:
                    continue
                known = _field_at(old.kind, after if b is not None else before, block, row, col)
                fields.append({"block": block, "row": row, "col": col,
                               "label": known.label if known else "unlabelled",
                               "verified": bool(known and known.verified), "old": u, "new": v})
        out.append({"number": index + 1, "change": change, "process_old": before,
                    "process_new": after, "fields": fields})
    return out
