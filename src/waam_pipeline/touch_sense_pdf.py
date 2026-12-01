from __future__ import annotations

import html
import io
from typing import Any

from . import weld_data_log as wdl


def _escape(val: Any) -> str:
    if val is None:
        return ""
    return html.escape(str(val))


def _fmt(val: float | int | None, decimals: int = 2) -> str:
    if val is None or not wdl._finite(val):
        return "-"
    return f"{float(val):.{decimals}f}"


def _fmt_delta(val: float | None, decimals: int = 2) -> str:
    if val is None or not wdl._finite(val):
        return "-"
    fv = float(val)
    sign = "+" if fv > 0 else ""
    return f"{sign}{fv:.{decimals}f}"


def _conv_len(val_mm: float | int | None, u: dict) -> float | None:
    if val_mm is None or not wdl._finite(val_mm):
        return None
    fv = float(val_mm)
    return fv / 25.4 if u.get("imperial") else fv


def _fmt_len(val_mm: float | int | None, u: dict, decimals: int = 2) -> str:
    c = _conv_len(val_mm, u)
    return _fmt(c, max(decimals, 4 if u.get("imperial") else 3))


def _fmt_delta_len(val_mm: float | None, u: dict, decimals: int = 2) -> str:
    c = _conv_len(val_mm, u)
    return _fmt_delta(c, max(decimals, 4 if u.get("imperial") else 3))


def _make_growth_chart(cycles: list[dict[str, Any]], u: dict, deps: dict) -> bytes | None:

    if not cycles:
        return None


    has_growth = any(
        (c.get("expected_growth_mm") is not None and wdl._finite(c.get("expected_growth_mm")))
        or (c.get("measured_growth_mm") is not None and wdl._finite(c.get("measured_growth_mm")))
        for c in cycles
    )
    if not has_growth:
        return None

    Figure = deps["Figure"]
    FigureCanvasAgg = deps["FigureCanvasAgg"]

    fig = Figure(figsize=(7.5 * 0.95, 2.5), dpi=150)
    canvas_agg = FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    c_nums = [c["cycle"] for c in cycles]
    l_u = u.get("length", "mm")

    exp_vals = [_conv_len(c.get("expected_growth_mm"), u) for c in cycles]
    meas_vals = [_conv_len(c.get("measured_growth_mm"), u) for c in cycles]

    exp_plot = [v if v is not None else float("nan") for v in exp_vals]
    meas_plot = [v if v is not None else float("nan") for v in meas_vals]


    ax.plot(
        c_nums,
        exp_plot,
        marker="s",
        markersize=4,
        linestyle="None",
        color="#1B365D",
        linewidth=1.2,
        label=f"Expected Growth (n × step, {l_u})",
    )
    ax.plot(
        c_nums,
        meas_plot,
        marker="o",
        markersize=4,
        linestyle="None",
        color="#2E7D32",
        linewidth=1.2,
        label=f"Measured Raw Growth (n × raw, {l_u})",
    )

    ax.set_xlabel("Cycle", fontsize=8)
    ax.set_ylabel(f"Cycle Growth ({l_u})", fontsize=8)
    ax.tick_params(axis="both", labelsize=7)
    if len(c_nums) <= 25:
        ax.set_xticks(c_nums)
    ax.grid(True, linestyle=":", alpha=0.5)
    ax.legend(loc="upper left", fontsize=7, framealpha=0.9)
    ax.set_title("Touch sense - Cycle growth (measured vs expected)", fontsize=8.5, fontweight="bold", pad=4)
    fig.tight_layout()

    buf = io.BytesIO()
    canvas_agg.print_png(buf)
    fig.clf()
    return buf.getvalue()


def sections(
    data: dict[str, Any] | None,
    *,
    units: str = "metric",
    deps: dict[str, Any],
) -> tuple[list[Any], list[Any]]:

    summary_flowables: list[Any] = []
    appendix_flowables: list[Any] = []

    if not isinstance(data, dict):
        return summary_flowables, appendix_flowables

    cycles = data.get("cycles") or []
    final_info = data.get("final") or {}
    global_notes = data.get("notes") or []

    u = wdl._units(units)
    l_u = u.get("length", "mm")

    colors = deps["colors"]
    ParagraphStyle = deps["ParagraphStyle"]
    Paragraph = deps["Paragraph"]
    Spacer = deps["Spacer"]
    Table = deps["Table"]
    TableStyle = deps["TableStyle"]
    KeepTogether = deps["KeepTogether"]
    Image = deps["Image"]
    inch = deps["inch"]

    c_navy = colors.HexColor("#1B365D")
    c_light_bg = colors.HexColor("#F8F9FA")
    c_border = colors.HexColor("#CCCCCC")

    style_h2 = ParagraphStyle(
        "TouchH2",
        fontName="Helvetica-Bold",
        fontSize=11,
        leading=14,
        textColor=c_navy,
        spaceBefore=8,
        spaceAfter=4,
        keepWithNext=True,
    )
    style_h3 = ParagraphStyle(
        "TouchH3",
        fontName="Helvetica-Bold",
        fontSize=9,
        leading=12,
        textColor=c_navy,
        spaceBefore=6,
        spaceAfter=3,
        keepWithNext=True,
    )
    style_chart_h2 = ParagraphStyle(
        "TouchChartH2",
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=13,
        textColor=c_navy,
        spaceBefore=6,
        spaceAfter=2,
        keepWithNext=True,
    )
    style_cell_header = ParagraphStyle(
        "TouchCellHeader",
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=10,
        textColor=colors.white,
        alignment=1,
    )
    style_cell_center = ParagraphStyle(
        "TouchCellCenter",
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        alignment=1,
    )
    style_cell_bold = ParagraphStyle(
        "TouchCellBold",
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=10,
        alignment=1,
    )
    style_note = ParagraphStyle(
        "TouchNote",
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        textColor=colors.HexColor("#444444"),
    )
    style_body = ParagraphStyle(
        "TouchBody",
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#222222"),
    )


    summary_flowables.append(Paragraph("Touch sense - Growth and height", style_h2))

    if not cycles:
        summary_flowables.append(Paragraph("No touch sense cycles recorded for this run.", style_note))
        summary_flowables.append(Spacer(1, 6))
        return summary_flowables, appendix_flowables

    count = sum(len(c.get("stations") or []) for c in cycles)
    hits = sum(c.get("hit_count", 0) for c in cycles)
    misses = sum(st.get("hit") is False for c in cycles for st in c.get("stations", []))
    summary_flowables.append(Paragraph(
        f"Detailed appendices contain {count} station rows: {hits} contacts, {misses} misses; "
        f"{count - hits - misses} contact statuses unavailable.", style_note))
    summary_flowables.append(Spacer(1, 4))


    table_header = [
        Paragraph("Cycle", style_cell_header),
        Paragraph("Status", style_cell_header),
        Paragraph("Layers<br/>(phys 1-based)", style_cell_header),
        Paragraph("Contacts<br/>(hit/plan)", style_cell_header),
        Paragraph(f"Expected Growth<br/>({l_u}, n×step)", style_cell_header),
        Paragraph(f"Measured Growth<br/>({l_u}, n×raw)", style_cell_header),
        Paragraph(f"Delta<br/>({l_u})", style_cell_header),
        Paragraph(f"Applied Next Pitch<br/>({l_u}/layer)", style_cell_header),
        Paragraph("Limited", style_cell_header),
    ]
    cycle_rows = [table_header]

    for c in cycles:
        cyc_num = c.get("cycle")
        cyc_str = f"C{cyc_num}" if cyc_num is not None else "-"
        status_str = c.get("status") or "-"

        layers_val = c.get("layers")
        n_val = c.get("n")
        if isinstance(layers_val, (list, tuple)) and len(layers_val) == 2 and layers_val[0] is not None and layers_val[1] is not None:

            p_first = layers_val[0] + 1
            p_last = layers_val[1] + 1
            n_disp = f" (n={n_val})" if n_val is not None else ""
            if p_first == p_last:
                layers_str = f"L{p_first}{n_disp}"
            else:
                layers_str = f"L{p_first}-L{p_last}{n_disp}"
        else:
            layers_str = f"n={n_val}" if n_val is not None else "-"

        hit_c = c.get("hit_count", 0)
        plan_c = c.get("planned_count", 0)
        contacts_str = f"{hit_c}/{plan_c}" if plan_c > 0 else "-"

        exp_g = _fmt_len(c.get("expected_growth_mm"), u)
        meas_g = _fmt_len(c.get("measured_growth_mm"), u)
        delta_g = _fmt_delta_len(c.get("delta_growth_mm"), u)
        app_pitch = _fmt_len(c.get("applied_growth_mm"), u, decimals=3)

        clamped_val = c.get("clamped")
        if clamped_val is True:
            clamped_str = "Yes"
        elif clamped_val is False:
            clamped_str = "No"
        else:
            clamped_str = "-"

        cycle_rows.append([
            Paragraph(_escape(cyc_str), style_cell_bold),
            Paragraph(_escape(status_str), style_cell_center),
            Paragraph(_escape(layers_str), style_cell_center),
            Paragraph(_escape(contacts_str), style_cell_center),
            Paragraph(_escape(exp_g), style_cell_center),
            Paragraph(_escape(meas_g), style_cell_center),
            Paragraph(_escape(delta_g), style_cell_center),
            Paragraph(_escape(app_pitch), style_cell_center),
            Paragraph(_escape(clamped_str), style_cell_center),
        ])

    t_cycles = Table(
        cycle_rows,
        colWidths=[40, 50, 75, 55, 75, 75, 50, 75, 45],
        repeatRows=1,
    )
    t_cycles.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), c_navy),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, c_border),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, c_light_bg]),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
    ]))
    summary_flowables.append(t_cycles)
    summary_flowables.append(Spacer(1, 6))


    chart_bytes = _make_growth_chart(cycles, u, deps)
    if chart_bytes:
        chart_group = [
            Paragraph("Cycle growth comparison", style_chart_h2),
            Image(io.BytesIO(chart_bytes), width=7.5 * inch * 0.95, height=2.5 * inch * 0.95),
            Spacer(1, 4),
        ]
        summary_flowables.append(KeepTogether(chart_group))


    f_num = final_info.get("cycle")
    f_num_str = f"C{f_num}" if f_num is not None else "-"
    f_avail = final_info.get("measurement_available") is True
    latest_meas = final_info.get("latest_measured_cycle")
    survey_note = f" (latest measured survey: C{latest_meas})." if latest_meas is not None else ". No measured survey filed."

    final_lines = [
        Paragraph("Final height summary", style_h3),
    ]

    if not f_avail:
        final_lines.append(
            Paragraph(
                f"<b>Final cycle {f_num_str}:</b> no imported touch survey; automatic final height not recorded"
                f"{survey_note}",
                style_body,
            )
        )
    else:
        h_mean = _fmt_len(final_info.get("height_mean_mm"), u)
        h_min = _fmt_len(final_info.get("height_min_mm"), u)
        h_max = _fmt_len(final_info.get("height_max_mm"), u)
        h_cnt = final_info.get("height_count", 0)
        h_ref = _escape(final_info.get("height_reference") or "archived datum")

        exp_h = _fmt_len(final_info.get("expected_height_mean_mm"), u)
        delta_h = _fmt_delta_len(final_info.get("delta_height_mm"), u)

        if h_mean == "-":
            final_lines.append(Paragraph(
                f"<b>Final cycle {f_num_str}:</b> touch survey recorded; referenced final height unavailable.",
                style_body))
        else:
            final_lines.append(Paragraph(
                f"<b>Automatic recorded height above {h_ref}:</b> "
                f"mean <b>{h_mean} {l_u}</b> (min {h_min}, max {h_max}, n={h_cnt} contacts). "
                f"Expected from same stations: {exp_h} {l_u} (delta {delta_h} {l_u}).",
                style_body))

        top_ref = _escape(final_info.get("top_reference"))
        mean_top_z = _fmt_len(final_info.get("mean_top_z_mm"), u)
        if mean_top_z != "-":
            final_lines.append(
                Paragraph(
                    f"<b>Part-frame top Z ({top_ref}):</b> mean {mean_top_z} {l_u} "
                    f"<i>(Warning: part-frame coordinate is not height above plate)</i>.",
                    style_note,
                )
            )

    nom_h = _fmt_len(final_info.get("nominal_design_height_mm"), u)
    nom_src = _escape(final_info.get("nominal_design_source") or "nominal design")
    if nom_h != "-":
        final_lines.append(
            Paragraph(
                f"<b>Nominal original design height:</b> {nom_h} {l_u} ({nom_src}).",
                style_body,
            )
        )

    man_h = _fmt_len(final_info.get("manual_height_mm"), u)
    if man_h != "-":
        man_w = _fmt_len(final_info.get("manual_width_mm"), u)
        man_w_str = f", width {man_w} {l_u}" if man_w != "-" else ""
        man_d = _fmt_delta_len(final_info.get("manual_height_delta_mm"), u)
        man_d_str = f" (delta vs nominal: {man_d} {l_u})" if man_d != "-" else ""
        final_lines.append(
            Paragraph(
                f"<b>Manual Finish entry:</b> height {man_h} {l_u}{man_w_str}{man_d_str} "
                f"<i>[manual post-run measurement; datum not specified]</i>.",
                style_body,
            )
        )

    final_notes = final_info.get("notes") or []
    for fn in final_notes:
        if not f_avail and str(fn).startswith(f"Final cycle {f_num_str}: no imported"):
            continue
        final_lines.append(Paragraph(f"Note: {_escape(fn)}", style_note))

    summary_flowables.append(KeepTogether(final_lines))
    summary_flowables.append(Spacer(1, 4))


    method_notes = [
        "Expected cycle growth is the archived cycle layer count x exported step. Station Z expectations come from the matching archived job.",
        "Measured raw growth is the archived replay metric based on qualified contacts; safety-adjusted seat corrections are not physical measurements.",
        "Applied next pitch is the forward planning adjustment for the subsequent cycle; it includes clamping and pitch bounds and is not raw growth.",
        "Measured top Z is the recorded raw survey value, or archived expected Z plus raw contact error. It is a part-frame coordinate, not plate-referenced height.",
        "Final height retains its recorded datum; no final height is inferred by summing growth increments.",
    ]
    for gn in global_notes:
        method_notes.append(_escape(gn))

    ref_flowables = [
        Paragraph("Reference & methodology notes", style_h3),
    ]
    for mn in method_notes:
        ref_flowables.append(Paragraph(f"• {mn}", style_note))
    ref_flowables.append(Spacer(1, 6))

    summary_flowables.append(KeepTogether(ref_flowables))


    has_any_stations = any(bool(c.get("stations")) for c in cycles)
    if not has_any_stations:
        return summary_flowables, appendix_flowables

    appendix_flowables.append(Paragraph("Appendix: Touch sense detailed station records", style_h2))


    st_header = [
        Paragraph("Cycle", style_cell_header),
        Paragraph("Register", style_cell_header),
        Paragraph("Contact", style_cell_header),
        Paragraph(f"Pass / Arc<br/>(idx, {l_u})", style_cell_header),
        Paragraph(f"Station X, Y<br/>(plan, {l_u})", style_cell_header),
        Paragraph(f"Expected Z<br/>({l_u})", style_cell_header),
        Paragraph(f"Measured Top Z<br/>({l_u})", style_cell_header),
        Paragraph(f"Raw Error<br/>({l_u})", style_cell_header),
    ]
    meas_table_rows = [st_header]

    for c in cycles:
        cyc_num = c.get("cycle")
        cyc_str = f"C{cyc_num}" if cyc_num is not None else "-"
        sts = c.get("stations") or []
        if not sts:
            meas_table_rows.append([
                Paragraph(_escape(cyc_str), style_cell_bold),
                Paragraph("No station rows archived", style_cell_center),
                Paragraph("-", style_cell_center),
                Paragraph("-", style_cell_center),
                Paragraph("-", style_cell_center),
                Paragraph("-", style_cell_center),
                Paragraph("-", style_cell_center),
                Paragraph("-", style_cell_center),
            ])
            continue

        for st in sts:
            lbl = st.get("label") or f"Station {st.get('index', 0) + 1}"
            hit = st.get("hit")
            if hit is True:
                hit_str = "Hit"
            elif hit is False:
                hit_str = "Miss"
            else:
                hit_str = "Unknown"

            pass_idx = st.get("pass_index")
            arc_mm = st.get("arc_mm")
            arc_conv = _fmt_len(arc_mm, u, decimals=1)
            pass_arc = f"{pass_idx} / {arc_conv}" if pass_idx is not None else (arc_conv if arc_conv != "-" else "-")

            st_xy = st.get("station_xy_mm")
            if st_xy is None and st.get("expected_xyz_mm") is not None:
                st_xy = st["expected_xyz_mm"][:2]
            if isinstance(st_xy, (list, tuple)) and len(st_xy) == 2:
                x_c = _fmt_len(st_xy[0], u, decimals=1)
                y_c = _fmt_len(st_xy[1], u, decimals=1)
                xy_str = f"{x_c}, {y_c}"
            else:
                xy_str = "-"

            exp_xyz = st.get("expected_xyz_mm")
            exp_z = _fmt_len(exp_xyz[2], u, decimals=2) if (isinstance(exp_xyz, (list, tuple)) and len(exp_xyz) == 3) else "-"

            meas_z = _fmt_len(st.get("measured_top_z_mm"), u, decimals=2)
            raw_err = _fmt_delta_len(st.get("raw_error_mm"), u, decimals=2)

            meas_table_rows.append([
                Paragraph(_escape(cyc_str), style_cell_bold),
                Paragraph(_escape(lbl), style_cell_center),
                Paragraph(_escape(hit_str), style_cell_center),
                Paragraph(_escape(pass_arc), style_cell_center),
                Paragraph(_escape(xy_str), style_cell_center),
                Paragraph(_escape(exp_z), style_cell_center),
                Paragraph(_escape(meas_z), style_cell_center),
                Paragraph(_escape(raw_err), style_cell_center),
            ])

    t_meas = Table(
        meas_table_rows,
        colWidths=[40, 50, 45, 65, 80, 70, 75, 60],
        repeatRows=1,
    )
    t_meas.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), c_navy),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, c_border),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, c_light_bg]),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    appendix_flowables.append(Paragraph("1. Station touch measurements", style_h3))
    appendix_flowables.append(
        Paragraph(
            "Station coordinate labels represent part-frame coordinates from archived toolpath sidecars, "
            "not physical plate height. Raw error preserves signed deviation (measured - expected).",
            style_note,
        )
    )
    appendix_flowables.append(Spacer(1, 3))
    appendix_flowables.append(t_meas)
    appendix_flowables.append(Spacer(1, 8))


    pulse_header = [
        Paragraph("Cycle", style_cell_header),
        Paragraph("Register", style_cell_header),
        Paragraph("Contact Status", style_cell_header),
        Paragraph("S (pulse)", style_cell_header),
        Paragraph("L (pulse)", style_cell_header),
        Paragraph("U (pulse)", style_cell_header),
        Paragraph("R (pulse)", style_cell_header),
        Paragraph("B (pulse)", style_cell_header),
        Paragraph("T (pulse)", style_cell_header),
    ]
    pulse_table_rows = [pulse_header]

    for c in cycles:
        cyc_num = c.get("cycle")
        cyc_str = f"C{cyc_num}" if cyc_num is not None else "-"
        sts = c.get("stations") or []
        for st in sts:
            lbl = st.get("label") or f"Station {st.get('index', 0) + 1}"
            hit = st.get("hit")
            p_vec = st.get("raw_pulses")

            if hit is True:
                c_status = "Contact"
            elif hit is False:
                c_status = "Miss - register only"
            else:
                c_status = "Unknown"

            if p_vec is not None and isinstance(p_vec, (list, tuple)) and len(p_vec) == 6:
                s_val = str(p_vec[0])
                l_val = str(p_vec[1])
                u_val = str(p_vec[2])
                r_val = str(p_vec[3])
                b_val = str(p_vec[4])
                t_val = str(p_vec[5])
            else:
                s_val = l_val = u_val = r_val = b_val = t_val = "Not recorded"

            pulse_table_rows.append([
                Paragraph(_escape(cyc_str), style_cell_bold),
                Paragraph(_escape(lbl), style_cell_center),
                Paragraph(_escape(c_status), style_cell_center),
                Paragraph(_escape(s_val), style_cell_center),
                Paragraph(_escape(l_val), style_cell_center),
                Paragraph(_escape(u_val), style_cell_center),
                Paragraph(_escape(r_val), style_cell_center),
                Paragraph(_escape(b_val), style_cell_center),
                Paragraph(_escape(t_val), style_cell_center),
            ])

    t_pulses = Table(
        pulse_table_rows,
        colWidths=[40, 50, 95, 50, 50, 50, 50, 50, 50],
        repeatRows=1,
    )
    t_pulses.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), c_navy),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, c_border),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, c_light_bg]),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    appendix_flowables.append(Paragraph("2. Archived position-register encoder vectors", style_h3))
    appendix_flowables.append(
        Paragraph(
            "Values are raw controller encoder counts from controller position variables ($PX002 / P-registers). "
            "Raw pulses are integer motor counts, not physical millimeter coordinates. Miss records represent seeded "
            "search start registers or unlatched searches, not verified physical surface contacts.",
            style_note,
        )
    )
    appendix_flowables.append(Spacer(1, 3))
    appendix_flowables.append(t_pulses)
    appendix_flowables.append(Spacer(1, 8))

    return summary_flowables, appendix_flowables
