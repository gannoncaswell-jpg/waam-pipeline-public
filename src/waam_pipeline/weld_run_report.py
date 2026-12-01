from __future__ import annotations

import copy
import datetime as dt
import html
import io
import math
from typing import Any, Sequence

from . import run_presentation, touch_sense_pdf
from . import touch_sense_report
from . import weld_data_log as wdl

__all__ = ["render", "RendererUnavailable"]


MAX_IMAGES = 80
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_TOTAL_IMAGE_PIXELS = 80_000_000
MAX_SAMPLES_PLOTTED = 5000


class RendererUnavailable(RuntimeError):
    pass


def _ensure_dependencies():
    try:
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        from PIL import Image as PILImage, UnidentifiedImageError
        import reportlab
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.pdfgen import canvas
        from reportlab.platypus import (
            HRFlowable,
            Image,
            KeepTogether,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
    except ImportError as exc:
        raise RendererUnavailable(
            "PDF report rendering requires 'reportlab>=4.0', 'matplotlib>=3.7', and 'Pillow>=10.0'."
        ) from exc
    return {
        "reportlab": reportlab,
        "colors": colors,
        "letter": letter,
        "ParagraphStyle": ParagraphStyle,
        "getSampleStyleSheet": getSampleStyleSheet,
        "inch": inch,
        "canvas": canvas,
        "SimpleDocTemplate": SimpleDocTemplate,
        "Paragraph": Paragraph,
        "Spacer": Spacer,
        "Table": Table,
        "TableStyle": TableStyle,
        "KeepTogether": KeepTogether,
        "HRFlowable": HRFlowable,
        "Image": Image,
        "Figure": Figure,
        "FigureCanvasAgg": FigureCanvasAgg,
        "PILImage": PILImage,
        "UnidentifiedImageError": UnidentifiedImageError,
    }


class _NumberedCanvas:


    def __init__(self, run_id: str, title: str, reading_tables: bytes | None = None):
        self.run_id = run_id
        self.title = title
        self.reading_tables = reading_tables

    def __call__(self, *args, **kwargs):
        deps = _ensure_dependencies()
        canvas_cls = deps["canvas"].Canvas
        run_id = self.run_id
        title = self.title
        reading_tables = self.reading_tables

        class NumberedCanvasImpl(canvas_cls):
            def __init__(self, *c_args, **c_kwargs):

                c_kwargs["invariant"] = 1
                c_kwargs["pageCompression"] = 1
                super().__init__(*c_args, **c_kwargs)
                self._saved_page_states = []

            def showPage(self):
                self._saved_page_states.append(dict(self.__dict__))
                self._startPage()

            def save(self):
                num_pages = len(self._saved_page_states)
                for state in self._saved_page_states:
                    self.__dict__.update(state)
                    self.draw_page_decorations(num_pages)
                    super().showPage()
                if reading_tables is not None:
                    from reportlab.pdfbase import pdfdoc

                    filename = pdfdoc.PDFString("reading-tables.zip")
                    stream = pdfdoc.PDFStream(pdfdoc.PDFDictionary({"Type": pdfdoc.PDFName("EmbeddedFile")}),
                                              reading_tables)
                    spec = pdfdoc.PDFDictionary({"Type": pdfdoc.PDFName("Filespec"), "F": filename,
                                                 "EF": pdfdoc.PDFDictionary({"F": self._doc.Reference(stream)})})
                    entries = pdfdoc.PDFArray([filename, self._doc.Reference(spec)])
                    self._doc.Catalog.Names = pdfdoc.PDFDictionary({"EmbeddedFiles": pdfdoc.PDFDictionary({"Names": entries})})
                super().save()

            def draw_page_decorations(self, page_count: int):
                self.saveState()
                self.setFont("Helvetica", 8)
                self.setStrokeColor(deps["colors"].HexColor("#CCCCCC"))
                self.setFillColor(deps["colors"].HexColor("#555555"))
                self.setLineWidth(0.5)


                if self._pageNumber > 1:
                    self.drawString(36, 762, f"{title} - Run {run_id}")
                    page_str = f"Page {self._pageNumber} of {page_count}"
                    self.drawRightString(576, 762, page_str)
                    self.line(36, 756, 576, 756)


                self.line(36, 36, 576, 36)
                self.drawString(36, 26, f"Fred WAAM Run Report - {run_id}")
                page_str = f"Page {self._pageNumber} of {page_count}"
                self.drawRightString(576, 26, page_str)
                self.restoreState()

        return NumberedCanvasImpl(*args, **kwargs)


def _escape(val: Any) -> str:


    if val is None:
        return ""
    text = str(val).strip()
    return html.escape(text, quote=True)


def _parse_sample_time(s: dict) -> float | None:

    if "_at" in s and isinstance(s["_at"], dt.datetime):
        return s["_at"].timestamp()
    if "_at" in s and s["_at"] is not None:
        mom = wdl._moment(s["_at"])
        if mom is not None:
            return mom.timestamp()
    if "time" in s and s["time"]:
        mom = wdl._moment(s["time"])
        if mom is not None:
            return mom.timestamp()
        if wdl._finite(s["time"]):
            return float(s["time"])
    if "t" in s and wdl._finite(s["t"]):
        return float(s["t"])
    return None


def _prepare_arc_plot_data(samples: list[dict], layers: list[dict]) -> dict | None:


    has_layer_means = any(
        isinstance(l.get("arc"), dict) and (wdl._finite(l["arc"].get("amps")) or wdl._finite(l["arc"].get("volts")))
        for l in layers
    )


    total_raw = len(samples)
    omitted_no_time = 0
    parsed_samples = []

    for s in samples:
        if not isinstance(s, dict):
            continue
        t_sec = _parse_sample_time(s)
        if t_sec is None:
            omitted_no_time += 1
            continue

        has_a = wdl._finite(s.get("fb_amps"))
        has_v = wdl._finite(s.get("fb_volts"))
        parsed_samples.append({
            "t_sec": t_sec,
            "layer": s.get("layer"),
            "job": s.get("job"),
            "source": s.get("source"),
            "fb_amps": float(s["fb_amps"]) if has_a else float("nan"),
            "fb_volts": float(s["fb_volts"]) if has_v else float("nan"),
            "both_missing": not (has_a or has_v),
        })

    if not parsed_samples and not has_layer_means:
        return None


    segments: list[list[dict]] = []
    current_segment: list[dict] = []

    for p in parsed_samples:
        if p["both_missing"]:
            if current_segment:
                segments.append(current_segment)
                current_segment = []
            continue

        if not current_segment:
            current_segment.append(p)
            continue

        last = current_segment[-1]
        dt = p["t_sec"] - last["t_sec"]

        if (
            dt <= 0.0
            or dt > 0.5
            or p["layer"] != last["layer"]
            or p["job"] != last["job"]
            or p["source"] != last["source"]
        ):
            segments.append(current_segment)
            current_segment = [p]
        else:
            current_segment.append(p)

    if current_segment:
        segments.append(current_segment)


    total_valid_points = sum(len(seg) for seg in segments)
    is_sampled = False
    plotted_samples = []

    if total_valid_points > MAX_SAMPLES_PLOTTED:
        is_sampled = True
        step = math.ceil(total_valid_points / MAX_SAMPLES_PLOTTED)
        for seg in segments:
            if len(seg) <= 2:

                plotted_samples.append(seg)
            else:

                downsampled = seg[::step]
                if seg[-1] is not downsampled[-1]:
                    downsampled.append(seg[-1])
                plotted_samples.append(downsampled)
    else:
        plotted_samples = segments


    limited_segments = []
    remaining = MAX_SAMPLES_PLOTTED
    for segment in plotted_samples:
        if remaining <= 0:
            is_sampled = True
            break
        chosen = segment[:remaining]
        limited_segments.append(chosen)
        remaining -= len(chosen)
        if len(chosen) != len(segment):
            is_sampled = True
    plotted_samples = limited_segments
    plotted_count = sum(len(seg) for seg in plotted_samples)
    omitted_count = (total_raw - plotted_count) if total_raw >= plotted_count else 0


    valid_times = [p["t_sec"] for seg in plotted_samples for p in seg]
    t0 = min(valid_times) if valid_times else 0.0

    x_vals: list[float] = []
    y_amps: list[float] = []
    y_volts: list[float] = []

    for seg_idx, seg in enumerate(plotted_samples):
        if seg_idx > 0 and x_vals:

            break_x = x_vals[-1] + 1e-4
            x_vals.append(break_x)
            y_amps.append(float("nan"))
            y_volts.append(float("nan"))

        for p in seg:
            x_vals.append(p["t_sec"] - t0)
            y_amps.append(p["fb_amps"])
            y_volts.append(p["fb_volts"])


    layer_means = []
    for l in layers:
        arc = l.get("arc")
        lbl = l.get("label")
        if lbl is None:
            lbl = str(l.get("layer")) if l.get("layer") is not None else "-"
        amps = None
        volts = None
        if isinstance(arc, dict):
            if wdl._finite(arc.get("amps")):
                amps = float(arc["amps"])
            if wdl._finite(arc.get("volts")):
                volts = float(arc["volts"])
        layer_means.append({
            "layer": l.get("layer"),
            "label": str(lbl),
            "amps": amps,
            "volts": volts,
        })

    return {
        "x_vals": x_vals,
        "y_amps": y_amps,
        "y_volts": y_volts,
        "layer_means": layer_means,
        "is_sampled": is_sampled,
        "original_count": total_raw,
        "plotted_count": plotted_count,
        "omitted_count": omitted_count,
        "omitted_no_time": omitted_no_time,
        "has_timestamps": bool(valid_times),
    }


def _make_arc_monitor_plot(samples: list[dict], layers: list[dict], deps: dict) -> bytes | None:

    plot_data = _prepare_arc_plot_data(samples, layers)
    if not plot_data:
        return None

    Figure = deps["Figure"]
    FigureCanvasAgg = deps["FigureCanvasAgg"]

    has_samples = bool(plot_data["x_vals"])
    has_layer_means = any(
        m["amps"] is not None or m["volts"] is not None for m in plot_data["layer_means"]
    )

    if has_samples and has_layer_means:
        fig = Figure(figsize=(7.5, 4.4), dpi=150)
        ax1 = fig.add_subplot(211)
        ax_lm = fig.add_subplot(212)
    else:
        fig = Figure(figsize=(7.5, 2.6), dpi=150)
        ax1 = fig.add_subplot(111) if has_samples else None
        ax_lm = fig.add_subplot(111) if not has_samples else None

    canvas_agg = FigureCanvasAgg(fig)

    if has_samples and ax1 is not None:
        x_vals = plot_data["x_vals"]
        y_amps = plot_data["y_amps"]
        y_volts = plot_data["y_volts"]

        ax1.plot(x_vals, y_amps, linestyle="None", marker=".", markersize=1.5, color="#1B365D", linewidth=0.8, alpha=0.85, label="Feedback Current (A)")
        ax1.set_ylabel("Current (A)", color="#1B365D", fontsize=8)
        ax1.tick_params(axis="y", labelcolor="#1B365D", labelsize=7)
        x_label = "Elapsed Time (s)" if plot_data["has_timestamps"] else "Sample Index"
        ax1.set_xlabel(x_label, fontsize=8)
        ax1.tick_params(axis="x", labelsize=7)
        ax1.grid(True, linestyle=":", alpha=0.5)

        ax2 = ax1.twinx()
        ax2.plot(x_vals, y_volts, linestyle="None", marker=".", markersize=1.5, color="#D9534F", linewidth=0.8, alpha=0.85, label="Feedback Voltage (V)")
        ax2.set_ylabel("Voltage (V)", color="#D9534F", fontsize=8)
        ax2.tick_params(axis="y", labelcolor="#D9534F", labelsize=7)

        lines1, labels1 = ax1.get_legend_handles_labels()
        lines2, labels2 = ax2.get_legend_handles_labels()
        ax1.legend(lines1 + lines2, labels1 + labels2, loc="upper right", fontsize=7, framealpha=0.9)
        title_extra = " (Sampled)" if plot_data["is_sampled"] else ""
        ax1.set_title(f"Arc Feedback Traces{title_extra}", fontsize=8.5, fontweight="bold", pad=4)

    if has_layer_means and ax_lm is not None:
        lm = plot_data["layer_means"]
        x_indices = list(range(len(lm)))
        labels = [m["label"] for m in lm]
        mean_amps = [m["amps"] if m["amps"] is not None else float("nan") for m in lm]
        mean_volts = [m["volts"] if m["volts"] is not None else float("nan") for m in lm]


        ax_lm.plot(x_indices, mean_amps, marker="o", markersize=7, fillstyle="none", linestyle="None",
                   color="#1B365D", linewidth=1.0, label="Mean Current (A)")
        ax_lm.set_ylabel("Current (A)", color="#1B365D", fontsize=8)
        ax_lm.tick_params(axis="y", labelcolor="#1B365D", labelsize=7)
        ax_lm.set_xlabel("Layer / Pass", fontsize=8)
        ax_lm.set_xticks(x_indices)
        ax_lm.set_xticklabels(labels, fontsize=7)
        ax_lm.tick_params(axis="x", labelsize=7)
        ax_lm.grid(True, linestyle=":", alpha=0.5)

        ax_lm2 = ax_lm.twinx()
        ax_lm2.plot(x_indices, mean_volts, marker="s", markersize=4, linestyle="None", color="#D9534F", linewidth=1.0, label="Mean Voltage (V)")
        ax_lm2.set_ylabel("Voltage (V)", color="#D9534F", fontsize=8)
        ax_lm2.tick_params(axis="y", labelcolor="#D9534F", labelsize=7)

        lines1, labels1 = ax_lm.get_legend_handles_labels()
        lines2, labels2 = ax_lm2.get_legend_handles_labels()
        ax_lm.legend(lines1 + lines2, labels1 + labels2, loc="upper right", fontsize=7, framealpha=0.9)
        ax_lm.set_title("Per-Layer Steady-Arc Means", fontsize=8.5, fontweight="bold", pad=4)

    fig.suptitle("Arc Monitoring Feedback", fontsize=9, fontweight="bold", y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.96])

    buf = io.BytesIO()
    canvas_agg.print_png(buf)
    fig.clf()
    return buf.getvalue()


_CHART_PAUSE = {"temp_before": "READ TEMP 1", "temp_after": "READ TEMP 2"}
_CHART_HOLD = {"temp_before": "Hold entry (WAIT B060)", "temp_after": "Hold exit (WAIT B060)"}


def _chart_label(key: str, reading) -> str:
    return _CHART_HOLD[key] if isinstance(reading, dict) and reading.get("hold") else _CHART_PAUSE[key]


def _prepare_temp_chart_data(layers: list[dict], u: dict) -> dict | None:


    if not layers:
        return None

    layer_entries = []
    has_any_temp = False

    for idx, l in enumerate(layers):
        lbl = l.get("label")
        if lbl is None:
            lbl = str(l.get("layer")) if l.get("layer") is not None else f"L{idx}"
        else:
            lbl = str(lbl)

        readings = []


        t_before = (l.get("temp_before") or {}).get("value_c")
        if wdl._finite(t_before):
            val = wdl._f(t_before) if u["imperial"] else float(t_before)
            readings.append((_chart_label("temp_before", l.get("temp_before")), val,
                             (l.get("temp_before") or {}).get("basis") == "estimate"))
            has_any_temp = True


        cooling = l.get("cooling") or {}
        for mark in ("0", "10", "30", "60"):
            val_c = (cooling.get(mark) or {}).get("value_c")
            if wdl._finite(val_c):
                val = wdl._f(val_c) if u["imperial"] else float(val_c)
                readings.append((f"+{mark}s cooling", val, bool((cooling.get(mark) or {}).get("estimate"))))
                has_any_temp = True


        t_after = (l.get("temp_after") or {}).get("value_c")
        if wdl._finite(t_after):
            val = wdl._f(t_after) if u["imperial"] else float(t_after)
            readings.append((_chart_label("temp_after", l.get("temp_after")), val,
                             (l.get("temp_after") or {}).get("basis") == "estimate"))
            has_any_temp = True

        layer_entries.append({"layer": l.get("layer"), "label": lbl, "readings": readings})

    if not has_any_temp:
        return None

    return {"layer_entries": layer_entries, "units": "°F" if u["imperial"] else "°C"}


def _make_temp_chart(layers: list[dict], u: dict, deps: dict) -> bytes | None:


    chart_data = _prepare_temp_chart_data(layers, u)
    if not chart_data:
        return None

    Figure = deps["Figure"]
    FigureCanvasAgg = deps["FigureCanvasAgg"]

    fig = Figure(figsize=(7.5, 2.8), dpi=150)
    canvas_agg = FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    colors_map = {
        "READ TEMP 1": "#2B547E",
        "+0s cooling": "#4682B4",
        "+10s cooling": "#6495ED",
        "+30s cooling": "#87CEEB",
        "+60s cooling": "#B0C4DE",
        "READ TEMP 2": "#FF8C00",
        "Hold entry (WAIT B060)": "#7B3F9E",
        "Hold exit (WAIT B060)": "#2E8B57",
    }

    layer_entries = chart_data["layer_entries"]
    x_labels = [entry["label"] for entry in layer_entries]
    x_indices = list(range(len(layer_entries)))

    plotted_categories = set()
    has_estimates = False

    for x_idx, entry in enumerate(layer_entries):
        for cat, val, is_est in entry["readings"]:
            color = colors_map.get(cat, "#333333")
            marker = "s" if is_est else "o"
            if is_est:
                has_estimates = True
            legend_lbl = cat if cat not in plotted_categories else None
            ax.scatter(x_idx, val, color=color, s=30, marker=marker, label=legend_lbl, zorder=3)
            plotted_categories.add(cat)


    if has_estimates:
        ax.scatter([], [], color="#555555", marker="o", s=30, label="Measured (circle)")
        ax.scatter([], [], color="#555555", marker="s", s=30, label="Estimate (square)")

    ax.set_xticks(x_indices)
    ax.set_xticklabels(x_labels, fontsize=7)
    ax.set_xlabel("Layer / Pass", fontsize=8)
    temp_unit = chart_data["units"]
    ax.set_ylabel(f"Temperature ({temp_unit})", fontsize=8)
    ax.tick_params(axis="both", labelsize=7)
    ax.grid(True, linestyle=":", alpha=0.5)
    ax.legend(loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=6.5)
    ax.set_title("Recorded temperatures", fontsize=9, fontweight="bold", pad=6)
    fig.tight_layout()

    buf = io.BytesIO()
    canvas_agg.print_png(buf)
    fig.clf()
    return buf.getvalue()


def _format_cell_str(val: Any) -> str:

    if val is None or val == "":
        return "-"
    return _escape(val)


def render(
    record: dict,
    figures: dict,
    *,
    units: str = "metric",
    images: Sequence[dict] = (),
    reading_tables: bytes | None = None,
) -> bytes:


    deps = _ensure_dependencies()


    record = copy.deepcopy(record)
    figures = copy.deepcopy(figures)

    u = wdl._units(units)
    run_id = str(record.get("run") or figures.get("general", {}).get("run") or "UNSPECIFIED").strip()
    part_name = str(record.get("part") or "").strip()
    operator = run_presentation.owner(record)
    started_at = str(record.get("started_at") or "").strip()
    status = str(record.get("status") or "").strip()
    zone = str(figures.get("zone") or wdl.DEFAULT_ZONE).strip()


    styles = deps["getSampleStyleSheet"]()
    c_navy = deps["colors"].HexColor("#1B365D")
    c_slate = deps["colors"].HexColor("#4A5568")
    c_light_bg = deps["colors"].HexColor("#F7FAFC")
    c_border = deps["colors"].HexColor("#CBD5E0")

    style_title = deps["ParagraphStyle"](
        "ReportTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=14,
        leading=17,
        textColor=c_navy,
    )
    style_subtitle = deps["ParagraphStyle"](
        "ReportSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11.5,
        textColor=c_slate,
    )
    style_h2 = deps["ParagraphStyle"](
        "ReportH2",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=13,
        textColor=c_navy,
        spaceBefore=8,
        spaceAfter=4,
    )
    style_chart_h2 = deps["ParagraphStyle"](
        "ReportChartH2",
        parent=style_h2,
        keepWithNext=True,
    )
    style_cell = deps["ParagraphStyle"](
        "ReportCell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        textColor=deps["colors"].black,
    )
    style_cell_center = deps["ParagraphStyle"](
        "ReportCellCenter",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        textColor=deps["colors"].black,
        alignment=1,
    )
    style_cell_bold = deps["ParagraphStyle"](
        "ReportCellBold",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=10,
        textColor=deps["colors"].black,
        alignment=1,
    )
    style_cell_header = deps["ParagraphStyle"](
        "ReportCellHeader",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=10,
        textColor=deps["colors"].white,
        alignment=1,
    )
    style_note = deps["ParagraphStyle"](
        "ReportNote",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=10.5,
        textColor=c_slate,
    )
    style_caption = deps["ParagraphStyle"](
        "ReportCaption",
        parent=styles["Normal"],
        fontName="Helvetica-Oblique",
        fontSize=8,
        leading=10,
        textColor=c_slate,
        alignment=1,
    )

    story = []


    story.append(deps["Paragraph"](f"WAAM Weld Run Report - {_escape(run_id)}", style_title))
    status_str = f"Status: {_escape(status.upper())}" if status else "Status: UNSPECIFIED"
    time_str = f"Started: {_escape(wdl._local(started_at, zone))} ({_escape(zone)})" if started_at else "Started: Not recorded"
    part_str = f"Part: {_escape(part_name)}" if part_name else "Part: Not specified"
    op_str = f"Operator: {_escape(operator)}" if operator else "Operator: Not specified"
    story.append(deps["Paragraph"](f"{part_str}  |  {status_str}  |  {op_str}  |  {time_str}", style_subtitle))
    provenance = wdl.source_text(figures)
    if provenance:
        story.append(deps["Paragraph"](_escape(provenance), style_note))
    if reading_tables is not None:
        story.append(deps["Paragraph"]("Attached reading-tables.zip contains the selected recorder samples and filed readings.", style_note))
    story.append(deps["Spacer"](1, 4))
    story.append(deps["HRFlowable"](width="100%", thickness=1, color=c_navy, spaceBefore=0, spaceAfter=6))


    story.append(deps["Paragraph"]("Weld data - General process settings", style_h2))

    general = figures.get("general") or {}
    gen_rows_raw = wdl._general_rows(general, u) if general else []
    gen_table_data = [
        [
            deps["Paragraph"]("Parameter", style_cell_header),
            deps["Paragraph"]("Value", style_cell_header),
            deps["Paragraph"]("Evidence / Source Note", style_cell_header),
        ]
    ]


    condition_groups = {}
    for j in figures.get("jobs") or []:
        sidecar = j.get("sidecar")
        if isinstance(sidecar, dict):
            cond_files = sidecar.get("condition_files") or {}
            asf_map = cond_files.get("asf") or {}
            aef_map = cond_files.get("aef") or {}
            wev_map = cond_files.get("wev") or {}
            j_name = j.get("job_name") or j.get("name") or "job"
            parts = []
            if asf_map:
                parts.append("ASF# " + ", ".join(sorted(asf_map.keys())))
            if aef_map:
                parts.append("AEF# " + ", ".join(sorted(aef_map.keys())))
            if wev_map:
                parts.append("WEV# " + ", ".join(sorted(wev_map.keys())))
            if parts:
                condition_groups.setdefault(tuple(parts), set()).add(str(j_name))

    if gen_rows_raw:
        for r in gen_rows_raw:
            param = r[0]
            val = r[1] if r[1] != "" else "-"
            note = r[2] if len(r) > 2 else ""
            gen_table_data.append([
                deps["Paragraph"](_escape(param), style_cell_bold),
                deps["Paragraph"](_format_cell_str(val), style_cell),
                deps["Paragraph"](_escape(note), style_cell),
            ])
        for references, job_names in condition_groups.items():
            gen_table_data.append([
                deps["Paragraph"]("Controller condition files", style_cell_bold),
                deps["Paragraph"](_escape("; ".join(references)), style_cell),
                deps["Paragraph"](f"Used by {len(job_names)} filed job(s).", style_cell),
            ])
    else:
        gen_table_data.append([
            deps["Paragraph"]("General Data", style_cell_bold),
            deps["Paragraph"]("-", style_cell),
            deps["Paragraph"]("Not recorded or empty", style_cell),
        ])

    t_gen = deps["Table"](gen_table_data, colWidths=[130, 110, 300], repeatRows=1)
    t_gen.setStyle(deps["TableStyle"]([
        ("BACKGROUND", (0, 0), (-1, 0), c_navy),
        ("TEXTCOLOR", (0, 0), (-1, 0), deps["colors"].white),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.5, c_border),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [deps["colors"].white, c_light_bg]),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t_gen)
    story.append(deps["Spacer"](1, 8))


    layers = figures.get("layers") or []
    t_u = u["temp"]
    l_u = u["length"]


    story.append(deps["Paragraph"]("Weld data - Layer & process summary", style_h2))
    weld_table_data = [[
        deps["Paragraph"]("Layer", style_cell_header),
        deps["Paragraph"]("Cycle / Job", style_cell_header),
        deps["Paragraph"]("Amps<br/>(fb mean)", style_cell_header),
        deps["Paragraph"]("Volts<br/>(fb mean)", style_cell_header),
        deps["Paragraph"]("Arc Time<br/>(s)", style_cell_header),
        deps["Paragraph"](f"Width<br/>({l_u})", style_cell_header),
        deps["Paragraph"](f"Height<br/>({l_u})", style_cell_header),
        deps["Paragraph"]("Arc E.<br/>(J/mm)", style_cell_header),
        deps["Paragraph"]("Heat In.<br/>(J/mm)", style_cell_header),
    ]]

    if layers:
        for entry in layers:
            arc = entry.get("arc")
            typed = entry.get("typed") or {}
            amps = (arc or {}).get("amps") if "current_a" not in typed else typed["current_a"]
            volts = (arc or {}).get("volts") if "voltage_v" not in typed else typed["voltage_v"]
            seconds = (arc or {}).get("arc_s") if "arc_time_s" not in typed else typed["arc_time_s"]


            lbl_val = entry.get("label")
            if lbl_val is not None and str(lbl_val).strip():
                layer_lbl = str(lbl_val)
            elif entry.get("layer") is not None:
                layer_lbl = str(entry["layer"])
            else:
                layer_lbl = "-"

            if entry.get("cycle") is not None:
                job_str = f"C{entry['cycle']}" + (f" / {entry['job']}" if entry.get("job") else "")
            else:
                job_str = entry.get("job") or "-"
            competing = (figures.get("competing") or {}).get(entry.get("layer"), 0)
            if competing:
                job_str += f" ({competing} pass{'es' if competing != 1 else ''} awaiting attempt selection)"

            w_str = wdl._length(entry.get("width_mm"), u)
            h_str = wdl.height_text(entry, u)
            ae = wdl._text((arc or {}).get("arc_energy_j_mm"), 0)
            hi = wdl._text((arc or {}).get("heat_input_j_mm"), 0)

            weld_table_data.append([
                deps["Paragraph"](_escape(layer_lbl), style_cell_bold),
                deps["Paragraph"](_format_cell_str(job_str), style_cell_center),
                deps["Paragraph"](_format_cell_str(wdl._text(amps, 0)), style_cell_center),
                deps["Paragraph"](_format_cell_str(wdl._text(volts, 1)), style_cell_center),
                deps["Paragraph"](_format_cell_str(wdl._text(seconds, 0)), style_cell_center),
                deps["Paragraph"](_format_cell_str(w_str), style_cell_center),
                deps["Paragraph"](_format_cell_str(h_str), style_cell_center),
                deps["Paragraph"](_format_cell_str(ae), style_cell_center),
                deps["Paragraph"](_format_cell_str(hi), style_cell_center),
            ])
    else:
        weld_table_data.append([
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("No layer records", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
        ])

    t_weld = deps["Table"](
        weld_table_data,
        colWidths=[45, 95, 60, 60, 55, 55, 55, 55, 60],
        repeatRows=1,
    )
    t_weld.setStyle(deps["TableStyle"]([
        ("BACKGROUND", (0, 0), (-1, 0), c_navy),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, c_border),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [deps["colors"].white, c_light_bg]),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t_weld)
    story.append(deps["Spacer"](1, 8))


    story.append(deps["Paragraph"]("Temperature readings - Interpass & cooling marks", style_h2))
    held = any((entry.get(key) or {}).get("hold") for entry in layers or [] for key in ("temp_before", "temp_after"))
    temp_table_data = [[
        deps["Paragraph"]("Layer", style_cell_header),
        deps["Paragraph"](f"READ TEMP 1<br/>(T-before, {t_u})" if not held else
                          f"READ TEMP 1 or<br/>Stage 2 hold entry ({t_u})", style_cell_header),
        deps["Paragraph"](f"Cooling 0/10/30/60 s<br/>({t_u})", style_cell_header),
        deps["Paragraph"](f"READ TEMP 2<br/>(T-after, {t_u})" if not held else
                          f"READ TEMP 2 or<br/>Stage 2 hold exit ({t_u})", style_cell_header),
        deps["Paragraph"]("Delay after arc off<br/>(s)", style_cell_header),
        deps["Paragraph"]("Reading basis / note", style_cell_header),
    ]]

    if layers:
        for entry in layers:
            lbl_val = entry.get("label")
            if lbl_val is not None and str(lbl_val).strip():
                layer_lbl = str(lbl_val)
            elif entry.get("layer") is not None:
                layer_lbl = str(entry["layer"])
            else:
                layer_lbl = "-"

            before = entry.get("temp_before")
            t_before_val = wdl._temp((before or {}).get("value_c"), u)
            if before and before.get("basis") == "estimate":
                t_before_val += "*"

            after = entry.get("temp_after")
            t_after_val = wdl._temp((after or {}).get("value_c"), u)
            if after and after.get("basis") == "estimate":
                t_after_val += "*"

            cooling_vals = []
            for mark in wdl._COOLING_MARKS:
                c_item = (entry.get("cooling") or {}).get(mark) or {}
                c_temp = wdl._temp(c_item.get("value_c"), u)
                if c_temp:
                    cooling_vals.append(c_temp + ("*" if c_item.get("estimate") else ""))
                else:
                    cooling_vals.append("-")
            cooling_str = " / ".join(cooling_vals) if any(v != "-" for v in cooling_vals) else "-"

            s_after = wdl._text((after or {}).get("s_after_arc_off"), 1)
            basis_notes = []
            if before and (before.get("basis") or before.get("hold") or before.get("reason")):
                basis_notes.append(f"{'Hold entry' if before.get('hold') else 'T1'}: {wdl._basis_text(before)}")
            if after and (after.get("basis") or after.get("hold") or after.get("reason")):
                basis_notes.append(f"{'Hold exit' if after.get('hold') else 'T2'}: {wdl._basis_text(after)}")
            if not before and not after and figures.get("cycles"):
                basis_notes.append("No cycle camera slot on this layer")
            basis_str = "; ".join(basis_notes) if basis_notes else "-"

            temp_table_data.append([
                deps["Paragraph"](_escape(layer_lbl), style_cell_bold),
                deps["Paragraph"](_format_cell_str(t_before_val), style_cell_center),
                deps["Paragraph"](_format_cell_str(cooling_str), style_cell_center),
                deps["Paragraph"](_format_cell_str(t_after_val), style_cell_center),
                deps["Paragraph"](_format_cell_str(s_after), style_cell_center),
                deps["Paragraph"](_format_cell_str(basis_str), style_cell),
            ])
    else:
        temp_table_data.append([
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("No temperature records", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell_center),
            deps["Paragraph"]("-", style_cell),
        ])

    t_temp = deps["Table"](
        temp_table_data,
        colWidths=[45, 105, 120, 105, 65, 100],
        repeatRows=1,
    )
    t_temp.setStyle(deps["TableStyle"]([
        ("BACKGROUND", (0, 0), (-1, 0), c_navy),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, c_border),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [deps["colors"].white, c_light_bg]),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t_temp)
    story.append(deps["Spacer"](1, 8))


    arc_section = [deps["Paragraph"]("Arc monitoring", style_chart_h2)]

    samples = figures.get("samples") or []
    arc_plot_bytes = _make_arc_monitor_plot(samples, layers, deps)
    if arc_plot_bytes:
        plot_info = _prepare_arc_plot_data(samples, layers)
        if plot_info:
            notes = []
            if plot_info["is_sampled"]:
                notes.append(
                    f"Feedback sample count ({plot_info['original_count']}) exceeded limit; "
                    f"downsampled to {plot_info['plotted_count']} points for plotting."
                )
            if plot_info["omitted_no_time"] > 0:
                notes.append(
                    f"{plot_info['omitted_no_time']} sample(s) lacked valid timestamps and were omitted from time traces."
                )
            if notes:
                arc_section.append(deps["Paragraph"](f"Note: {' '.join(notes)}", style_note))
        img_arc = deps["Image"](
            io.BytesIO(arc_plot_bytes),
            width=7.5 * deps["inch"] * 0.95,
            height=(4.4 if plot_info and plot_info["layer_means"] else 2.6) * deps["inch"] * 0.95,
        )
        arc_section.append(img_arc)
    else:
        arc_section.append(deps["Paragraph"]("Arc monitoring samples: No feedback samples selected for this report.", style_note))
    story.extend([deps["KeepTogether"](arc_section), deps["Spacer"](1, 6)])

    story.append(deps["Paragraph"]("Temperature readings - Discrete observations", style_chart_h2))
    temp_plot_bytes = _make_temp_chart(layers, u, deps)
    if temp_plot_bytes:
        img_temp = deps["Image"](io.BytesIO(temp_plot_bytes), width=7.5 * deps["inch"] * 0.95, height=2.8 * deps["inch"] * 0.95)
        story.append(img_temp)
        story.append(deps["Spacer"](1, 6))
    else:
        story.append(deps["Paragraph"]("Temperature observations: No camera or pyrometer readings filed for this run.", style_note))
        story.append(deps["Spacer"](1, 4))


    ts_data = touch_sense_report.build(record, figures)
    ts_summary, ts_appendix = touch_sense_pdf.sections(ts_data, units=units, deps=deps)
    story.extend(ts_summary)


    if images:
        story.append(deps["Paragraph"]("Thermal images", style_h2))

        PILImage = deps["PILImage"]
        UnidentifiedImageError = deps["UnidentifiedImageError"]
        omissions = []
        img_flowables = []
        decoded_pixels = 0

        if len(images) > MAX_IMAGES:
            omissions.append(f"Image count ({len(images)}) exceeded limit of {MAX_IMAGES}; subsequent images were omitted.")
            active_images = images[:MAX_IMAGES]
        else:
            active_images = images

        for img_idx, img_dict in enumerate(active_images):
            caption_raw = img_dict.get("caption") or f"Thermal Image {img_idx + 1}"
            caption_escaped = _escape(caption_raw)
            raw_body = img_dict.get("body")

            if not raw_body:
                img_flowables.append([deps["Paragraph"](caption_escaped, style_note)])
                continue

            if len(raw_body) > MAX_IMAGE_BYTES:
                omissions.append(f"Image {img_idx + 1} '{caption_raw}' omitted: size {len(raw_body)} bytes exceeds {MAX_IMAGE_BYTES} byte limit.")
                img_flowables.append([deps["Paragraph"](f"[Notice: Image {img_idx + 1} exceeds size limit ({MAX_IMAGE_BYTES // (1024*1024)} MB)]", style_note)])
                continue

            pil_img = None
            try:

                pil_img = PILImage.open(io.BytesIO(raw_body))
                width_px, height_px = pil_img.size
                if width_px <= 0 or height_px <= 0:
                    raise ValueError("Invalid image dimensions")
                if (width_px * height_px) > MAX_IMAGE_PIXELS:
                    omissions.append(f"Image {img_idx + 1} '{caption_raw}' omitted: {width_px}x{height_px} exceeds pixel budget.")
                    img_flowables.append([deps["Paragraph"](f"[Notice: Image {img_idx + 1} exceeds pixel budget ({MAX_IMAGE_PIXELS} px)]", style_note)])
                    continue

                if decoded_pixels + width_px * height_px > MAX_TOTAL_IMAGE_PIXELS:
                    omissions.append(f"Image {img_idx + 1} omitted: total decoded image limit reached.")
                    continue
                decoded_pixels += width_px * height_px
                pil_img.load()


                max_w = 3.4 * deps["inch"]
                max_h = 2.6 * deps["inch"]
                aspect = width_px / height_px
                if aspect >= max_w / max_h:
                    target_w = max_w
                    target_h = max_w / aspect
                else:
                    target_h = max_h
                    target_w = max_h * aspect

                rl_img = deps["Image"](io.BytesIO(raw_body), width=target_w, height=target_h)
                cell_content = [
                    rl_img,
                    deps["Spacer"](1, 2),
                    deps["Paragraph"](caption_escaped, style_caption),
                ]
                img_flowables.append(cell_content)
            except (UnidentifiedImageError, OSError, ValueError, PILImage.DecompressionBombError) as exc:
                notice = [
                    deps["Spacer"](1, 6),
                    deps["Paragraph"](f"[Notice: Image {img_idx + 1} '{caption_escaped}' could not be decoded: {_escape(exc)}]", style_note),
                    deps["Spacer"](1, 6),
                ]
                img_flowables.append(notice)
            finally:
                if pil_img is not None:
                    pil_img.close()

        if omissions:
            for om in omissions:
                story.append(deps["Paragraph"](f"Image resource warning: {_escape(om)}", style_note))
            story.append(deps["Spacer"](1, 4))


        row_pairs = []
        for i in range(0, len(img_flowables), 2):
            pair = img_flowables[i:i + 2]
            if len(pair) == 1:
                row_pairs.append([pair[0], ""])
            else:
                row_pairs.append([pair[0], pair[1]])

        t_imgs = deps["Table"](row_pairs, colWidths=[270, 270])
        t_imgs.setStyle(deps["TableStyle"]([
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(t_imgs)
        story.append(deps["Spacer"](1, 8))


    story.extend(ts_appendix)

    observations = list(wdl.filed_readings(record))
    if observations:
        story.append(deps["Paragraph"]("Filed readings by layer, pass and cycle", style_chart_h2))
        filed = [[deps["Paragraph"](label, style_cell_header)
                  for label in ("Scope", "Reading", "Value", "Unit", "Source / timing", "Recorded at")]]
        for scope, label, value, unit, source, basis, at in observations:
            values = (scope, label, value, unit, " / ".join(filter(None, (source, basis))), at)
            filed.append([deps["Paragraph"](_format_cell_str(v), style_cell) for v in values])
        table = deps["Table"](filed, colWidths=[76, 88, 66, 35, 124, 151], repeatRows=1)
        table.setStyle(deps["TableStyle"]([
            ("BACKGROUND", (0, 0), (-1, 0), c_navy),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("GRID", (0, 0), (-1, -1), 0.5, c_border),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [deps["colors"].white, c_light_bg]),
        ]))
        story.append(table)


    story.append(deps["Paragraph"]("Notes", style_h2))
    notes_list = wdl.notes(record, figures, units=units)
    if notes_list:
        for n in notes_list:
            story.append(deps["Paragraph"](_escape(n), style_note))
            story.append(deps["Spacer"](1, 2))
    else:
        story.append(deps["Paragraph"]("No specific qualifying notes recorded.", style_note))


    out_buf = io.BytesIO()
    doc = deps["SimpleDocTemplate"](
        out_buf,
        pagesize=deps["letter"],
        leftMargin=36,
        rightMargin=36,
        topMargin=46,
        bottomMargin=46,
        title=f"Weld Run Report - {_escape(run_id)}",
        author="Fred WAAM Pipeline",
    )

    doc.build(story, canvasmaker=_NumberedCanvas(run_id, "Weld Run Report", reading_tables))
    return out_buf.getvalue()
