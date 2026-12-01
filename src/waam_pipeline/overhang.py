from dataclasses import replace
from math import copysign, cos, pi, radians, tan

import numpy as np


def follows_growth(toolpath):
    return bool(toolpath.meta.get("overhang", {}).get("follow_growth"))


def transform_frame(toolpath, rotation):

    if not follows_growth(toolpath):
        return toolpath
    data = dict(toolpath.meta["overhang"])
    if "side_direction" in data:
        data["side_direction"] = (np.asarray(rotation) @ data["side_direction"]).tolist()
    if "plate_axes" in data:
        data["plate_axes"] = (np.asarray(rotation) @ np.asarray(data["plate_axes"])).tolist()
    return replace(toolpath, meta={**toolpath.meta, "overhang": data})


def carry_surface(toolpath, plate):


    if not follows_growth(toolpath) or not plate.warped:
        return toolpath
    data = dict(toolpath.meta["overhang"], surface=plate.surface_model())
    return replace(toolpath, meta={**toolpath.meta, "overhang": data})


def carry_edge(toolpath, plate, required_mm):


    if not follows_growth(toolpath):
        return toolpath
    edge = {"basis": plate.basis.tolist(), "corners": plate.corners.tolist(), "required_mm": float(required_mm)}
    data = dict(toolpath.meta["overhang"], plate_edge=edge)
    return replace(toolpath, meta={**toolpath.meta, "overhang": data})


def _edge_plate(record):

    from .substrate import Substrate

    try:
        basis = np.asarray(record["basis"], float)
        corners = np.asarray(record["corners"], float)
        required = float(record["required_mm"])
    except (KeyError, TypeError, ValueError):
        basis = corners = None
    if basis is None or basis.shape != (3, 3) or corners.shape != (4, 2) or not np.isfinite(required) \
            or required < 0 or not (np.isfinite(basis).all() and np.isfinite(corners).all()) \
            or abs(basis[2, 2]) < 1e-9:
        raise ValueError("Auto cycle: the plate-edge record is invalid; Slice & check again")
    plate = Substrate.from_surface_model({"basis": basis, "corners": corners, "warp": [0.0] * 4})
    return plate, required


def edge_verdict(rows, required, limit):


    def fails(kind, distance, weld):

        return distance < -1e-8 if kind == "off" else weld and -1e-8 <= distance < required - 1e-6

    refusal, previews, provisional = None, {}, set()
    for kind in ("off", "inset"):
        for distance, layer, weld in rows:
            if not fails(kind, distance, weld):
                continue
            if limit is None or layer <= limit:
                refusal = refusal or (kind, distance, layer)
            else:
                previews.setdefault(kind, (distance, layer))
                provisional.add(layer)
    previews["layers"] = sorted(provisional)
    return refusal, previews


def preview_warnings(previews, layers, required, where, follow=True):


    out = []
    if "off" in previews:
        distance, layer = previews["off"]
        if follow:
            out.append(f"Overhang layer {layer + 1} of {layers} is forecast, at this growth, {-distance:.2f} mm off "
                       f"the {where}. It is still a preview, so this cycle continues, but the cycle whose touch survey "
                       "covers it will refuse it if it is still off: use a smaller Maximum lateral step, or move the "
                       "part further inside the plate.")
        else:
            out.append(f"Layer {layer + 1} of {layers} welds {-distance:.2f} mm off the {where}, and the layer "
                       "touches put it within the part's first 25.4 mm. It is still a preview, so this cycle "
                       "continues, but the cycle whose touch survey covers it will refuse it if it is still that low: "
                       "move the part further inside the plate and re-slice.")
    if "inset" in previews:
        distance, layer = previews["inset"]
        if follow:
            out.append(f"Overhang layer {layer + 1} of {layers} is forecast to weld {distance:.2f} mm inside the "
                       f"plate edge, under the {required:.2f} mm the placement kept clear. It is still a preview, so "
                       "this cycle continues, but the cycle whose touch survey covers it will refuse it if it is "
                       "still that close: use a smaller Maximum lateral step, or move the part further from that "
                       "edge.")
        else:
            out.append(f"Layer {layer + 1} of {layers} welds {distance:.2f} mm inside the plate edge, under the "
                       f"{required:.2f} mm the placement kept clear, and the layer touches put it within the "
                       "part's first 25.4 mm. It is still a preview, so this cycle continues, but the cycle whose "
                       "touch survey covers it will refuse it if it is still that low: move the part further from "
                       "that edge and re-slice.")
    return out


def _corner_surface(record, surface, moves):


    from .substrate import Substrate

    plate, _ = _edge_plate(record)
    xy = np.array([[m.x, m.y] for m in moves], float).reshape(-1, 2)
    uv = np.linalg.solve(plate.basis[:2, :2], xy.T).T
    seat = uv @ plate.basis[2, :2]
    if surface:
        seat = seat + Substrate.from_surface_model(surface).surface_lift(uv[:, 0], uv[:, 1])
    return seat


def _require_inside_edge(record, moves, last, layers, limit=None, surface=None, follow=True):


    from .substrate import band_heights, in_edge_band

    plate, required = _edge_plate(record)
    band = in_edge_band(band_heights(moves, _corner_surface(record, surface, moves)))
    points, owners = [], []
    for i, move in enumerate(moves):
        if move.deposit and move.layer > last:
            for j in ((i - 1,) if i else ()) + (i,):
                if band[j]:
                    points.append((moves[j].x, moves[j].y))
                    owners.append(move.layer)
    if not points:
        return {"layers": []}, required
    uv = np.linalg.solve(plate.basis[:2, :2], np.asarray(points, float).T).T
    distance, owners = plate._inner_distance(uv), np.asarray(owners)
    rows = [(float(distance[owners == layer].min()), int(layer), True) for layer in np.unique(owners)]
    refusal, previews = edge_verdict(rows, required, limit)
    if refusal is not None:
        kind, worst, layer = refusal
        if not follow and kind == "off":
            raise ValueError(f"Layer touch: layer {layer + 1} of {layers} welds {-worst:.2f} mm off the plate, and "
                             "the layer touches put it within the part's first 25.4 mm. Stop and inspect the "
                             "part; move the part further inside the plate and re-slice")
        if not follow:
            raise ValueError(f"Layer touch: layer {layer + 1} of {layers} welds {worst:.2f} mm inside the plate "
                             f"edge, under the {required:.2f} mm the placement kept clear (half the bead width "
                             "plus the edge margin), and the layer touches put it within the part's first "
                             "25.4 mm. Stop and inspect the part; move the part further from that edge and re-slice")
        if kind == "off":
            raise ValueError(f"Auto cycle: overhang layer {layer + 1} of {layers} would move {-worst:.2f} mm off the "
                             "plate. Stop and inspect the part; re-slice with a smaller Maximum lateral step, or "
                             "place the part further inside the plate")
        raise ValueError(f"Auto cycle: overhang layer {layer + 1} of {layers} would weld {worst:.2f} mm inside "
                         f"the plate edge, under the {required:.2f} mm the placement kept clear (half the bead "
                         "width plus the edge margin). Stop and inspect the part; re-slice with a smaller "
                         "Maximum lateral step, or place the part further from that edge")
    return previews, required


def _surface_shift(surface, moves, shifts):


    from .substrate import Substrate

    plate = Substrate.from_surface_model(surface)
    old = np.array([[m.x, m.y] for m in moves], float)
    axes = plate.basis[:2, :2]
    before = np.linalg.solve(axes, old.T).T
    after = np.linalg.solve(axes, (old + shifts[:, :2]).T).T
    return plate.surface_lift(after[:, 0], after[:, 1]) - plate.surface_lift(before[:, 0], before[:, 1])


def layer_step(angle_deg, raw_growth, previous_mm, cap_mm, increase_mm):


    target = min(cap_mm, max(0.0, raw_growth) * tan(radians(abs(angle_deg))))
    return copysign(min(target, abs(previous_mm) + increase_mm), angle_deg), copysign(target, angle_deg)


def _owners(moves):


    owners, previous = [], None
    for move in moves:
        owner = move.layer
        if previous is not None and previous.deposit and not move.deposit and move.layer > previous.layer:
            owner = previous.layer
        owners.append(owner)
        previous = move
    return owners


def loop_centre(points):


    p = np.asarray(points, float)
    origin = p.mean(axis=0)
    p = p - origin
    q = np.roll(p, -1, axis=0)
    cross = p[:, 0] * q[:, 1] - q[:, 0] * p[:, 1]
    area = cross.sum() / 2
    if len(p) < 3 or not np.isfinite(area) or abs(area) < 1e-9:
        raise ValueError("Auto cycle: a ring layer is not a closed loop; Slice & check again")
    return origin + ((p + q) * cross[:, None]).sum(axis=0) / (6 * area)


def _ring_shifts(toolpath, owners, deltas, radii, axes):


    normal = np.asarray(axes, float)[:, 2]
    centres = {layer: loop_centre([(m.x, m.y) for m in toolpath.moves if m.deposit and m.layer == layer])
               for layer in {owner for owner, delta in zip(owners, deltas) if delta}}
    shifts = np.zeros((len(deltas), 3))
    for i, (move, owner, delta) in enumerate(zip(toolpath.moves, owners, deltas)):
        if delta:
            dx, dy = delta / radii[owner] * (np.array([move.x, move.y]) - centres[owner])
            shifts[i] = dx, dy, -(normal[0] * dx + normal[1] * dy) / normal[2]
    return shifts


def follow_measured_growth(toolpath, top, *, first, last, step_mm, coverage=None, warnings=None,
                           defer_edge_check=False):


    if not follows_growth(toolpath):
        return toolpath, None
    data = dict(toolpath.meta["overhang"])
    raw = float(step_mm + np.mean(top.raw_errors) / (last - first + 1))
    if not np.isfinite(raw):
        raise ValueError("Auto cycle lateral growth must be finite")
    cap = data["max_step_mm"]
    incomplete = bool(top.missed or top.blind)
    increase = 0.0 if incomplete else cap / 4
    layers = len(data["offsets_mm"])
    per_layer = "angles_deg" in data
    ring = data.get("form") == "ring"
    angles = data["angles_deg"] if per_layer else [data["angle_deg"]] * layers
    previous = data["steps_mm"] if per_layer else [data["step_mm"]] * layers
    steps, targets = list(previous), [None] * layers
    old = data["offsets_mm"]
    offsets = list(old)
    for layer in range(last + 1, layers):
        steps[layer], targets[layer] = layer_step(angles[layer], raw, previous[layer], cap, increase)
        offsets[layer] = 0.0 if layer < data["base_layers"] else offsets[layer - 1] + steps[layer]
    if ring:
        sign = 1.0 if data["direction"] == "outward" else -1.0
        radii = [data["diameter_mm"] / 2.0 + sign * offset for offset in offsets]
        _require_floor(radii, last, data["radius_floor_mm"])
    owners = _owners(toolpath.moves)
    deltas = [offsets[owner] - old[owner] if move.layer > last else 0.0
              for move, owner in zip(toolpath.moves, owners)]
    if ring:
        shifts = _ring_shifts(toolpath, owners, [sign * d for d in deltas], data["radii_mm"], data["plate_axes"])
    else:
        shifts = np.asarray(deltas)[:, None] * np.asarray(data["side_direction"])
    moved = [i for i, delta in enumerate(deltas) if delta]
    rise = np.zeros(len(deltas))
    sensed = isinstance(data.get("surface"), dict) and data["surface"].get("kind") == "sensed"
    provisional = set(data.get("provisional_layers", ()))
    if sensed:

        moves = toolpath.moves
        reseat = [bool(delta) or (move.layer > last and owner in provisional)
                  for move, owner, delta in zip(toolpath.moves, owners, deltas)]
        if any(reseat):
            from .sensed import follow_reseat

            moves, data["surface"] = follow_reseat(toolpath, data["surface"], shifts[:, :2],
                                                   reseat, owners, last, layers)
    elif moved and data.get("surface"):


        toolpath, deltas, shifts = _split_at_outline(toolpath, deltas, shifts, data["surface"])
        moved = [i for i, delta in enumerate(deltas) if delta]
        rise = np.zeros(len(deltas))


        rise[moved] = _surface_shift(data["surface"], [toolpath.moves[i] for i in moved], shifts[moved])
    if not sensed:
        moves = [replace(move, x=move.x + float(shift[0]), y=move.y + float(shift[1]),
                         z=move.z + float(shift[2] + lift), seat=move.seat + float(shift[2] + lift))
                 if delta else move
                 for move, delta, shift, lift in zip(toolpath.moves, deltas, shifts, rise)]
    if not per_layer:

        step, target = layer_step(data["angle_deg"], raw, data["step_mm"], cap, increase)
        report = dict(growth_raw_mm=raw, target_step_mm=target, step_mm=step, max_step_mm=cap,
                      angle_limit_deg=data["angle_deg"], incomplete_survey=incomplete)
        data.update(offsets_mm=offsets, offset_mm=offsets[-1], step_mm=step, last_adjustment=report)
    else:
        report = _per_layer_report(raw, cap, incomplete, last, angles, steps, targets)
        data.update(offsets_mm=offsets, offset_mm=offsets[-1], steps_mm=steps, step_mm=report["step_mm"])
        if ring:
            report.update(radii_mm=list(radii), min_radius_mm=min(radii), radius_floor_mm=data["radius_floor_mm"])
            data.update(radii_mm=radii, min_radius_mm=min(radii),
                        chord_sag_mm=max(r * (1.0 - cos(pi / n)) for r, n in zip(radii, data["segments"])))
        data["last_adjustment"] = report
    forecast = replace(toolpath, moves=moves, meta={**toolpath.meta, "overhang": data})
    if not defer_edge_check:
        limit = coverage(forecast) if coverage is not None else None
        forecast = check_edges(forecast, last=last, limit=limit, warnings=warnings)
    return forecast, report


def check_edges(toolpath, *, last, limit, warnings=None):


    follow = follows_growth(toolpath)
    if follow:
        data = dict(toolpath.meta["overhang"])
        layers = len(data["offsets_mm"])
    elif "edge_band" in toolpath.meta:
        data = toolpath.meta["edge_band"]
        layers = data.get("layers") if isinstance(data, dict) else None
        if type(layers) is not int or not max(move.layer for move in toolpath.moves) < layers <= 10000:
            raise ValueError("Auto cycle: the plate-edge record is invalid; Slice & check again")
    else:
        return toolpath
    moves = toolpath.moves
    sensed = isinstance(data.get("surface"), dict) and data["surface"].get("kind") == "sensed"
    if sensed:
        from .sensed import check_reseat

        previews, required = check_reseat(data["surface"], moves, last, layers, limit, follow=follow)
        where = "sensed plate, where its surface was never measured"
    elif "plate_edge" in data:


        previews, required = _require_inside_edge(data["plate_edge"], moves, last, layers, limit,
                                                  data.get("surface"), follow=follow)
        where = "plate"
    else:
        return toolpath
    meta = _held_after(toolpath.meta, data, moves, sensed, layers)
    if warnings is not None:
        warnings.extend(preview_warnings(previews, layers, required, where, follow))
    if not follow:
        return replace(toolpath, meta=meta)
    if previews["layers"]:
        data["provisional_layers"] = previews["layers"]
    else:
        data.pop("provisional_layers", None)
    return replace(toolpath, meta={**meta, "overhang": data})


def _held_after(meta, data, moves, sensed, layers):

    from .substrate import held_record

    points = []
    for i, move in enumerate(moves):
        if move.deposit:
            points.extend(point.target for point in ((moves[i - 1],) if i else ()) + (move,))
    points = np.asarray(points, float).reshape(-1, 3)
    if not len(points):
        return meta
    if sensed:
        from .sensed import SensedPlate

        plate = SensedPlate.from_follow_model(data["surface"], layers)[0]
        outside = plate._horizontal(points[:, :2] + plate.origin[:2])[0]
    else:
        plate, _ = _edge_plate(data["plate_edge"])
        outside = -plate._inner_distance(np.linalg.solve(plate.basis[:2, :2], points[:, :2].T).T)
    return held_record(meta, outside)


def _split_at_outline(toolpath, deltas, shifts, surface):


    from .substrate import Substrate

    plate = Substrate.from_surface_model(surface)
    axes = plate.basis[:2, :2]
    moves = toolpath.moves
    out, out_deltas, out_shifts, inserted = [], [], [], False
    for i, (move, delta, shift) in enumerate(zip(moves, deltas, shifts)):
        if i and delta and move.deposit:
            a, b = moves[i - 1], move
            a_new = np.array([a.x, a.y]) + (shifts[i - 1][:2] if deltas[i - 1] else 0.0)
            b_new = np.array([b.x, b.y]) + shift[:2]
            ts = plate.outline_crossings(np.linalg.solve(axes, a_new), np.linalg.solve(axes, b_new))
            for t in ts:
                old = np.array([[a.x, a.y], [b.x, b.y]], float)
                uv = np.linalg.solve(axes, old.T).T
                lift = plate.surface_lift(uv[:, 0], uv[:, 1])
                xy = old[0] + t * (old[1] - old[0])
                here = plate.surface_lift(*np.linalg.solve(axes, xy))
                rest = (a.seat - lift[0]) + t * ((b.seat - lift[1]) - (a.seat - lift[0]))
                slicer = (a.z - a.seat) + t * ((b.z - b.seat) - (a.z - a.seat))
                seat = float(rest + here)
                out.append(replace(b, x=float(xy[0]), y=float(xy[1]), z=float(slicer + seat), seat=seat))
                start_shift = shifts[i - 1] if deltas[i - 1] else np.zeros(3)
                out_shifts.append(start_shift + t * (shift - start_shift))
                out_deltas.append(delta)
                inserted = True
        out.append(move)
        out_deltas.append(delta)
        out_shifts.append(shift)
    if not inserted:
        return toolpath, deltas, shifts
    return replace(toolpath, moves=out), out_deltas, np.asarray(out_shifts)


def _require_floor(radii, last, floor):

    for layer in range(last + 1, len(radii)):
        if radii[layer] < floor:
            raise ValueError(f"Auto cycle: overhang ring layer {layer + 1} of {len(radii)} would weld at a "
                             f"{radii[layer]:.1f} mm radius, under its {floor:g} mm minimum, so the bead would "
                             "close the opening. Stop and inspect the part; re-slice with a smaller Maximum "
                             "lateral step or a larger Ring diameter")


def _per_layer_report(raw, cap, incomplete, last, angles, steps, targets):


    unprinted = range(last + 1, len(angles))
    steepest = max(unprinted, key=lambda k: abs(angles[k]), default=None)
    return dict(growth_raw_mm=raw,
                target_step_mm=0.0 if steepest is None else abs(targets[steepest]),
                step_mm=0.0 if steepest is None else abs(steps[steepest]), max_step_mm=cap,
                angle_limit_deg=0.0 if steepest is None else abs(angles[steepest]),
                incomplete_survey=incomplete, steepest_layer=steepest, first_forecast_layer=last + 1,
                angles_deg=list(angles), steps_mm=list(steps), target_steps_mm=list(targets))
