from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import hashlib
import hmac
import json
import math
import re

from . import run_log_store, run_workbooks, runs

SEPARATOR = "\x1f"
RUN_FIELDS = run_log_store._REPORT_RUN_FIELDS
LAYER_PUSH_FIELDS = ("layer", "pass", "unit", "pre_weld", "readings", "park_travel_s_est", "height_mm",
                     "height_source", "width_mm", "current_a", "voltage_v", "note")
TEMPERATURE_PUSH_FIELDS = ("value", "unit", "stage", "note", "cycle")
FIELDS = {
    "runs": RUN_FIELDS,
    "layers": ("run", *LAYER_PUSH_FIELDS, "at"),
    "cooling": ("run", "layer", "pass", "seconds", "value", "unit", "at"),
    "temperatures": ("run", "observation", *TEMPERATURE_PUSH_FIELDS, "at"),
    "packets": ("serial", "status", "run", "reserved", "units", "layers", "pages", "issued_by", "issued_at",
                "bound_at", "voided_at"),
}
PUSH_FIELDS = {"layers": LAYER_PUSH_FIELDS, "temperatures": TEMPERATURE_PUSH_FIELDS}
KEYS = {"runs": ("run",), "layers": ("run", "layer", "pass"), "cooling": ("run", "layer", "pass", "seconds"),
        "temperatures": ("run", "observation"), "packets": ("serial",)}
MAX_VERIFY_ROWS = 5000
MAX_PUSH_ROWS = 400
MAX_TEXT = 4000
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_WHOLE = re.compile(r"0|[1-9][0-9]{0,18}")
_ROW_NAME = re.compile(r"(0|[1-9][0-9]{0,18}):((?:[1-9][0-9]{0,18})?)")


class Unavailable(run_log_store.CatalogError):
    pass


class Unconfirmed(run_log_store.CatalogError):
    pass


@contextmanager
def _faults(kind):


    try:
        yield
    except (Unavailable, Unconfirmed, run_log_store.ConflictError):
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise kind(f"{type(exc).__name__} in the run archive, catalog or workbook registry") from exc


def float_text(value) -> str:

    value = float(value)
    if not math.isfinite(value):
        raise ValueError("not a finite number")
    if value == 0:
        return "0"
    text = repr(value)
    return text[:-2] if text.endswith(".0") else text


def value_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        raise ValueError("booleans have no sync text")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return float_text(value)
    if isinstance(value, str):
        return value
    raise ValueError("a value without sync text")


def readings_text(readings) -> str:

    if not readings:
        return ""
    if not isinstance(readings, dict):
        raise ValueError("readings must be an object")
    items = sorted((float(seconds), value) for seconds, value in readings.items())
    return ";".join(f"{float_text(seconds)}={float_text(value)}" for seconds, value in items)


def canonical_text(fields, texts) -> str:
    fields, texts = tuple(fields), tuple(texts)
    if len(fields) != len(texts) or not all(isinstance(text, str) for text in texts):
        raise ValueError("a row is one text per field")
    return SEPARATOR.join(f"{field}={text}" for field, text in zip(fields, texts))


def row_hash(fields, texts) -> str:
    return hashlib.sha256(canonical_text(fields, texts).encode("utf-8")).hexdigest()


def _row(dataset: str, texts: list[str]) -> dict:
    fields = FIELDS[dataset]
    named = dict(zip(fields, texts))
    return {"key": "|".join(named[part] for part in KEYS[dataset]), "values": texts,
            "row_sha256": row_hash(fields, texts)}


def layer_texts(run: str, row: dict) -> list[str]:
    return [run, value_text(row["layer"]), value_text(row.get("pass")), value_text(row["unit"]),
            value_text(row.get("pre_weld")), readings_text(row.get("readings")),
            *(value_text(row.get(field)) for field in LAYER_PUSH_FIELDS[5:]), value_text(row.get("at"))]


def temperature_texts(run: str, observation: int, row: dict) -> list[str]:
    return [run, value_text(observation), *(value_text(row.get(field)) for field in TEMPERATURE_PUSH_FIELDS),
            value_text(row.get("at"))]


def _dataset(value) -> str:
    if not isinstance(value, str) or value not in FIELDS:
        raise ValueError("Choose dataset runs, layers, cooling, temperatures or packets.")
    return value


def _texts(dataset: str, rows: list[dict]):
    for row in rows:
        if dataset == "runs":
            yield [value_text(row[field]) for field in RUN_FIELDS]
        elif dataset in ("layers", "cooling"):
            item = json.loads(row["source_json"])
            texts = layer_texts(row["run"], item)
            if dataset == "layers":
                yield texts
                continue
            readings = item.get("readings") or {}
            for seconds, value in sorted((float(key), value) for key, value in readings.items()):
                yield [*texts[:3], float_text(seconds), float_text(value), texts[3], texts[-1]]
        elif dataset == "temperatures":
            yield temperature_texts(row["run"], row["observation"], row)
        else:
            yield [value_text(row[field]) for field in FIELDS["packets"]]


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def pull(root, account: str, dataset) -> dict:


    account = run_log_store._actor(account)
    dataset = _dataset(dataset)
    with _faults(Unavailable):
        rows, revisions = run_log_store.sync_rows(root, account, dataset)
        built = [_row(dataset, texts) for texts in _texts(dataset, rows)]
    result = {"dataset": dataset, "fields": list(FIELDS[dataset]), "rows": built, "revisions": revisions,
              "server_time": _now()}
    if dataset in PUSH_FIELDS:
        result["push_fields"] = list(PUSH_FIELDS[dataset])
    return result


def verify(root, account: str, obj: dict) -> dict:

    if not isinstance(obj, dict) or set(obj) != {"dataset", "rows"}:
        raise ValueError("Verify takes dataset and rows only.")
    dataset = _dataset(obj["dataset"])
    rows = obj["rows"]
    if not isinstance(rows, list) or len(rows) > MAX_VERIFY_ROWS:
        raise ValueError(f"Verify takes a list of at most {MAX_VERIFY_ROWS} rows.")
    sent = {}
    for index, row in enumerate(rows, 1):
        if (not isinstance(row, dict) or set(row) != {"key", "row_sha256"} or not isinstance(row["key"], str)
                or not 0 < len(row["key"]) <= 512 or not isinstance(row["row_sha256"], str)
                or not run_workbooks.SHA256_RE.fullmatch(row["row_sha256"])):
            raise ValueError(f"Verify row {index}: send key and row_sha256 (64 lowercase hex) only.")
        if row["key"] in sent:
            raise ValueError(f"Verify row {index}: its key was already sent.")
        sent[row["key"]] = row["row_sha256"]
    server = {row["key"]: row["row_sha256"] for row in pull(root, account, dataset)["rows"]}
    result = {"dataset": dataset, "matching": [], "differing": [], "missing_on_server": []}
    for key, digest in sent.items():
        if key not in server:
            result["missing_on_server"].append(key)
        else:
            result["matching" if hmac.compare_digest(server[key], digest) else "differing"].append(key)
    result["missing_in_workbook"] = [key for key in server if key not in sent]
    return result


def _number(text: str, label: str, *, optional: bool = True) -> float | None:
    if text == "" and optional:
        return None
    if len(text) > 40 or not _NUMBER.fullmatch(text):
        raise ValueError(f"{label} is not a number in the sync format (digits, one '.', no commas or spaces).")
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{label} is out of range.")
    return value + 0.0


def _whole(text: str, label: str, *, optional: bool = False) -> int | None:
    if text == "" and optional:
        return None
    if not _WHOLE.fullmatch(text):
        raise ValueError(f"{label} must be a whole number written in digits.")
    return int(text)


def _readings(text: str, label: str) -> dict[str, float]:
    if text == "":
        return {}
    readings = {}
    for item in text.split(";"):
        seconds, separator, value = item.partition("=")
        if not separator:
            raise ValueError(f"{label} readings are <seconds>=<value> pairs separated by ';'.")
        elapsed = _number(seconds, f"{label} reading time", optional=False)
        if elapsed < 0:
            raise ValueError(f"{label} reading times must be 0..7200 s.")
        key = float_text(elapsed)
        if key in readings:
            raise ValueError(f"{label} has two readings at one time.")
        readings[key] = _number(value, f"{label} reading", optional=False)
    return readings


def _values(row, fields: tuple[str, ...], label: str) -> list[str]:
    if not isinstance(row, dict) or set(row) != {"values", "row_sha256"}:
        raise ValueError(f"{label}: send values and row_sha256 only.")
    values = row["values"]
    if not isinstance(values, dict) or set(values) != set(fields):
        raise ValueError(f"{label}: values must be exactly {', '.join(fields)}.")
    texts = [values[field] for field in fields]

    if not all(isinstance(text, str) and len(text) <= MAX_TEXT and "\x00" not in text for text in texts):
        raise ValueError(f"{label}: every value is text without a NUL character.")
    try:
        computed = row_hash(fields, texts)
    except UnicodeEncodeError:
        raise ValueError(f"{label}: a value is not valid Unicode text.") from None
    digest = row["row_sha256"]

    if (not isinstance(digest, str) or not run_workbooks.SHA256_RE.fullmatch(digest)
            or not hmac.compare_digest(computed, digest)):
        raise ValueError(f"{label}: row_sha256 does not match its values; nothing was saved.")
    return texts


def _layer(texts: list[str], label: str, moment) -> tuple[dict, dict]:
    named = dict(zip(LAYER_PUSH_FIELDS, texts))
    row = {"layer": _whole(named["layer"], f"{label} layer"),
           "pass": _whole(named["pass"], f"{label} pass", optional=True),
           "unit": named["unit"], "readings": _readings(named["readings"], label),
           "height_source": named["height_source"] or None, "note": named["note"]}
    for field in ("pre_weld", "park_travel_s_est", "height_mm", "width_mm", "current_a", "voltage_v"):
        row[field] = _number(named[field], f"{label} {field}")
    try:
        return row, runs.layer_item(row, moment)
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}") from None


def _temperature(texts: list[str], label: str, moment) -> dict:
    named = dict(zip(TEMPERATURE_PUSH_FIELDS, texts))
    fields = {"value": _number(named["value"], f"{label} value", optional=False), "unit": named["unit"],
              "stage": named["stage"], "note": named["note"],
              "cycle": _whole(named["cycle"], f"{label} cycle", optional=True)}
    try:
        runs.temperature_item(**fields, now=moment)
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}") from None
    return fields


def _row_name(layer: int, pass_number: int | None) -> str:
    return f"layer {layer} pass {'all' if pass_number is None else pass_number}"


def push(root, account: str, copy: dict, obj: dict, *, now=None) -> dict:


    account = run_log_store._actor(account)
    allowed = {"push_id", "run", "revision", "layers", "temperatures", "replace_rows"}
    if not isinstance(obj, dict) or set(obj) - allowed or not {"push_id", "run", "revision"} <= set(obj):
        raise ValueError("A push takes push_id, run, revision, layers, temperatures and replace_rows.")
    push_id, run, revision = obj["push_id"], obj["run"], obj["revision"]
    if not isinstance(push_id, str) or not run_workbooks.PUSH_ID_RE.fullmatch(push_id):
        raise ValueError("push_id is a new uuid4 in 32 lowercase hex digits.")
    from . import human_log_compat, human_log_ingest, record_store
    if human_log_compat.enabled() and isinstance(run, str) and run.startswith("log_"):
        record_store._uuid(run, "log_")
    else:
        runs._run_id(run)
    layers, temperatures = obj.get("layers", []), obj.get("temperatures", [])
    replace_rows = obj.get("replace_rows", [])
    if not all(isinstance(item, list) for item in (layers, temperatures, replace_rows)):
        raise ValueError("layers, temperatures and replace_rows are lists.")
    if not 0 < len(layers) + len(temperatures) <= MAX_PUSH_ROWS:
        raise ValueError(f"A push holds 1 to {MAX_PUSH_ROWS} rows.")
    if len(replace_rows) > MAX_PUSH_ROWS or not all(
            isinstance(item, str) and _ROW_NAME.fullmatch(item) for item in replace_rows):
        raise ValueError("replace_rows names rows as '<layer>:<pass>' (pass blank for the whole layer).")
    replace = {(int(match[1]), int(match[2]) if match[2] else None)
               for match in map(_ROW_NAME.fullmatch, replace_rows)}
    request_sha256 = hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
    moment = runs._now(now)
    layer_rows, items = [], []
    for index, row in enumerate(layers, 1):
        label = f"Layer row {index}"
        texts = _values(row, LAYER_PUSH_FIELDS, label)
        fields, item = _layer(texts, label, moment)
        layer_rows.append((fields, row["row_sha256"]))
        items.append(item)
    temperature_rows = []
    for index, row in enumerate(temperatures, 1):
        label = f"Temperature row {index}"
        texts = _values(row, TEMPERATURE_PUSH_FIELDS, label)
        temperature_rows.append((_temperature(texts, label, moment), row["row_sha256"]))
    pairs = [(row["layer"], row["pass"]) for row, _ in layer_rows]
    if len(set(pairs)) != len(pairs):
        raise ValueError("A push names the same layer and pass twice.")
    if human_log_compat.enabled():
        return human_log_ingest.excel(root, account, copy, obj, layer_rows, items, temperature_rows, replace, moment, request_sha256)
    with run_log_store._CATALOG_LOCK:
        with _faults(Unavailable):
            replay = run_workbooks.push_replay(root, copy["workbook_id"], push_id, request_sha256)
        if replay is not None:
            return {**replay, "replayed": True}
        with _faults(Unavailable):
            workspace = run_log_store.run_workspace(root, run)
        if workspace is None:
            raise FileNotFoundError("Run not found.")
        with runs._lock(workspace, root):
            with _faults(Unavailable):
                record, current = run_log_store._read(root, workspace, run)
            if revision != current:
                raise run_log_store.ConflictError("This run changed since your workbook pulled it. Pull first, "
                                                  "then push again.")
            with _faults(Unavailable):
                finished = record["status"] != "open" or runs._sealed(root, workspace, record)
                saved = {(row["layer"], row.get("pass")): row for row in runs.layer_log(record)}
            if finished:
                raise run_log_store.ConflictError("This run is finished; a finished run cannot change.")
            if not runs.takes_entries(root, workspace, run):
                raise run_log_store.ConflictError("This run no longer accepts entries; it cannot take new "
                                                  "measurements.")

            clashes = [pair for pair, item in zip(pairs, items) if pair in saved and pair not in replace
                       and not runs.same_layer_values(saved[pair], runs.keep_unpushed(saved[pair], item))]
            if clashes:
                raise run_log_store.ConflictError(
                    "These rows already have saved measurements: " + ", ".join(_row_name(*pair) for pair in clashes)
                    + ". Pull them, or list them in replace_rows to overwrite them.")
            provenance = {"source": "excel", "workbook": copy["workbook_id"], "release": copy["release"],
                          "code_sha256": copy["code_sha256"], "push": push_id, "pushed_by": account,
                          "pushed_at": moment.isoformat()}
            first = len(record.get("temperatures") or [])
            runs.add_excel_push(
                root, workspace, run, now=moment, audit_actor=account,
                layers=[(row, {**provenance, "row_sha256": digest}) for row, digest in layer_rows],
                temperatures=temperature_rows,
                push={"workbook": copy["workbook_id"], "release": copy["release"],
                      "code_sha256": copy["code_sha256"], "push_id": push_id})
            with _faults(Unconfirmed):
                record, revision = run_log_store._read(root, workspace, run)
        with _faults(Unconfirmed):
            stored = {(row["layer"], row.get("pass")): row for row in runs.layer_log(record)}
            echo = [{"dataset": "layers", **_row("layers", layer_texts(run, stored[pair]))} for pair in pairs]
            echo += [{"dataset": "temperatures", **_row("temperatures", temperature_texts(run, number, item))}
                     for number, item in enumerate(record["temperatures"][first:], first)]
            result = {"run": run, "revision": revision, "rows": echo}
            run_workbooks.record_push(root, copy["workbook_id"], push_id, request_sha256, result)
            if revision != current:
                run_log_store._refresh_after_write(root)
    return result
