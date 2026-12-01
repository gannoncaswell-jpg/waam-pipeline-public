from __future__ import annotations

import datetime as dt
import io

from . import branding
from . import run_packet_layout as spec

MISSING = ("Paper run-log packets are not installed on this server: it needs the 'packets' "
           "extra (pip install 'reportlab>=4.0' 'segno>=1.6'). Nothing was issued.")
_PT = 72 / 25.4
_GRID = 0.55
_FAINT = 0.4


class RendererUnavailable(RuntimeError):
    pass


def _modules():
    try:
        import segno
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from reportlab.pdfgen import canvas
    except ImportError:
        raise RendererUnavailable(MISSING) from None
    return canvas, stringWidth, segno


def require() -> None:
    _modules()


def versions() -> dict:
    _modules()
    import reportlab
    import segno
    return {"reportlab": reportlab.Version, "segno": segno.__version__}


def _plain(text) -> str:


    text = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in str(text))
    return text.encode("cp1252", "replace").decode("cp1252")


class _Page:
    def __init__(self, canvas, width_of, layout: spec.Layout | spec.WeldLogLayout):
        self.c, self.width_of, self.layout = canvas, width_of, layout

    def _y(self, mm: float) -> float:
        return (self.layout.page.h - mm) * _PT

    def rect(self, box: spec.Box, *, fill=False, gray=0.0, line=0.5):
        self.c.setLineWidth(line)
        self.c.setStrokeGray(gray)
        self.c.setFillGray(gray)
        self.c.rect(box.x * _PT, self._y(box.bottom), box.w * _PT, box.h * _PT,
                    stroke=0 if fill else 1, fill=1 if fill else 0)

    def line(self, x0, y0, x1, y1, *, gray=0.0, width=0.5):
        self.c.setLineWidth(width)
        self.c.setStrokeGray(gray)
        self.c.line(x0 * _PT, self._y(y0), x1 * _PT, self._y(y1))

    def text(self, box: spec.Box, text, *, size: float, bold=False, align="left", gray=0.0,
             top: float | None = None, minimum: float = 5.0, font: str | None = None):

        font = font or ("Helvetica-Bold" if bold else "Helvetica")
        text, limit = _plain(text), box.w * _PT
        while size > minimum and self.width_of(text, font, size) > limit:
            size = max(minimum, size - 0.25)
        if self.width_of(text, font, size) > limit:
            while text and self.width_of(text + "…", font, size) > limit:
                text = text[:-1]
            text += "…"
        self.c.setFont(font, size)
        self.c.setFillGray(gray)
        middle = box.y + (box.h / 2 if top is None else top)
        baseline = self._y(middle) - 0.35 * size
        if align == "center":
            self.c.drawCentredString((box.x + box.w / 2) * _PT, baseline, text)
        elif align == "right":
            self.c.drawRightString(box.right * _PT, baseline, text)
        else:
            self.c.drawString(box.x * _PT, baseline, text)

    def ellipse(self, box: spec.Box, *, gray=0.0, line=0.5):
        self.c.setLineWidth(line)
        self.c.setStrokeGray(gray)
        self.c.ellipse(box.x * _PT, self._y(box.bottom), box.right * _PT, self._y(box.y), stroke=1, fill=0)

    def wrapped(self, box: spec.Box, text, *, size: float, font: str, gray=0.0, minimum: float = 5.0):

        text = _plain(text)

        def wrap(at_size):
            limit = box.w * _PT
            lines = []
            current = ""
            for word in text.split():
                candidate = f"{current} {word}" if current else word
                if current and self.width_of(candidate, font, at_size) > limit:
                    lines.append(current)
                    current = word
                else:
                    current = candidate
            if current:
                lines.append(current)
            return lines

        while True:
            lines = wrap(size)
            leading = size * 1.18
            if len(lines) * leading <= box.h * _PT or size <= minimum:
                break
            size = max(minimum, size - 0.25)
        maximum = max(1, int(box.h * _PT / leading))
        if len(lines) > maximum:
            lines = lines[:maximum]
            last = lines[-1]
            while last and self.width_of(last + "…", font, size) > box.w * _PT:
                last = last[:-1]
            lines[-1] = last.rstrip() + "…"
        self.c.setFont(font, size)
        self.c.setFillGray(gray)
        top = self._y(box.y)
        for index, line in enumerate(lines):
            self.c.drawString(box.x * _PT, top - size - index * leading, line)

    def qr(self, box: spec.Box, matrix):
        size = len(matrix)
        if size != spec.QR_MODULES:
            raise ValueError("QR symbol does not match the layout's fixed version")
        module = box.w / (size + 2 * spec.QR_BORDER_MODULES)
        path = self.c.beginPath()
        for row, cells in enumerate(matrix):
            start = None
            for column, dark in enumerate([*cells, 0]):
                if dark and start is None:
                    start = column
                elif not dark and start is not None:
                    x = box.x + (spec.QR_BORDER_MODULES + start) * module
                    y = box.y + (spec.QR_BORDER_MODULES + row) * module
                    path.rect(x * _PT, self._y(y + module), (column - start) * module * _PT, module * _PT)
                    start = None
        self.c.setFillGray(0)
        self.c.drawPath(path, stroke=0, fill=1)


def _inset(box: spec.Box, mm: float = 1.5) -> spec.Box:
    return spec.Box(box.x + mm, box.y, box.w - 2 * mm, box.h)


def _issued(record: dict) -> str:
    moment = dt.datetime.fromisoformat(record["issued_at"])
    return moment.strftime("%Y-%m-%d %H:%M ") + (moment.tzname() or moment.strftime("%z"))


def _who(record: dict) -> str:
    return f"Run {record['run']}" if record.get("run") else f"Spare · reserved run number {record['reserved']}"


def _draw(page: _Page, record: dict, number: int, payload: str, matrix) -> None:
    layout, pages = page.layout, record["pages"]
    metric = layout.units == "metric"
    for box in layout.fiducials:
        page.rect(box, fill=True)
    page.rect(layout.fiducial_hole, fill=True, gray=1.0)
    page.qr(layout.qr, matrix)
    page.text(layout.qr_text, f"{record['serial']} · p {number}/{pages}", size=7.5, bold=True, align="center")
    head = layout.header_box
    page.text(head("title"), layout.form_name, size=15, bold=True)
    page.text(head("form"), f"Form {layout.form} · Rev {layout.rev} · Layout {layout.version}", size=8.5)
    page.text(head("run"), _who(record), size=13, bold=True)
    page.text(head("packet"), f"Packet {record['serial']} · Page {number} of {pages}", size=13, bold=True)
    page.text(head("units"), "Units: METRIC — °C, mm" if metric else "Units: IMPERIAL — °F, in",
              size=10, bold=True)

    page.rect(layout.setup, gray=_FAINT, line=0.5)
    if record.get("run"):
        page.text(layout.setup_title, "Planned setup — pre-printed from the run archive when the packet was "
                  "issued; not shown = not recorded", size=7, bold=True)
        items = list(record.get("setup") or [])
        if not items:
            page.text(layout.setup_lines[0], "No setup was recorded for this run when the packet was issued.", size=7.5)
        if len(items) > len(layout.setup_slots):
            hidden = len(items) - len(layout.setup_slots) + 1
            items = items[:len(layout.setup_slots) - 1] + [["", f"+{hidden} more in Run Logs"]]
        for box, (label, value) in zip(layout.setup_slots, items):
            page.text(box, f"{label}: {value}" if label else value, size=7.5)
    else:
        page.text(layout.setup_title, "Spare packet", size=7, bold=True)
        for box, line in zip(layout.setup_lines, (
                f"Reserved run number {record['reserved']}. Its first upload binds this packet to exactly one "
                "run, permanently.",
                "Run it was used for (write it): ______________________________________",
                "No setup is pre-printed on a spare. Record the setup in Run Logs.")):
            page.text(box, line, size=7.5)
    page.text(layout.instructions,
              "One digit per box; right-align whole numbers. Temperatures in "
              + ("°C, lengths in mm" if metric else "°F, lengths in inches")
              + " (decimal point printed). +20/+40/+60 s = seconds after arrival at park. Blank = not measured.",
              size=7)

    page.rect(layout.table_header, gray=_FAINT, line=0.3)
    for column in layout.columns:
        page.text(column.box, column.label, size=7, bold=True, align="center", top=column.box.h * 0.32)
        if column.unit:
            page.text(column.box, column.unit, size=7, align="center", top=column.box.h * 0.72)

    rows = record["rows"]
    first = (number - 1) * layout.rows_per_page
    for row in layout.rows:
        index = first + row.slot
        if index >= len(rows):
            band = row.band
            last = layout.rows[-1].band
            page.text(spec.Box(band.x + 2, band.y, band.w - 4, band.h),
                      "No more rows in this packet — do not write below this line.", size=8, gray=_FAINT)
            page.line(band.x, band.bottom, last.right, last.bottom, gray=_FAINT, width=0.8)
            break
        layer, pass_number = rows[index]
        for box, value in ((row.layer, layer), (row.pass_, pass_number)):
            page.rect(box, gray=_GRID, line=0.4)
            page.text(box, str(value), size=11, bold=True, align="center")
        for comb in row.combs:
            for box in comb.boxes:
                page.rect(box, gray=_GRID, line=0.4)
            page.rect(comb.outline, gray=_GRID, line=0.8)
            if comb.decimal_point is not None:
                x, y = comb.decimal_point
                page.c.setFillGray(0)
                page.c.circle(x * _PT, page._y(y), spec.DECIMAL_DOT_R_MM * _PT, stroke=0, fill=1)
        page.rect(row.initials, gray=_GRID, line=0.8)

    page.rect(layout.notes, gray=_FAINT, line=0.5)
    page.text(_inset(layout.notes), "Notes for this page (layer, what happened)", size=7, bold=True, top=2.2,
              gray=0.25)
    for _, label, box in layout.signoff:
        page.rect(box, gray=_FAINT, line=0.5)
        page.text(_inset(box), label, size=7, bold=True, top=2.2, gray=0.25)
    footer = layout.footer
    page.text(footer, f"{layout.form} rev {layout.rev} · layout {layout.version} · Packet {record['serial']}"
              f" · Page {number} of {pages} · {_who(record)}", size=6.5, align="center", top=footer.h * 0.3)
    page.text(footer, f"Generated {_issued(record)} by {record['issued_by']} · Print landscape at actual size "
              "(100%), never fit-to-page · Use these pages for this packet only", size=6.5, align="center",
              top=footer.h * 0.72)


def _draw_weld_log(page: _Page, record: dict, number: int, payload: str, matrix) -> None:
    layout, pages = page.layout, record["pages"]
    metric = layout.units == "metric"
    roman, bold, italic = "Times-Roman", "Times-Bold", "Times-Italic"

    for box in layout.fiducials:
        page.rect(box, fill=True)
    page.rect(layout.fiducial_hole, fill=True, gray=1.0)
    page.qr(layout.qr, matrix)
    page.text(layout.qr_text, f"{record['serial']} · p {number}/{pages}", size=7.5, align="center", font=bold)

    title = spec.Box(0, layout.title.y, layout.page.w, layout.title.h)
    page.text(title, layout.form_name, size=20, align="center", font=roman)
    if layout.logo is not None:
        from reportlab.lib.utils import ImageReader


        box = layout.logo
        page.c.drawImage(ImageReader(io.BytesIO(branding.png(branding.LOGO_PRINT))),
                         box.x * _PT, page._y(box.bottom),
                         box.w * _PT, box.h * _PT, mask="auto")
    if layout.test_banner is not None and record.get("test_job") is True:
        page.rect(layout.test_banner, line=1.6)
        page.text(layout.test_banner, "TEST JOB", size=15, align="center", font=bold)
    for _, label, box in layout.name_line:
        page.text(box, label, size=11, font=roman)
        start = box.x + page.width_of(_plain(label), roman, 11) / _PT + 1.5
        page.line(start, box.bottom - 1.5, box.right - 3.0, box.bottom - 1.5, gray=0.65, width=0.4)

    units = "METRIC (°C, mm)" if metric else "IMPERIAL (°F, in)"
    identity = _who(record)
    page.text(layout.id_line,
              f"{identity} · Packet {record['serial']} · Page {number} of {pages} · Units: {units}",
              size=8.5, font=bold)
    if layout.version >= 4:
        page.text(layout.form_line,
                  f"Form {layout.form} · Rev {layout.rev} · Layout {layout.version} · Generated "
                  f"{_issued(record)} by {branding.NAME} for {record['issued_by']} · Print portrait at actual "
                  "size (100%), never fit-to-page", size=6.5, gray=0.3, font=roman)
    else:
        page.text(layout.form_line,
                  f"Form {layout.form} · Rev {layout.rev} · Layout {layout.version} · Generated {_issued(record)} by "
                  f"{record['issued_by']} · Print portrait at actual size (100%), never fit-to-page",
                  size=6.5, gray=0.3, font=roman)

    for box, heading in ((layout.general_heading, "GENERAL DATA"), (layout.weave_heading, "WEAVE DATA"),
                         (layout.layer_heading, "LAYER DATA"), (layout.cooling_heading, "COOLING DATA")):
        page.text(box, heading, size=11, font=roman)

    general = record.get("general") or {}
    for cell in (*layout.general, *layout.weave):
        box = cell.box
        page.rect(box, line=0.75)
        label = f"{cell.label} ({cell.unit}):" if cell.unit else f"{cell.label}:"
        label_box = spec.Box(box.x + 1.2, box.y + 0.2, box.w - 2.4, 4.0)
        page.text(label_box, label, size=8.5, top=2.2, font=roman)
        if cell.options:
            option_top = box.y + 4.6
            option_h = box.bottom - 0.5 - option_top
            for index, option in enumerate(cell.options):
                option_box = spec.Box(box.x + index * box.w / len(cell.options), option_top,
                                      box.w / len(cell.options), option_h)
                page.text(option_box, option, size=9.5, align="center", font=roman)
                if cell.key == "weave" and general.get("weave") == option:
                    width = page.width_of(option, roman, 9.5) / _PT + 3.0
                    circle = spec.Box(option_box.center[0] - width / 2, option_box.y + 0.2, width,
                                      option_box.h - 0.4)
                    page.ellipse(circle, line=0.8)
        elif cell.key in general:
            value_box = spec.Box(box.x + 4.0, box.y + 4.1, box.w - 8.0, box.h - 4.8)
            page.text(value_box, general[cell.key], size=10.5, font=bold)

    for columns in (layout.layer_columns, layout.cooling_columns):
        for column in columns:
            page.rect(column.box, line=0.75)
            label = column.label if not column.unit else f"{column.label} ({column.unit})"
            page.text(_inset(column.box, 0.7), label, size=9, align="center", font=roman)

    rows = record["rows"]
    first = (number - 1) * layout.rows_per_page
    used = min(layout.rows_per_page, len(rows) - first)
    layer_counts = {}
    mark_columns = {column.name: column for column in layout.cooling_columns}
    for layer, _ in rows:
        layer_counts[layer] = layer_counts.get(layer, 0) + 1
    for row in layout.rows[:used]:
        layer, pass_number = rows[first + row.slot]
        layer_text = f"{layer} p{pass_number}" if layer_counts[layer] > 1 else str(layer)
        combs = {comb.field: comb for comb in row.combs}
        marks = {mark.field: mark for mark in row.marks}
        for segment in row.segments:
            page.rect(segment.layer, line=0.75)
            page.text(segment.layer, layer_text, size=10, align="center", font=bold)
            for field in segment.fields:
                comb = combs[field]
                page.rect(comb.outline, line=0.75)
                for box in comb.boxes[1:]:
                    page.line(box.x, box.y, box.x, box.bottom, gray=0.75, width=0.4)
                if comb.decimal_point is not None:
                    x, y = comb.decimal_point
                    page.c.setFillGray(0)
                    page.c.circle(x * _PT, page._y(y), spec.DECIMAL_DOT_R_MM * _PT, stroke=0, fill=1)
            for field in segment.marks:
                column = mark_columns[field]
                page.rect(spec.Box(column.box.x, segment.band.y, column.box.w, segment.band.h), line=0.75)
                page.rect(marks[field].box, line=0.75)

    table_specs = ((layout.layer_columns, 0), (layout.cooling_columns, 1))
    for columns, segment_index in table_specs:
        first_box, last_box = columns[0].box, columns[-1].box
        last_band = layout.rows[used - 1].segments[segment_index].band
        page.rect(spec.Box(first_box.x, first_box.y, last_box.right - first_box.x,
                           last_band.bottom - first_box.y), line=1.0)
        if used < layout.rows_per_page:
            band = layout.rows[used].segments[segment_index].band
            page.line(band.x, band.y, band.right, band.y, gray=0.65, width=0.4)
            page.text(spec.Box(band.x + 2, band.y, band.w - 4, band.h),
                      "No more rows in this packet — do not write below this line.", size=8, gray=0.5,
                      font=italic)

    temperature, length = (("°C", "mm") if metric else ("°F", "inches"))
    if layout.version >= 3:
        instructions = ("TEST JOB: the arm parks after each weld and pauses for the readings. "
                        if record.get("test_job") is True else "")
        instructions += (
            "One digit per box; right-align whole numbers; the decimal point is printed. Blank = not measured. "
            "Temp = interpass temperature just before the layer. Time = arc-on time for the layer (s). "
            "Cooling readings are timed from ARC OFF: End of weld, then +10, +30 and +60 s. "
            "Held: mark the box if the interpass temperature was maintained for this layer. If you held the robot "
            "(HOLD or E-stop) to take readings, say so in Notes. "
            f"Temperatures in {temperature}, lengths in {length}. "
            "Only the LAYER and COOLING tables are read by the scanner."
        )
    else:
        instructions = (
            "One digit per box; right-align whole numbers; the decimal point is printed. Blank = not measured. "
            "Temp = interpass temperature just before the layer. Time = arc-on time for the layer (s). "
            "+20/+40/+60 s = temperature that many seconds after arrival at park. "
            f"Temperatures in {temperature}, lengths in {length}. "
            "Only the LAYER and COOLING tables are read by the scanner."
        )
    if record.get("reserved"):
        instructions += (f" Spare: reserved run number {record['reserved']}; its first upload binds this packet "
                         "to exactly one run, permanently.")
    instruction_box = spec.Box(layout.instructions.x + 0.8, layout.instructions.y + 0.5,
                               layout.instructions.w - 1.6, layout.instructions.h - 1.0)
    page.wrapped(instruction_box, instructions, size=7.5, font=roman)

    page.rect(layout.notes, line=0.5)
    page.text(spec.Box(layout.notes.x + 1.2, layout.notes.y, layout.notes.w - 2.4, 4.0), "Notes", size=8.5,
              top=2.2, font=roman)
    footer = layout.footer
    if layout.version >= 3:
        for top, line in ((0.2, f"{layout.form} rev {layout.rev} · layout {layout.version} · Packet "
                                f"{record['serial']} · Page {number} of {pages}"),
                          (0.5, identity), (0.8, "Use these pages for this packet only")):
            page.text(footer, line, size=6, align="center", top=footer.h * top, font=roman)
    else:
        page.text(footer, f"{layout.form} rev {layout.rev} · layout {layout.version} · Packet {record['serial']} · "
                  f"Page {number} of {pages}", size=6, align="center", top=footer.h * 0.3, font=roman)
        page.text(footer, f"{identity} · Use these pages for this packet only", size=6, align="center",
                  top=footer.h * 0.72, font=roman)


def render(record: dict, payloads: list[str]) -> bytes:

    canvas_module, width_of, segno = _modules()
    layout = spec.layout(record["units"], record["layout"])
    if len(payloads) != record["pages"]:
        raise ValueError("one QR payload per page is required")
    buffer = io.BytesIO()

    canvas = canvas_module.Canvas(buffer, pagesize=(layout.page.w * _PT, layout.page.h * _PT),
                                  invariant=1, pageCompression=1)
    canvas.setTitle(f"{layout.form} {record['serial']}")
    canvas.setAuthor(branding.NAME if layout.version >= 4 else "WAAM workbench")
    canvas.setSubject(layout.form_name)
    canvas.setCreator("waam-pipeline run_packet_pdf")
    page = _Page(canvas, width_of, layout)
    for number, payload in enumerate(payloads, 1):
        symbol = segno.make_qr(payload, error="q", mode="alphanumeric", version=spec.QR_VERSION,
                               boost_error=False)
        if layout.version == 1:
            _draw(page, record, number, payload, symbol.matrix)
        else:
            _draw_weld_log(page, record, number, payload, symbol.matrix)
        canvas.showPage()
    canvas.save()
    return buffer.getvalue()
