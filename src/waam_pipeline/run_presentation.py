from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

from . import runs
from .job_archive import safe_read

SCHEMA = "run-presentation/1"
MAX_BYTES = 12288
_FIELDS = {"schema", "workspace", "run", "owner_display", "description", "updated_by", "updated_at"}


def _text(value, label, maximum, *, multiline=False, required=False):
    if (not isinstance(value, str) or len(value) > maximum
            or any(ord(char) < 32 and not (multiline and char == "\n") for char in value)
            or "\x7f" in value or (required and not value.strip())):
        raise ValueError(f"Invalid {label}.")
    return value.strip()


def _path(root, workspace, run_id):
    runs._workspace(workspace)
    runs._run_id(run_id)
    path = Path(root).absolute() / "_run-presentation" / workspace / f"{run_id}.json"
    runs._no_links(path)
    return path


def _validate(value, workspace, run_id):
    if (not isinstance(value, dict) or not _FIELDS <= set(value) <= _FIELDS | {"actor_display"}
            or value["schema"] != SCHEMA
            or value["workspace"] != workspace or value["run"] != run_id):
        raise ValueError("Run presentation identity differs.")
    _text(value["owner_display"], "owner label", 320)
    _text(value["description"], "description", 2000, multiline=True)
    _text(value["updated_by"], "change author", 320, required=True)
    aliases = value.get("actor_display", {})
    if not isinstance(aliases, dict) or len(aliases) > 16:
        raise ValueError("At most 16 explicit audit captions are allowed.")
    for actor, label in aliases.items():
        _text(actor, "audit actor", 320, required=True)
        _text(label, "audit caption", 80, required=True)
    timestamp = _text(value["updated_at"], "change timestamp", 64, required=True)
    stamp = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Presentation changes need a zoned timestamp.")
    return value


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate presentation field.")
    return value


def read(root, workspace, run_id):

    try:
        body = safe_read(_path(root, workspace, run_id), MAX_BYTES)
        return _validate(json.loads(body, object_pairs_hook=_object), workspace, run_id)
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def owner(record):

    label = record.get("owner_display")
    try:
        label = _text(label, "owner label", 320)
    except ValueError:
        label = ""
    return label or str(record.get("operator") or record.get("owner") or "").strip()


def decorate(root, record, *, audit=False):

    return apply(record, read(root, record.get("workspace"), record.get("run")), audit=audit)


def apply(record, labels, *, audit=False):

    result = dict(record)
    result.pop("owner_display", None)
    result.pop("description", None)
    if isinstance(record.get("audit"), list):
        result["audit"] = [{key: value for key, value in entry.items() if key != "display_actor"}
                           if isinstance(entry, dict) else entry for entry in record["audit"]]
    try:
        _validate(labels, record.get("workspace"), record.get("run"))
        result.update(owner_display=labels["owner_display"], description=labels["description"])
        if audit and isinstance(record.get("audit"), list):
            aliases = labels.get("actor_display", {})
            for entry in result["audit"]:
                if not isinstance(entry, dict):
                    continue
                actor = entry.get("by") or entry.get("actor")
                if isinstance(actor, str) and actor in aliases:
                    entry["display_actor"] = aliases[actor]
    except (ValueError, TypeError):
        pass
    return result


def write(root, workspace, run_id, *, owner_display="", description="", actor_display=None, by, now=None):

    value = {"schema": SCHEMA, "workspace": workspace, "run": run_id,
             "owner_display": _text(owner_display, "owner label", 320),
             "description": _text(description, "description", 2000, multiline=True),
             "actor_display": {} if actor_display is None else actor_display,
             "updated_by": _text(by, "change author", 320, required=True),
             "updated_at": runs._now(now).isoformat()}
    _validate(value, workspace, run_id)
    body = runs._json(value)
    if len(body) > MAX_BYTES:
        raise ValueError("Run presentation is too large.")
    path = _path(root, workspace, run_id)
    with runs._lock(workspace, root):
        runs._record(root, workspace, run_id)
        runs._atomic(path, body)
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description="Set display labels without changing a run's ownership or evidence.")
    parser.add_argument("--saves", type=Path, required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--owner-display", default="")
    parser.add_argument("--description", default="")
    parser.add_argument("--actor-display", action="append", default=[], metavar="ACTOR=LABEL",
                        help="Explicit caption for a recorded maintenance actor (repeat for each actor)")
    parser.add_argument("--by", required=True, help="Account or maintenance actor recording this change")
    args = parser.parse_args(argv)
    aliases = {}
    for value in args.actor_display:
        actor, separator, label = value.partition("=")
        if not separator or actor in aliases:
            parser.error("Each audit caption needs one unique ACTOR=LABEL pair.")
        aliases[actor] = label
    write(args.saves, args.workspace, args.run, owner_display=args.owner_display,
          description=args.description, actor_display=aliases, by=args.by)
    print("Run display labels saved; ownership and archived evidence are unchanged.")


if __name__ == "__main__":
    main()
