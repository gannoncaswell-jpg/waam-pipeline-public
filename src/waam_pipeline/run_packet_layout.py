from __future__ import annotations

import dataclasses
from dataclasses import asdict, dataclass

FORM = "WAAM-RL-01"
VERSIONS = (1, 2, 3, 4)
VERSION = 4
REVS = {1: "A", 2: "B", 3: "C", 4: "D"}
FORM_NAMES = {1: "Run log — layer record", 2: "Weld Data Log", 3: "Weld Data Log", 4: "Weld Data Log"}
UNITS = ("metric", "imperial")
UNIT_CODES = {"metric": "M", "imperial": "I"}

PAGE_W_MM, PAGE_H_MM = 279.4, 215.9


SAFE_INSET_MM = 12.7
FIDUCIAL_MM = 7.0


FIDUCIAL_HOLE_MM = 3.0
QR_MM = 28.0
QR_VERSION = 4
QR_MODULES = 17 + 4 * QR_VERSION
QR_BORDER_MODULES = 4
DIGIT_W_MM, DIGIT_H_MM = 6.0, 9.0
MIN_DIGIT_W_MM, MIN_DIGIT_H_MM = 5.5, 9.0
DECIMAL_DOT_R_MM, DECIMAL_DOT_RISE_MM = 0.45, 1.0
OCR_INSET_MM = 1.0
ROW_PITCH_MM = 10.5
ROWS_PER_PAGE_V1 = 12
TABLE_TOP_MM = 54.0
_GAP_MM = 2.0
_LAYER_W_MM, _PASS_W_MM, _INITIALS_W_MM = 9.5, 6.5, 14.0
_SETUP_X_MM, _SETUP_LINES, _SETUP_COLUMNS = 102.0, 6, 3
_SIGNOFF_W_MM = 36.0

PAGE_W_V2_MM, PAGE_H_V2_MM = 215.9, 279.4
SAFE_RIGHT_V2, SAFE_BOTTOM_V2 = 203.2, 266.7
FIDUCIAL_RIGHT_X_V2, FIDUCIAL_BOTTOM_Y_V2 = 196.2, 259.7
QR_X_V2 = 166.2
CONTENT_X_V2, CONTENT_RIGHT_V2 = 21.7, 194.2
CONTENT_W_V2 = CONTENT_RIGHT_V2 - CONTENT_X_V2
HEADER_RIGHT_V2 = 163.2
TITLE_Y_V2, TITLE_H_V2 = 12.7, 9.0
NAME_LINE_Y_V2, NAME_LINE_H_V2 = 22.5, 8.0
ID_LINE_Y_V2, ID_LINE_H_V2 = 31.3, 4.0
FORM_LINE_Y_V2, FORM_LINE_H_V2 = 35.6, 4.0
GENERAL_HEADING_Y_V2, GENERAL_HEADING_H_V2 = 40.5, 4.5
GENERAL_HEADING_RIGHT_V2 = 160.0
GENERAL_TOP_V2, GENERAL_CELL_H_V2 = 45.8, 10.0
WEAVE_HEADING_Y_V2, WEAVE_HEADING_H_V2 = 86.8, 4.0
WEAVE_TOP_V2, WEAVE_CELL_H_V2 = 90.8, 10.0
LAYER_HEADING_Y_V2, HEADING_H_V2 = 101.8, 4.0
LAYER_HEADER_Y_V2, TABLE_HEADER_H_V2 = 105.8, 6.5
LAYER_TOP_V2 = 112.3
ROW_PITCH_V2 = 10.0
ROWS_PER_PAGE_V2 = 7
DIGIT_W_V2 = 6.8
COOLING_GAP_V2 = 1.0
RIGHT_PANEL_GAP_V2 = 4.0
INSTRUCTIONS_H_V2 = 28.0
FOOTER_H_V2 = 7.0
COOLING_LAYER_W_V3 = 13.0
COOLING_DIGIT_W_V3 = 6.0
HELD_W_V3 = 10.0
HELD_BOX_V3 = 6.0
RIGHT_PANEL_GAP_V3 = 3.0
INSTRUCTIONS_H_V3 = 40.0
FOOTER_H_V3 = 9.0
LOGO_X_V4 = 36.0
LOGO_W_V4 = 24.0
LOGO_H_V4 = 9.0


LOGO_CLEAR_MM = 15.0
TEST_BANNER_X_V4 = 132.2
TEST_BANNER_W_V4 = 30.0


COMBS = (
    ("pre_weld", "Pre-weld", "pre_weld", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t20", "+20 s", "readings.20", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t40", "+40 s", "readings.40", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t60", "+60 s", "readings.60", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("height", "Height", "height_mm", {"metric": ("mm", 4, 1), "imperial": ("in", 5, 3)}),
    ("width", "Width", "width_mm", {"metric": ("mm", 4, 1), "imperial": ("in", 4, 3)}),
    ("current", "Amps", "current_a", {"metric": ("A", 3, 0), "imperial": ("A", 3, 0)}),
    ("voltage", "Volts", "voltage_v", {"metric": ("V", 3, 1), "imperial": ("V", 3, 1)}),
)

COMBS_V2 = (
    ("current", "Amperage", "current_a", {"metric": ("A", 3, 0), "imperial": ("A", 3, 0)}),
    ("voltage", "Voltage", "voltage_v", {"metric": ("V", 3, 1), "imperial": ("V", 3, 1)}),
    ("arc_time", "Time", "arc_time_s", {"metric": ("s", 4, 0), "imperial": ("s", 4, 0)}),
    ("width", "Width", "width_mm", {"metric": ("mm", 4, 1), "imperial": ("in", 4, 3)}),
    ("height", "Height", "height_mm", {"metric": ("mm", 4, 1), "imperial": ("in", 5, 3)}),
    ("pre_weld", "Temp", "pre_weld", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t20", "+20 s", "readings.20", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t40", "+40 s", "readings.40", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t60", "+60 s", "readings.60", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
)
LAYER_COMBS_V2 = COMBS_V2[:6]
COOLING_COMBS_V2 = COMBS_V2[6:]
COOLING_COMBS_V3 = (
    ("t_end", "End of weld", "readings.0", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t10", "+10 s", "readings.10", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t30", "+30 s", "readings.30", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
    ("t60", "+60 s", "readings.60", {"metric": ("°C", 4, 0), "imperial": ("°F", 4, 0)}),
)


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.w / 2, self.y + self.h / 2

    def overlaps(self, other: "Box", tolerance: float = 1e-6) -> bool:

        return (self.x < other.right - tolerance and other.x < self.right - tolerance
                and self.y < other.bottom - tolerance and other.y < self.bottom - tolerance)

    def inside(self, other: "Box", tolerance: float = 1e-6) -> bool:
        return (self.x >= other.x - tolerance and self.y >= other.y - tolerance
                and self.right <= other.right + tolerance and self.bottom <= other.bottom + tolerance)


@dataclass(frozen=True)
class PageFamily:
    page: Box
    fiducials: tuple[Box, Box, Box, Box]
    fiducial_hole: Box
    qr: Box


def _page_family(width: float, height: float) -> PageFamily:
    left = top = SAFE_INSET_MM
    right, bottom = width - SAFE_INSET_MM, height - SAFE_INSET_MM
    corner_x, corner_y = right - FIDUCIAL_MM, bottom - FIDUCIAL_MM
    fiducials = (Box(left, top, FIDUCIAL_MM, FIDUCIAL_MM),
                 Box(corner_x, top, FIDUCIAL_MM, FIDUCIAL_MM),
                 Box(left, corner_y, FIDUCIAL_MM, FIDUCIAL_MM),
                 Box(corner_x, corner_y, FIDUCIAL_MM, FIDUCIAL_MM))
    inset = (FIDUCIAL_MM - FIDUCIAL_HOLE_MM) / 2
    hole = Box(left + inset, top + inset, FIDUCIAL_HOLE_MM, FIDUCIAL_HOLE_MM)
    qr = Box(corner_x - 2.0 - QR_MM, top, QR_MM, QR_MM)
    return PageFamily(Box(0.0, 0.0, width, height), fiducials, hole, qr)


FAMILIES = {
    "landscape": _page_family(PAGE_W_MM, PAGE_H_MM),
    "portrait": PageFamily(
        Box(0.0, 0.0, PAGE_W_V2_MM, PAGE_H_V2_MM),
        (Box(SAFE_INSET_MM, SAFE_INSET_MM, FIDUCIAL_MM, FIDUCIAL_MM),
         Box(FIDUCIAL_RIGHT_X_V2, SAFE_INSET_MM, FIDUCIAL_MM, FIDUCIAL_MM),
         Box(SAFE_INSET_MM, FIDUCIAL_BOTTOM_Y_V2, FIDUCIAL_MM, FIDUCIAL_MM),
         Box(FIDUCIAL_RIGHT_X_V2, FIDUCIAL_BOTTOM_Y_V2, FIDUCIAL_MM, FIDUCIAL_MM)),
        Box(14.7, 14.7, FIDUCIAL_HOLE_MM, FIDUCIAL_HOLE_MM),
        Box(QR_X_V2, SAFE_INSET_MM, QR_MM, QR_MM)),
}


def family(version: int) -> str:
    if type(version) is not int or version not in VERSIONS:
        raise ValueError(f"unknown run-log layout version {version!r}")
    return "landscape" if version == 1 else "portrait"


@dataclass(frozen=True)
class Comb:
    field: str
    label: str
    target: str
    unit: str
    decimals: int
    boxes: tuple[Box, ...]

    @property
    def decimal_after(self) -> int | None:

        return len(self.boxes) - self.decimals if self.decimals else None

    @property
    def decimal_point(self) -> tuple[float, float] | None:
        if self.decimal_after is None:
            return None
        edge = self.boxes[self.decimal_after]
        return edge.x, edge.bottom - DECIMAL_DOT_RISE_MM

    @property
    def maximum(self) -> float:

        return (10 ** len(self.boxes) - 1) / 10 ** self.decimals

    @property
    def outline(self) -> Box:
        first, last = self.boxes[0], self.boxes[-1]
        return Box(first.x, first.y, last.right - first.x, first.h)


@dataclass(frozen=True)
class Mark:
    field: str
    label: str
    target: str
    box: Box


def ocr_crop(box: Box) -> Box:

    return Box(box.x + OCR_INSET_MM, box.y + OCR_INSET_MM, box.w - 2 * OCR_INSET_MM, box.h - 2 * OCR_INSET_MM)


@dataclass(frozen=True)
class Segment:
    name: str
    band: Box
    layer: Box
    fields: tuple[str, ...]
    marks: tuple[str, ...] = ()


@dataclass(frozen=True)
class Row:
    slot: int
    band: Box
    layer: Box
    pass_: Box | None
    combs: tuple[Comb, ...]
    initials: Box | None
    segments: tuple[Segment, ...] = ()
    marks: tuple[Mark, ...] = ()


@dataclass(frozen=True)
class Column:
    name: str
    label: str
    unit: str
    box: Box


@dataclass(frozen=True)
class Cell:
    key: str
    label: str
    unit: str
    box: Box
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Layout:
    version: int
    form: str
    rev: str
    units: str
    page: Box
    safe: Box
    fiducials: tuple[Box, Box, Box, Box]
    fiducial_hole: Box
    qr: Box
    qr_text: Box
    header: tuple[tuple[str, Box], ...]
    setup: Box
    setup_title: Box
    setup_slots: tuple[Box, ...]
    setup_lines: tuple[Box, ...]
    instructions: Box
    table_header: Box
    columns: tuple[Column, ...]
    rows: tuple[Row, ...]
    notes: Box
    signoff: tuple[tuple[str, str, Box], ...]
    footer: Box

    @property
    def rows_per_page(self) -> int:
        return len(self.rows)

    @property
    def form_name(self) -> str:
        return FORM_NAMES[self.version]

    @property
    def scan_regions(self) -> tuple[Box, ...]:
        return (self.notes,)

    def header_box(self, name: str) -> Box:
        return dict(self.header)[name]

    def regions(self) -> list[tuple[str, Box]]:

        found = [(f"fiducial {i}", box) for i, box in enumerate(self.fiducials)]
        found += [("qr", self.qr), ("qr_text", self.qr_text)]
        found += [(f"header {name}", box) for name, box in self.header]
        found += [("setup", self.setup), ("instructions", self.instructions),
                  ("table_header", self.table_header)]
        for row in self.rows:
            found += [(f"row {row.slot} layer", row.layer), (f"row {row.slot} pass", row.pass_),
                      (f"row {row.slot} initials", row.initials)]
            found += [(f"row {row.slot} {comb.field} {i}", box)
                      for comb in row.combs for i, box in enumerate(comb.boxes)]
        found += [("notes", self.notes), ("footer", self.footer)]
        found += [(f"signoff {name}", box) for name, _, box in self.signoff]
        return found

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class WeldLogLayout:
    version: int
    form: str
    rev: str
    units: str
    page: Box
    safe: Box
    fiducials: tuple[Box, Box, Box, Box]
    fiducial_hole: Box
    qr: Box
    qr_text: Box
    title: Box
    name_line: tuple[tuple[str, str, Box], ...]
    id_line: Box
    form_line: Box
    general_heading: Box
    general: tuple[Cell, ...]
    weave_heading: Box
    weave: tuple[Cell, ...]
    layer_heading: Box
    layer_columns: tuple[Column, ...]
    cooling_heading: Box
    cooling_columns: tuple[Column, ...]
    rows: tuple[Row, ...]
    instructions: Box
    notes: Box
    footer: Box
    test_banner: Box | None = None
    logo: Box | None = None

    @property
    def rows_per_page(self) -> int:
        return len(self.rows)

    @property
    def form_name(self) -> str:
        return FORM_NAMES[self.version]

    @property
    def scan_regions(self) -> tuple[Box, ...]:
        header = Box(CONTENT_X_V2, NAME_LINE_Y_V2, CONTENT_W_V2,
                     WEAVE_TOP_V2 + WEAVE_CELL_H_V2 - NAME_LINE_Y_V2)
        return header, self.notes

    def regions(self) -> list[tuple[str, Box]]:
        found = [(f"fiducial {i}", box) for i, box in enumerate(self.fiducials)]
        found += [("qr", self.qr), ("qr_text", self.qr_text), ("title", self.title)]
        if self.test_banner is not None:
            found += [("test banner", self.test_banner)]
        if self.logo is not None:
            found += [("logo", self.logo)]
        found += [(f"name {name}", box) for name, _, box in self.name_line]
        found += [("id_line", self.id_line), ("form_line", self.form_line),
                  ("general_heading", self.general_heading)]
        found += [(f"general {cell.key}", cell.box) for cell in self.general]
        found += [("weave_heading", self.weave_heading)]
        found += [(f"weave {cell.key}", cell.box) for cell in self.weave]
        found += [("layer_heading", self.layer_heading)]
        found += [(f"layer column {column.name}", column.box) for column in self.layer_columns]
        found += [("cooling_heading", self.cooling_heading)]
        found += [(f"cooling column {column.name}", column.box) for column in self.cooling_columns]
        for row in self.rows:
            found += [(f"row {row.slot} {segment.name} layer", segment.layer) for segment in row.segments]
            found += [(f"row {row.slot} {comb.field} {i}", box)
                      for comb in row.combs for i, box in enumerate(comb.boxes)]
            found += [(f"row {row.slot} {mark.field}", mark.box) for mark in row.marks]
        found += [("instructions", self.instructions), ("notes", self.notes), ("footer", self.footer)]
        return found

    def as_dict(self) -> dict:
        return asdict(self)


def _columns(units: str) -> tuple[list[tuple[str, str, str, float, float]], float]:

    x = SAFE_INSET_MM
    columns = [("layer", "Layer", "", x, _LAYER_W_MM), ("pass", "Pass", "", x + _LAYER_W_MM, _PASS_W_MM)]
    x += _LAYER_W_MM + _PASS_W_MM + _GAP_MM
    for field, label, _, formats in COMBS:
        unit, count, _ = formats[units]
        columns.append((field, label, unit, x, count * DIGIT_W_MM))
        x += count * DIGIT_W_MM + _GAP_MM
    columns.append(("initials", "Initials", "", x, _INITIALS_W_MM))
    return columns, x + _INITIALS_W_MM


def _layout_v1(units: str) -> Layout:
    page_family = FAMILIES["landscape"]
    left = top = SAFE_INSET_MM
    right, bottom = PAGE_W_MM - SAFE_INSET_MM, PAGE_H_MM - SAFE_INSET_MM
    width = right - left
    corner_x, corner_y = right - FIDUCIAL_MM, bottom - FIDUCIAL_MM
    fiducials = page_family.fiducials
    fiducial_hole = page_family.fiducial_hole
    qr = page_family.qr
    qr_text = Box(qr.x - 2.9, qr.bottom + 0.6, qr.w + 5.8, 4.0)
    text_x = left + FIDUCIAL_MM + 4.0
    text_w = _SETUP_X_MM - 3.0 - text_x
    header = (("title", Box(text_x, top, text_w, 6.0)), ("form", Box(text_x, top + 6.3, text_w, 3.5)),
              ("run", Box(text_x, top + 10.3, text_w, 5.5)), ("packet", Box(text_x, top + 16.3, text_w, 5.5)),
              ("units", Box(text_x, top + 22.3, text_w, 5.5)))
    setup = Box(_SETUP_X_MM, top, qr.x - 3.0 - _SETUP_X_MM, QR_MM)
    setup_title = Box(setup.x + 2.0, top + 0.5, setup.w - 4.0, 3.5)
    slot_w = (setup.w - 4.0) / _SETUP_COLUMNS
    setup_slots = tuple(Box(setup.x + 2.0 + column * slot_w, top + 4.0 + line * 3.5, slot_w, 3.5)
                        for line in range(_SETUP_LINES) for column in range(_SETUP_COLUMNS))
    setup_lines = tuple(Box(setup.x + 2.0, top + 4.0 + line * 3.5, setup.w - 4.0, 3.5)
                        for line in range(_SETUP_LINES))
    instructions = Box(left, qr_text.y, qr_text.x - 2.0 - left, qr_text.h)
    specs, table_right = _columns(units)
    if table_right > right + 1e-6:
        raise ValueError("run-log table is wider than the safe area")
    table_w = table_right - left
    table_header = Box(left, qr_text.bottom + 0.7, table_w, TABLE_TOP_MM - qr_text.bottom - 0.7)
    columns = tuple(Column(name, label, unit, Box(x, table_header.y, w, table_header.h))
                    for name, label, unit, x, w in specs)
    x_of = {name: (x, w) for name, _, _, x, w in specs}
    rows = []
    gap = (ROW_PITCH_MM - DIGIT_H_MM) / 2
    for slot in range(ROWS_PER_PAGE_V1):
        row_top = TABLE_TOP_MM + slot * ROW_PITCH_MM
        cell_y = row_top + gap

        def cell(name, y=cell_y):
            x, w = x_of[name]
            return Box(x, y, w, DIGIT_H_MM)

        combs = []
        for field, label, target, formats in COMBS:
            x, _ = x_of[field]
            unit, count, decimals = formats[units]
            combs.append(Comb(field, label, target, unit, decimals,
                              tuple(Box(x + i * DIGIT_W_MM, cell_y, DIGIT_W_MM, DIGIT_H_MM) for i in range(count))))
        rows.append(Row(slot, Box(left, row_top, table_w, ROW_PITCH_MM), cell("layer"), cell("pass"),
                        tuple(combs), cell("initials")))
    notes_y = TABLE_TOP_MM + ROWS_PER_PAGE_V1 * ROW_PITCH_MM + 1.5
    notes_h = corner_y - 1.5 - notes_y
    notes_w = width - 2.0 - 3 * _SIGNOFF_W_MM - 2 * 2.0
    notes = Box(left, notes_y, notes_w, notes_h)
    sign_x = notes.right + 2.0
    signoff = tuple((name, label, Box(sign_x + i * (_SIGNOFF_W_MM + 2.0), notes_y, _SIGNOFF_W_MM, notes_h))
                    for i, (name, label) in enumerate((("operator", "Operator (print name)"),
                                                       ("checked", "Checked by"), ("date", "Date"))))
    footer = Box(left + FIDUCIAL_MM + 2.0, corner_y, corner_x - 2.0 - (left + FIDUCIAL_MM + 2.0), FIDUCIAL_MM)
    return Layout(1, FORM, REVS[1], units, page_family.page,
                  Box(left, top, width, bottom - top), fiducials, fiducial_hole, qr, qr_text, header,
                  setup, setup_title, setup_slots, setup_lines, instructions, table_header,
                  columns, tuple(rows), notes, signoff, footer)


def _cells_v2(units: str) -> tuple[tuple[Cell, ...], tuple[Cell, ...]]:

    length, wfs, speed = (("mm", "m/min", "mm/min") if units == "metric" else ("in", "in/min", "in/min"))
    temperature = "°C" if units == "metric" else "°F"
    gas_flow = "L/min" if units == "metric" else "CFH"
    general_specs = (
        ("wfs", "Nominal WFS", wfs, ()),
        ("voltage", "Nominal Voltage", "V", ()),
        ("gas", "Shielding Gas", "", ()),
        ("gas_flow", "Gas Flow Rate", gas_flow, ()),
        ("travel", "Travel Speed", speed, ()),
        ("waveform", "Waveform", "", ()),
        ("ctwd", "CTWD", length, ()),
        ("wire", "Wire Type & Diameter", "", ()),
        ("machine", "Machine Used", "", ("FLEX", "CO-BOT", "IND")),
        ("crater", "Crater Fill", "sec", ()),
        ("interpass", "Nominal Interpass Temp", temperature, ()),
        ("weave", "Weave", "", ("YES", "NO")),
    )
    general = tuple(Cell(key, label, unit,
                         Box(CONTENT_X_V2 + (index % 3) * CONTENT_W_V2 / 3,
                             GENERAL_TOP_V2 + (index // 3) * GENERAL_CELL_H_V2,
                             CONTENT_W_V2 / 3, GENERAL_CELL_H_V2), options)
                    for index, (key, label, unit, options) in enumerate(general_specs))
    weave_specs = (
        ("weave_type", "Weave Type", ""),
        ("osc_width", "Oscillation Width", length),
        ("dwell", "Dwell Time", "sec"),
        ("osc_speed", "Oscillation Speed", speed),
    )
    weave = tuple(Cell(key, label, unit,
                       Box(CONTENT_X_V2 + index * CONTENT_W_V2 / 4, WEAVE_TOP_V2,
                           CONTENT_W_V2 / 4, WEAVE_CELL_H_V2))
                  for index, (key, label, unit) in enumerate(weave_specs))
    return general, weave


def _table_v2(units: str, specs, y: float, layer_w: float, *,
              digit_w: float = DIGIT_W_V2) -> tuple[tuple[Column, ...], float]:
    columns = [Column("layer", "Layer", "", Box(CONTENT_X_V2, y, layer_w, TABLE_HEADER_H_V2))]
    x = CONTENT_X_V2 + layer_w
    for field, label, _, formats in specs:
        unit, count, _ = formats[units]
        width = count * digit_w
        columns.append(Column(field, label, unit, Box(x, y, width, TABLE_HEADER_H_V2)))
        x += width
    return tuple(columns), x


def _row_combs_v2(units: str, specs, x: float, y: float, *, digit_w: float = DIGIT_W_V2) -> tuple[Comb, ...]:
    combs = []
    for field, label, target, formats in specs:
        unit, count, decimals = formats[units]
        combs.append(Comb(field, label, target, unit, decimals,
                          tuple(Box(x + index * digit_w, y, digit_w, ROW_PITCH_V2)
                                for index in range(count))))
        x += count * digit_w
    return tuple(combs)


def _layout_v2(units: str) -> WeldLogLayout:
    page_family = FAMILIES["portrait"]
    safe = Box(SAFE_INSET_MM, SAFE_INSET_MM,
               PAGE_W_V2_MM - 2 * SAFE_INSET_MM, PAGE_H_V2_MM - 2 * SAFE_INSET_MM)
    qr = page_family.qr
    qr_text = Box(qr.x - 2.9, qr.bottom + 0.6, qr.w + 5.8, 4.0)
    header_w = HEADER_RIGHT_V2 - CONTENT_X_V2
    title = Box(CONTENT_X_V2, TITLE_Y_V2, header_w, TITLE_H_V2)
    name_w = header_w / 3
    name_line = tuple((name, label, Box(CONTENT_X_V2 + index * name_w, NAME_LINE_Y_V2,
                                        name_w, NAME_LINE_H_V2))
                      for index, (name, label) in enumerate((
                          ("name", "Name:"), ("date", "Date:"), ("weld", "Weld #:"))))
    id_line = Box(CONTENT_X_V2, ID_LINE_Y_V2, header_w, ID_LINE_H_V2)
    form_line = Box(CONTENT_X_V2, FORM_LINE_Y_V2, header_w, FORM_LINE_H_V2)
    general_heading = Box(CONTENT_X_V2, GENERAL_HEADING_Y_V2, GENERAL_HEADING_RIGHT_V2 - CONTENT_X_V2,
                          GENERAL_HEADING_H_V2)
    general, weave = _cells_v2(units)
    weave_heading = Box(CONTENT_X_V2, WEAVE_HEADING_Y_V2, CONTENT_W_V2, WEAVE_HEADING_H_V2)
    layer_heading = Box(CONTENT_X_V2, LAYER_HEADING_Y_V2, CONTENT_W_V2, HEADING_H_V2)

    layer_digits = sum(formats[units][1] for _, _, _, formats in LAYER_COMBS_V2)
    layer_w = CONTENT_W_V2 - layer_digits * DIGIT_W_V2
    layer_columns, layer_right = _table_v2(units, LAYER_COMBS_V2, LAYER_HEADER_Y_V2, layer_w)
    cooling_heading_y = LAYER_TOP_V2 + ROWS_PER_PAGE_V2 * ROW_PITCH_V2 + COOLING_GAP_V2
    cooling_header_y = cooling_heading_y + HEADING_H_V2
    cooling_top = cooling_header_y + TABLE_HEADER_H_V2
    cooling_columns, cooling_right = _table_v2(units, COOLING_COMBS_V2, cooling_header_y, layer_w)
    cooling_heading = Box(CONTENT_X_V2, cooling_heading_y, cooling_right - CONTENT_X_V2, HEADING_H_V2)

    rows = []
    layer_fields = tuple(spec[0] for spec in LAYER_COMBS_V2)
    cooling_fields = tuple(spec[0] for spec in COOLING_COMBS_V2)
    for slot in range(ROWS_PER_PAGE_V2):
        layer_y = LAYER_TOP_V2 + slot * ROW_PITCH_V2
        cooling_y = cooling_top + slot * ROW_PITCH_V2
        layer_cell = Box(CONTENT_X_V2, layer_y, layer_w, ROW_PITCH_V2)
        cooling_cell = Box(CONTENT_X_V2, cooling_y, layer_w, ROW_PITCH_V2)
        layer_band = Box(CONTENT_X_V2, layer_y, layer_right - CONTENT_X_V2, ROW_PITCH_V2)
        cooling_band = Box(CONTENT_X_V2, cooling_y, cooling_right - CONTENT_X_V2, ROW_PITCH_V2)
        layer_combs = _row_combs_v2(units, LAYER_COMBS_V2, layer_cell.right, layer_y)
        cooling_combs = _row_combs_v2(units, COOLING_COMBS_V2, cooling_cell.right, cooling_y)
        segments = (Segment("layer", layer_band, layer_cell, layer_fields),
                    Segment("cooling", cooling_band, cooling_cell, cooling_fields))
        rows.append(Row(slot, layer_band, layer_cell, None, layer_combs + cooling_combs, None, segments))

    panel_x = cooling_right + RIGHT_PANEL_GAP_V2
    panel_w = CONTENT_RIGHT_V2 - panel_x
    instructions = Box(panel_x, cooling_heading_y, panel_w, INSTRUCTIONS_H_V2)
    footer = Box(panel_x, safe.bottom - FOOTER_H_V2, panel_w, FOOTER_H_V2)
    notes = Box(panel_x, instructions.bottom, panel_w, footer.y - instructions.bottom)
    return WeldLogLayout(
        version=2, form=FORM, rev=REVS[2], units=units, page=page_family.page, safe=safe,
        fiducials=page_family.fiducials, fiducial_hole=page_family.fiducial_hole, qr=qr, qr_text=qr_text,
        title=title, name_line=name_line, id_line=id_line, form_line=form_line,
        general_heading=general_heading, general=general, weave_heading=weave_heading, weave=weave,
        layer_heading=layer_heading, layer_columns=layer_columns, cooling_heading=cooling_heading,
        cooling_columns=cooling_columns, rows=tuple(rows), instructions=instructions, notes=notes, footer=footer)


def _layout_v3(units: str) -> WeldLogLayout:
    page_family = FAMILIES["portrait"]
    safe = Box(SAFE_INSET_MM, SAFE_INSET_MM,
               PAGE_W_V2_MM - 2 * SAFE_INSET_MM, PAGE_H_V2_MM - 2 * SAFE_INSET_MM)
    qr = page_family.qr
    qr_text = Box(qr.x - 2.9, qr.bottom + 0.6, qr.w + 5.8, 4.0)
    header_w = HEADER_RIGHT_V2 - CONTENT_X_V2
    test_banner = Box(CONTENT_X_V2, TITLE_Y_V2, 40.0, TITLE_H_V2)
    title = Box(test_banner.right, TITLE_Y_V2, HEADER_RIGHT_V2 - test_banner.right, TITLE_H_V2)
    name_w = header_w / 3
    name_line = tuple((name, label, Box(CONTENT_X_V2 + index * name_w, NAME_LINE_Y_V2,
                                        name_w, NAME_LINE_H_V2))
                      for index, (name, label) in enumerate((
                          ("name", "Name:"), ("date", "Date:"), ("weld", "Weld #:"))))
    id_line = Box(CONTENT_X_V2, ID_LINE_Y_V2, header_w, ID_LINE_H_V2)
    form_line = Box(CONTENT_X_V2, FORM_LINE_Y_V2, header_w, FORM_LINE_H_V2)
    general_heading = Box(CONTENT_X_V2, GENERAL_HEADING_Y_V2, GENERAL_HEADING_RIGHT_V2 - CONTENT_X_V2,
                          GENERAL_HEADING_H_V2)
    general, weave = _cells_v2(units)
    weave_heading = Box(CONTENT_X_V2, WEAVE_HEADING_Y_V2, CONTENT_W_V2, WEAVE_HEADING_H_V2)
    layer_heading = Box(CONTENT_X_V2, LAYER_HEADING_Y_V2, CONTENT_W_V2, HEADING_H_V2)

    layer_digits = sum(formats[units][1] for _, _, _, formats in LAYER_COMBS_V2)
    layer_w = CONTENT_W_V2 - layer_digits * DIGIT_W_V2
    layer_columns, layer_right = _table_v2(units, LAYER_COMBS_V2, LAYER_HEADER_Y_V2, layer_w)
    cooling_heading_y = LAYER_TOP_V2 + ROWS_PER_PAGE_V2 * ROW_PITCH_V2 + COOLING_GAP_V2
    cooling_header_y = cooling_heading_y + HEADING_H_V2
    cooling_top = cooling_header_y + TABLE_HEADER_H_V2
    cooling_columns, cooling_right = _table_v2(
        units, COOLING_COMBS_V3, cooling_header_y, COOLING_LAYER_W_V3, digit_w=COOLING_DIGIT_W_V3)
    held_column = Column("held", "Held", "", Box(cooling_right, cooling_header_y, HELD_W_V3, TABLE_HEADER_H_V2))
    cooling_columns += (held_column,)
    cooling_right = held_column.box.right
    cooling_heading = Box(CONTENT_X_V2, cooling_heading_y, cooling_right - CONTENT_X_V2, HEADING_H_V2)

    rows = []
    layer_fields = tuple(spec[0] for spec in LAYER_COMBS_V2)
    cooling_fields = tuple(spec[0] for spec in COOLING_COMBS_V3)
    for slot in range(ROWS_PER_PAGE_V2):
        layer_y = LAYER_TOP_V2 + slot * ROW_PITCH_V2
        cooling_y = cooling_top + slot * ROW_PITCH_V2
        layer_cell = Box(CONTENT_X_V2, layer_y, layer_w, ROW_PITCH_V2)
        cooling_cell = Box(CONTENT_X_V2, cooling_y, COOLING_LAYER_W_V3, ROW_PITCH_V2)
        layer_band = Box(CONTENT_X_V2, layer_y, layer_right - CONTENT_X_V2, ROW_PITCH_V2)
        cooling_band = Box(CONTENT_X_V2, cooling_y, cooling_right - CONTENT_X_V2, ROW_PITCH_V2)
        layer_combs = _row_combs_v2(units, LAYER_COMBS_V2, layer_cell.right, layer_y)
        cooling_combs = _row_combs_v2(units, COOLING_COMBS_V3, cooling_cell.right, cooling_y,
                                      digit_w=COOLING_DIGIT_W_V3)
        held_cell = Box(held_column.box.x, cooling_y, HELD_W_V3, ROW_PITCH_V2)
        held_mark = Mark("held", "Held", "interpass_held",
                         Box(held_cell.center[0] - HELD_BOX_V3 / 2, held_cell.center[1] - HELD_BOX_V3 / 2,
                             HELD_BOX_V3, HELD_BOX_V3))
        segments = (Segment("layer", layer_band, layer_cell, layer_fields),
                    Segment("cooling", cooling_band, cooling_cell, cooling_fields, ("held",)))
        rows.append(Row(slot, layer_band, layer_cell, None, layer_combs + cooling_combs, None, segments,
                        (held_mark,)))

    panel_x = cooling_right + RIGHT_PANEL_GAP_V3
    panel_w = CONTENT_RIGHT_V2 - panel_x
    instructions = Box(panel_x, cooling_heading_y, panel_w, INSTRUCTIONS_H_V3)
    footer = Box(panel_x, safe.bottom - FOOTER_H_V3, panel_w, FOOTER_H_V3)
    notes = Box(panel_x, instructions.bottom, panel_w, footer.y - instructions.bottom)
    return WeldLogLayout(
        version=3, form=FORM, rev=REVS[3], units=units, page=page_family.page, safe=safe,
        fiducials=page_family.fiducials, fiducial_hole=page_family.fiducial_hole, qr=qr, qr_text=qr_text,
        title=title, name_line=name_line, id_line=id_line, form_line=form_line,
        general_heading=general_heading, general=general, weave_heading=weave_heading, weave=weave,
        layer_heading=layer_heading, layer_columns=layer_columns, cooling_heading=cooling_heading,
        cooling_columns=cooling_columns, rows=tuple(rows), instructions=instructions, notes=notes, footer=footer,
        test_banner=test_banner)


def _layout_v4(units: str) -> WeldLogLayout:
    logo = Box(LOGO_X_V4, TITLE_Y_V2, LOGO_W_V4, LOGO_H_V4)
    banner = Box(TEST_BANNER_X_V4, TITLE_Y_V2, TEST_BANNER_W_V4, TITLE_H_V2)
    title_x = logo.right + 2.0
    return dataclasses.replace(
        _layout_v3(units), version=4, rev=REVS[4], logo=logo, test_banner=banner,
        title=Box(title_x, TITLE_Y_V2, banner.x - 2.0 - title_x, TITLE_H_V2))


def layout(units: str, version: int) -> Layout | WeldLogLayout:
    if units not in UNITS:
        raise ValueError("units must be metric or imperial")
    if type(version) is not int or version not in VERSIONS:
        raise ValueError(f"unknown run-log layout version {version!r}")
    if version == 1:
        return _layout_v1(units)
    if version == 2:
        return _layout_v2(units)
    return _layout_v3(units) if version == 3 else _layout_v4(units)


def rows_per_page(version: int) -> int:
    if type(version) is not int or version not in VERSIONS:
        raise ValueError(f"unknown run-log layout version {version!r}")
    return ROWS_PER_PAGE_V1 if version == 1 else ROWS_PER_PAGE_V2


def pages_for(row_count: int, version: int) -> int:
    if type(row_count) is not int or row_count < 1:
        raise ValueError("a packet needs at least one row")
    return -(-row_count // rows_per_page(version))
