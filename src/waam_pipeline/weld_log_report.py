from __future__ import annotations

import csv
import io
import math

from . import branding, run_packet_layout as spec, run_packet_pdf as pdf, run_presentation

FORM_LAYOUT = 4
SCHEMA = "fred-weld-data-log/1"


def fields(units):
    layout = spec.layout(units, FORM_LAYOUT)
    return tuple(dict.fromkeys(column.name for column in layout.layer_columns + layout.cooling_columns))


def _temperature(value, source, units):
    if value is None:
        return None
    celsius = (value - 32) * 5 / 9 if source == "F" else value
    return celsius * 9 / 5 + 32 if units == "imperial" else celsius


def rows(record, *, units="metric", selections=None):


    layout = spec.layout(units, FORM_LAYOUT)
    result = []
    for item in record.get("layer_log", []):
        values = dict.fromkeys(fields(units))
        values["layer"] = str(item["layer"]) + (f" p{item['pass']}" if item.get("pass") is not None else "")
        sources = {}
        for comb in layout.rows[0].combs:
            if comb.field.startswith("t") and comb.field != "temperature":
                seconds = {"t_end": "0", "t10": "10", "t30": "30", "t60": "60"}.get(comb.field)
                value = item.get("readings", {}).get(seconds) if item.get("readings_basis") == "arc_off" else None
            else:
                value = item.get(comb.target)
            if value is not None:
                if comb.unit in ("°C", "°F"):
                    value = _temperature(value, item["unit"], units)
                elif comb.target in ("height_mm", "width_mm") and units == "imperial":
                    value /= 25.4
                values[comb.field] = value
                sources[comb.field] = {"source": (item.get("provenance") or {}).get("source", "manual"),
                                       "at": item.get("at"), "provenance": item.get("provenance"),
                                       "height_source": item.get("height_source") if comb.field == "height" else None}
                evidence = item.get("cell_evidence")
                field = "reading_" + seconds if comb.field in ("t_end", "t10", "t30", "t60") else comb.target
                if evidence and field in evidence["fields"]:
                    sources[comb.field] = {"source": "accepted cell observation", "evidence": evidence,
                                           "field": field, "accepted_value": evidence["fields"][field]}
        values["held"] = item.get("interpass_held")
        if values["held"] is not None:
            sources["held"] = {"source": (item.get("provenance") or {}).get("source", "manual"), "at": item.get("at")}
        result.append({"values": values, "sources": sources, "layer": item["layer"], "pass": item.get("pass"),
                       "numbering": "accepted human layer; pass base 1", "note": item.get("note", ""),
                       "warnings": ["Cooling time basis is unresolved; values remain in raw/manual.csv."]
                           if item.get("readings") and item.get("readings_basis") != "arc_off" else []})
    seen = set()
    for selected in (selections or {}).values():
        snapshot = selected["snapshot"]
        key = (snapshot.get("execution_id"), snapshot.get("artifact_id"), snapshot.get("pass_id"))
        if None in key or key in seen or snapshot.get("physical_layer") is None:
            continue
        seen.add(key)
        layer, pass_number = selected["layer"], selected.get("pass")
        existing = next((row for row in result if row["layer"] == layer and row["pass"] == pass_number), None)
        if existing is None:
            existing = {"values": dict.fromkeys(fields(units)), "sources": {}, "layer": layer, "pass": pass_number,
                        "numbering": "verified artifact physical layer/bead; emitted pass base 1", "note": "", "warnings": []}
            result.append(existing)
        existing["values"]["layer"] = str(snapshot["physical_layer"])
        if snapshot.get("bead_label") is not None:
            existing["values"]["layer"] += " " + str(snapshot["bead_label"])
        if pass_number is not None:
            existing["values"]["layer"] += f" p{pass_number}"
        existing["mapping"] = {name: snapshot[name] for name in
            ("execution_id", "artifact_id", "pass_id", "ir_layer_index", "physical_layer", "bead_label")}
        existing["sources"]["layer"] = {"source": "selected artifact pass map", "evidence": selected}
        if snapshot.get("coverage", {}).get("status") != "complete":
            existing["warnings"].append("Selected attempt has incomplete coverage; automatic weld values are blank.")
            continue
        for field, source in (("current", "amps"), ("voltage", "volts"), ("arc_time", "arc_s")):
            if existing["values"][field] is None and snapshot.get(source) is not None:
                existing["values"][field] = snapshot[source]
                existing["sources"][field] = {"source": "selected cell observation", "evidence": selected}
    return result


def text(value):
    if value is None:
        return ""
    if type(value) is bool:
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return f"{value:.6g}"
    return str(value)


def automatic_rows(figures, *, units):


    from . import weld_data_log as automatic
    u = automatic._units(units)
    result = []
    for entry in figures["layers"]:
        cells = automatic._layer_cells(entry, u)
        values = dict.fromkeys(fields(units))
        for field, index in (("layer", 0), ("current", 2), ("voltage", 3), ("arc_time", 4),
                             ("width", 5), ("height", 6), ("pre_weld", 7),
                             ("t_end", 10), ("t10", 11), ("t30", 12), ("t60", 13)):
            values[field] = cells[index] or None
        if (entry.get("temp_before") or {}).get("hold"):


            values["pre_weld"] = None
        for field, reading in (("pre_weld", entry.get("temp_before")),
                *((field, entry["cooling"].get(mark)) for field, mark in
                  (("t_end", "0"), ("t10", "10"), ("t30", "30"), ("t60", "60")))):
            if values[field] is not None and ((reading or {}).get("basis") == "estimate"
                                              or (reading or {}).get("estimate") is True):
                values[field] += "*"
        notes = []
        before_title = automatic.reading_label("temp_before", entry.get("temp_before"),
                                               pause_labels={"temp_before": "Before weld", "temp_after": ""})
        after_title = automatic.reading_label("temp_after", entry.get("temp_after"),
                                              pause_labels={"temp_before": "", "temp_after": "READ TEMP 2"})
        for title, reading in ((before_title, entry.get("temp_before")), (after_title, entry.get("temp_after")),
                               *(("Cooling +" + mark + " s", {**item,
                                  "basis": "estimate" if item["estimate"] else "recorded cooling"})
                                 for mark, item in entry["cooling"].items())):
            if reading:
                value = automatic._temp(reading.get("value_c"), u)
                hold_note = automatic._hold_note(reading)
                if hold_note:
                    title = "First hold frame" if hold_note.startswith("First") else "Last hold frame"
                label = f"{title}: {value} {u['temp']}" if value else f"{title}: no reading"
                basis = automatic._basis_text(reading)
                if basis:
                    label += "; " + basis
                if reading.get("calibration"):
                    label += "; calibration " + reading["calibration"]
                if hold_note:
                    label += "; " + hold_note
                notes.append(label)
        if not notes:
            notes.append("Temperatures not recorded.")
        result.append({"values": values, "sources": {field: {
            "source": "WP-T qualified run evidence", "evidence": "raw/automatic_figures.json",
            "layer": entry["layer"]} for field, value in values.items() if value is not None},
            "layer": entry["layer"], "pass": None, "numbering": "WP-T run layer labels",
            "note": " | ".join(notes), "warnings": []})
    return result


def csv_bytes(entries, units):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields(units))
    writer.writeheader()
    for entry in entries:
        writer.writerow({key: text(value) for key, value in entry["values"].items()})
    return output.getvalue().encode("utf-8-sig")


def render(record, entries, *, units, general, revision, generated_at, state, qualification=None):

    canvas_module, width_of, _ = pdf._modules()
    layout = spec.layout(units, FORM_LAYOUT)
    buffer = io.BytesIO()
    canvas = canvas_module.Canvas(buffer, pagesize=(layout.page.w * pdf._PT, layout.page.h * pdf._PT),
                                  invariant=1, pageCompression=1)
    canvas.setTitle("Weld Data Log - " + record["name"])
    canvas.setAuthor(branding.NAME)
    canvas.setSubject(f"{SCHEMA}; source {revision}")
    page = pdf._Page(canvas, width_of, layout)
    count = max(1, math.ceil(len(entries) / layout.rows_per_page))
    for number in range(count):
        page.text(spec.Box(layout.safe.x, layout.title.y, layout.safe.w, layout.title.h),
                  layout.form_name, size=20, bold=True, align="center")
        names = {"name": run_presentation.owner(record), "date": generated_at[:10], "weld": record["name"]}
        for key, label, box in layout.name_line:
            page.text(box, label + " " + names[key], size=8.5)
        page.text(layout.id_line, f"{state.upper()} | {record['run']} | {units.upper()} | Page {number + 1}/{count}", size=7.5)
        page.text(layout.form_line, f"{layout.form} rev {layout.rev}, layout {FORM_LAYOUT} | Source {revision[:16]} | {generated_at}",
                  size=6.5)
        for box, heading in ((layout.general_heading, "GENERAL DATA"), (layout.weave_heading, "WEAVE DATA"),
                             (layout.layer_heading, "LAYER DATA"), (layout.cooling_heading, "COOLING DATA")):
            page.text(box, heading, size=11, bold=True)
        for cell in (*layout.general, *layout.weave):
            page.rect(cell.box, line=0.75)
            label = cell.label + (f" ({cell.unit})" if cell.unit else "")
            page.text(spec.Box(cell.box.x + 1, cell.box.y, cell.box.w - 2, 4), label, size=7)
            page.text(spec.Box(cell.box.x + 1, cell.box.y + 4, cell.box.w - 2, cell.box.h - 4),
                      text(general.get(cell.key)), size=9, bold=True)
        chunk = entries[number * layout.rows_per_page:(number + 1) * layout.rows_per_page]
        for segment, columns in enumerate((layout.layer_columns, layout.cooling_columns)):
            for column in columns:
                page.rect(column.box, line=0.75)
                page.text(pdf._inset(column.box, 0.6), column.label + (f" ({column.unit})" if column.unit else ""),
                          size=8, align="center")
            for row in layout.rows:
                for column in columns:
                    band = row.segments[segment].band
                    box = spec.Box(column.box.x, band.y, column.box.w, band.h)
                    page.rect(box, line=0.5)
                    value = chunk[row.slot]["values"].get(column.name) if row.slot < len(chunk) else None
                    page.text(pdf._inset(box, 0.7), text(value), size=9, align="center")
        instructions = (
            "FILLED SUMMARY\nBlank = unavailable. * = estimate; stated uncertainty and calibration are on the following evidence pages. "
            "Values follow the recorded-data export's qualification and entry rules. READ TEMP 2 is listed separately; "
            "it is not the +0 s cooling mark. Held is not inferred. See WeldDataLog-recorded.csv and raw/automatic_figures.json."
            if qualification is not None else
            "FILLED SUMMARY\nBlank = unavailable. Human entries take precedence over selected cell values. Unmapped labels retain the entered IR index; "
            "mapped labels use physical layer/bead. Cooling requires arc-off timing. Held means temperature maintained. "
            "See manifest.json and raw/summary_provenance.json. Amendment issuance is recorded in the canonical log.")
        page.wrapped(layout.instructions, instructions, size=7.5, font="Helvetica", minimum=6)
        notes = [entry["values"]["layer"] + ": " + entry["note"] for entry in chunk if entry["note"]]
        if qualification is not None:
            notes = ["Temperature details, uncertainty and source qualifications follow these form pages. "
                     "Missing measurements are blank; this sheet does not invent coverage."]
        page.wrapped(layout.notes, "NOTES\n" + ("\n".join(notes) or "See raw/manual.csv for the complete record."),
                     size=7, font="Helvetica", minimum=6)
        page.wrapped(layout.footer, "Source: " + revision[:16] + " (full hash in manifest.json). Generated: " + generated_at,
                     size=6, font="Helvetica", minimum=5)
        canvas.showPage()
    from . import weld_data_log
    width = weld_data_log.width_notes(weld_data_log.width_observations(record), units) if qualification is None else []
    if qualification is not None or width:
        paragraphs = list(qualification or []) + ["Layer " + entry["values"]["layer"] + ": " + entry["note"]
                                                 for entry in entries if entry["note"]] + width
        _evidence_pages(canvas, layout, width_of, paragraphs, revision)
    canvas.save()
    return buffer.getvalue()


def _evidence_pages(canvas, layout, width_of, paragraphs, revision):

    x, limit = layout.safe.x * pdf._PT, layout.safe.w * pdf._PT
    top, bottom = (layout.page.h - 24) * pdf._PT, 20 * pdf._PT
    y = bottom
    number = 0
    for paragraph in paragraphs:
        words, lines, line = str(paragraph).split(), [], ""
        for word in words:
            candidate = (line + " " + word).strip()
            if line and width_of(candidate, "Helvetica", 9) > limit:
                lines.append(line)
                line = word
            else:
                line = candidate
        if line:
            lines.append(line)
        for line in lines:
            if y < bottom + 12:
                if number:
                    canvas.showPage()
                number += 1
                canvas.setFont("Helvetica-Bold", 12)
                canvas.drawString(x, top + 20, "Weld Data Log - evidence notes " + str(number))
                canvas.setFont("Helvetica", 7)
                canvas.drawString(x, bottom - 18, "Source " + revision)
                y = top
            canvas.setFont("Helvetica", 9)
            canvas.drawString(x, y, line)
            y -= 12
        y -= 7
    if number:
        canvas.showPage()
