from __future__ import annotations

STEPS = ("setup", "prepare", "place", "review", "export")

GATES = STEPS + ("emit",)
LABELS = {"setup": "Setup", "prepare": "Part", "place": "Place", "review": "Review", "export": "Program",
          "emit": "Export"}
CELLS = ("lc50s", "hc10")


ALL_MODES = ("build", "guest", "unsaved")


RULES = (
    ("prepare", "build_open", "a named build", ("build",), None),
    ("prepare", "started_unsaved", "Choose Start without saving, or sign in to create a build", ("guest",), None),
    ("prepare", "started_unsaved", "a named build", ("unsaved",), None),
    ("prepare", "cell_chosen", "cell", ("build",), None),
    ("prepare", "material_wire", "material & wire", ("build",), None),
    ("prepare", "platter_answered", "platter setup", ("build",), None),
    ("prepare", "part_source", "a part source", ("guest", "unsaved"), None),
    ("place", "part_source", "a part source", None, None),
    ("place", "slice_checked", "a successful Slice & check", None, None),
    ("place", "part_current", "Changes need checking", None, None),


    ("place", "plate_registered", "plate registration", ("build",), ("lc50s",)),
    ("place", "plate_applied", "re-check (applies the saved plate registration)", ("build",), ("lc50s",)),

    ("review", "placement", "placement on the platter", None, None),
    ("review", "slice_checked", "a successful Slice & check", None, None),
    ("review", "all_current", "Changes need checking", None, None),

    ("emit", "verdict_ok", "a clear Review verdict", None, None),
    ("emit", "no_blocking", "clearance findings", None, None),
    ("emit", "registration_settled", "plate registration", None, None),
)


ACTIONS = {
    "a named build": ("Name the build in 1 Setup › Needed to start, then click Save draft in 1 Setup › Build session. "
                      "To try it without saving, go back to Builds and choose Start without saving."),
    "Choose Start without saving, or sign in to create a build":
        "Choose Start without saving, or sign in to create a build.",
    "cell": "Choose the cell in 1 Setup › Needed to start.",
    "material & wire": "Choose the filler and wire in 1 Setup › Needed to start.",
    "platter setup": "Say whether the training block is on the platter in 1 Setup › Needed to start.",
    "a part source": "Choose a part in 2 Part › Part source.",
    "a successful Slice & check": "Click Slice & check in 2 Part.",
    "Changes need checking": "You changed the build. Click Slice & check before moving on.",
    "plate registration": "Enter the plate corners in 1 Setup › Measured surface setup, then click Calculate & apply surface.",
    "re-check (applies the saved plate registration)": "Click Slice & check in 2 Part to apply the saved plate registration.",
    "placement on the platter": "Click Place & check in 3 Place.",
    "a clear Review verdict": "Check the build again until 4 Review shows no blocking findings.",
    "clearance findings": "Fix the blocking findings listed in 4 Review › Clearance findings.",
}


_CORNER_ROWS = tuple((rf"\bcorner {n}\b", (f"wbCorner{n}", f"wbTipGap{n}")) for n in range(1, 5))
ERROR_FIELDS = (


    (r"save the setup to keep the new|this build's pinned setup", ("setupList",)),
    (r"\boverhang step cap must", ("wbOverhangStepCap",)),


    (r"growth-following overhang requires",
     ("wbOverhangFollowGrowth", "wbStopStagger", "wbStartOffset", "wbReseam")),

    (r"\boverhang ring: layer \d+ of .* if auto follows measured growth",
     ("wbOverhangStepCap", "wbOverhangFollowGrowth", "wbOverhangDiameter", "wbOverhangAngle",
      "wbOverhangSchedule", "wbOverhangLayers", "wbOverhangDirection")),


    (r"\boverhang ring: layer \d+ of", ("wbOverhangDiameter", "wbOverhangAngle", "wbOverhangSchedule",
                                       "wbOverhangLayers", "wbOverhangDirection")),
    (r"\bangle schedule:", ("wbOverhangSchedule", "wbOverhangLayers", "wbOverhangBase")),
    (r"\bring direction: choose", ("wbOverhangDirection",)),
    (r"\boverhang ring seam", ("wbSeam",)),
    (r"\boverhang ring .* must be finite and positive", ("wbOverhangDiameter", "wbBead", "wbLh", "wbTravel")),
    (r"\boverhang base layers must", ("wbOverhangBase", "wbOverhangLayers")),
    (r"\boverhang layers must", ("wbOverhangLayers",)),
    (r"\boverhang angle must", ("wbOverhangAngle",)),
    (r"\boverhang .* must be finite and positive", ("wbOverhangLength", "wbLh", "wbTravel")),


    (r"\bbop bead .*(?:edge margin|space left at the plate edges)", ("wbBopMargin", "wbBopBeadLength", "wbBopLength", "wbBopWidth")),
    (r"\bbop (?:layout|bead)\b", ("wbBopRows", "wbBopPerRow", "wbBopBeadLength", "wbBopPitch",
                                  "wbBopRowSpacing", "wbBopAngles", "wbBopStart")),

    (r"would fit turned 90 degrees", ("wbYaw",)),

    (r"too big for this plate", ("wbShape", "stlFile")),

    (r"footprint crosses the substrate edge margin|space left at the plate edges by|move or rotate it",
     ("wbOx", "wbOy", "wbYaw", "wbSubstrateMargin", "wbBopMargin")),
    (r"footprint does not fit", ("wbOx", "wbOy", "wbYaw")),
    (r"substrate offsets|placement correction|adjust its nominal placement", ("wbOx", "wbOy")),
    (r"place on face|lay_flat|flat face|face could not be seated|part orientation", ("wbRotX", "wbRotY")),


    (r"layer touch|layer history|saved touch history|auto cycles?\b|sensed path|from this sense job|search window|no station touched|"
     r"\blayer \d+ sense\b|nothing above it to re-seat|no weld pass on this layer|layer to sense|"
     r"weld moves to sense|one sense job covers|stop and inspect the part|clean the layer and touch it again|"
     r"latest measured top|the measured top must be|measured-layer coverage|sense results must fit", ("wbLayerSense",)),


    (r"requires the lc50s cell|need the lc50s cell|aw-hc preview requires the cell", ("wbCellProfile",)),
    (r"contact-tip-to-tool-0|tool 0 tip distance|tool 0 offset", ("wbTool0TipOffset",)),
    (r"perpendicular to the substrate, vertical, or along the torch", ("wbSubstrateGapDirection",)),
    *_CORNER_ROWS,
    (r"plate thickness|substrate thickness", ("wbSub",)),
    (r"\bsensed\b|\bsense (?:job|points)\b|plate sense|touch stations?\b|its own station|triangulat|"
     r"smooth (?:fit|trend)|fitted surface|narrow pit|\bfacet\b|pulse values", ("wbSenseFit",)),
    (r"registration|\bcorners?\b|fitted plane|contact-tip (?:readings|measurements)|substrate tilt|"
     r"level the plate", ("wbCorner1",)),
    (r"hc cleaner", ("wbHcCleaner",)),
    (r"fixture must be", ("wbFixture",)),
    (r"\bfiller: choose|\bwire metal: choose", ("wbFiller",)),
    (r"weld contact-tip distance must match", ("wbCtwd",)),

    (r"unreachable tcp", ("wbShape", "wbOx", "wbOy")),
    (r"layer height|increase the bead height", ("wbLh",)),
    (r"stl units|check the units|units in the 3d file|units of the 3d file", ("wbUnits",)),
    (r"\bstl\b|slice a part|\bmesh\b|library sample|editor source", ("stlFile", "wbShape")),
    (r"\bornl\b", ("wbSlicer",)),
    (r"interleaved copies", ("wbCopies",)),
    (r"\bcop(?:y|ies) \d+\b", ("wbCopySpacing", "wbCopies")),
    (r"registered substrate placement supports one", ("wbShape",)),
    (r"wall thickness, bead width|stepover fraction", ("wbWallThickness", "wbBead", "wbStepoverTarget")),
    (r"fitted range .*measure the bead|bead width and height", ("wbBead", "wbLh")),
    (r"bead order must be", ("wbBeadOrder",)),
    (r"thermal (?:response )?profile", ("thermalFile", "wbThermal")),
    (r"interpass simulation|thermal scenario", ("wbThermal",)),
    (r"cooling policy|cooling plan", ("wbCooling",)),
    (r"\bweld ctwd\b|tip-to-part distance while welding", ("wbCtwd",)),

    (r"repair must be", ("wbRepair",)),
)


def error_fields() -> tuple:

    import re

    from .studio import NUMERIC_LIMITS

    exact = tuple((re.escape(message), (control,))
                  for control, _low, _high, message in NUMERIC_LIMITS.values())
    return exact + ERROR_FIELDS


UNMATCHED_STEP = "place"


SETUP_FIELDS = {"cell_chosen": ("wbCellProfile", ("cell_profile",)),
                "material_wire": ("wbFiller wbWire", ("filler", "wire")),
                "platter_answered": ("wbFixture", ("fixture",))}


def mode_for(meta: dict) -> str:
    if meta.get("build_id"):
        return "build"
    return "guest" if str(meta.get("workspace") or "").startswith("guest-") else "unsaved"


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _saved_draft(meta: dict) -> dict:

    saved = meta.get("saved_build")
    try:
        draft = saved["record"]["data"]["draft"]["normalized"]
    except (KeyError, TypeError):
        return {}
    return draft if isinstance(draft, dict) else {}


def facts(state: dict) -> dict:


    meta = state.get("meta") or {}
    params = meta.get("params") or {}
    draft = _saved_draft(meta)
    source = params if params else draft
    profile = meta.get("cell_profile") if isinstance(meta.get("cell_profile"), dict) else {}
    checked = meta.get("clearance_checked") is True


    sliced = bool(params) and (checked or bool(profile.get("planning_only")))
    blocking = any(bool(v.get("blocking")) for v in state.get("violations") or [] if isinstance(v, dict))
    pending = bool(meta.get("registration_pending"))
    registered = meta.get("substrate") is not None and not pending
    saved_registration = bool(_text(draft.get("substrate_registration"))) and not params
    known = sorted(fact for fact, (_field, keys) in SETUP_FIELDS.items() if all(key in source for key in keys))
    return {
        "cell": _text(source.get("cell_profile")),
        "known": known,
        "build_open": bool(meta.get("build_id")),
        "started_unsaved": False,
        "cell_chosen": source.get("cell_profile") in CELLS,
        "material_wire": all(_text(source.get(key)) for key in ("filler", "wire")),
        "platter_answered": _text(source.get("fixture")) in ("0", "1"),
        "part_source": bool(meta.get("stl") or source.get("kind") or source.get("shape") or source.get("library")),
        "slice_checked": sliced,
        "part_current": True,

        "plate_registered": registered or saved_registration,
        "plate_applied": registered or not saved_registration,
        "placement": bool(meta.get("placement")),
        "no_blocking": not blocking,
        "all_current": True,
        "verdict_ok": checked and not blocking and not pending,
        "registration_settled": not pending,
    }


def evaluate(fact_values: dict, mode: str, rules=RULES) -> dict:


    cell = fact_values.get("cell") or ""
    gates, earlier = {}, None
    for step in GATES:
        missing = []
        for target, fact, label, modes, cells in rules:
            if target != step or (modes is not None and mode not in modes):
                continue
            if cells is not None and cell not in cells:
                continue
            if not fact_values.get(fact) and label not in missing:
                missing.append(label)
        gates[step] = {"ok": not missing and earlier is None, "missing": missing, "after": earlier}
        if missing and earlier is None:
            earlier = step
    return gates


def step_gates(state: dict) -> dict:

    meta = state.get("meta") or {}
    return evaluate(facts(state), mode_for(meta))


def basis(state: dict) -> dict:

    return {"mode": mode_for(state.get("meta") or {}), "facts": facts(state),
            "rules": [list(row[:3]) + [None if row[3] is None else list(row[3]),
                                       None if row[4] is None else list(row[4])] for row in RULES],
            "actions": dict(ACTIONS),
            "error_fields": [[pattern, list(fields)] for pattern, fields in error_fields()],
            "unmatched_step": UNMATCHED_STEP,
            "setup_fields": {fact: field.split() for fact, (field, _keys) in SETUP_FIELDS.items()},
            "labels": dict(LABELS)}


def embed(state: dict) -> dict:

    gates = step_gates(state)
    state["meta"]["step_gates"] = gates
    state["meta"]["step_gate_basis"] = basis(state)
    return gates
