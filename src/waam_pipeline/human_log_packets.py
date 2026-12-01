from __future__ import annotations

from . import human_log_compat as compat, run_packets as packets, runs


def issue(root, actor, identity, *, layers, units, first_layer, admin, key_path, now):
    service = compat.service_for(root, actor)
    value = compat.resolve(service, actor, identity)
    current = compat.projection(service, actor, value)
    workspace = value.ref.workspace
    planned, tables = packets._planned(root, workspace, current)
    record, key = packets._allocate(root, actor, run=current["run"], rows=packets._rows(planned, first_layer, layers),
        setup=packets._setup(root, workspace, current, units), general=packets._general(root, workspace, current, units),
        test_job=packets._test_job(root, workspace, current), plan=packets.plan_summary(planned, tables),
        units=units, first_layer=first_layer, layers=layers, key_path=key_path, moment=runs._now(now))
    try:
        body = packets._render(record, key)
        service._get(actor, value.ref)
        packets._publish(root, record, body)
    finally:
        with packets._LOCK:
            packets._PENDING.pop(record["serial"], None)
    packets._refresh_after_write(root)
    return packets._public(record, can_void=admin or current["operator"] == actor)


def bind(root, actor, page, identity, *, key_path, admin=False, now=None):
    service = compat.service_for(root, actor)
    keyring = packets.load_keyring(key_path)
    serial = packets._serial(page.serial)
    with service.store._boundary():
        current = compat.resolve(service, actor, identity)
        alias = compat.projection(service, actor, current)["run"]
        with packets._registry_lock(root):
            record = packets._registered(root, serial)
            packets._proven(record, page, keyring)
            belongs = packets._belongs(record)
            if belongs is not None and compat.resolve(service, actor, belongs).ref != current.ref:
                raise packets.PacketError("This packet belongs to another log.")
            for value in service.all(actor):
                if value.ref != current.ref and any(item["serial"] == serial for item in value.record["data"]["human"].get("packets", [])):
                    raise packets.PacketError("This packet is already bound to another log.")
            entry = next((item for item in current.record["data"]["human"].get("packets", []) if item["serial"] == serial), None)
            if entry is None:
                entry = {"serial": serial, "nonce": record["nonce"], "reserved": record["reserved"],
                    "form": record["form"], "rev": record["rev"], "layout": record["layout"], "units": record["units"],
                    "pages": record["pages"], "pdf_sha256": record["pdf"]["sha256"],
                    "bound_at": runs._now(now).isoformat(), "bound_by": actor}
                op = compat.operation(actor, current.ref.id, serial, "packet-bind", {})
                service.import_entries(actor, op, current.ref, current.sha256, "packet-bind", {"serial": serial},
                                       lambda data: data["human"].setdefault("packets", []).append(entry))
            if (entry["nonce"], entry["pdf_sha256"]) != (record["nonce"], record["pdf"]["sha256"]):
                raise packets.PacketError("Packet binding evidence differs from the signed original.")
            if record["status"] != "bound":
                record.update(status="bound", bound_run=alias, bound_at=entry["bound_at"], bound_by=entry["bound_by"])
                record["history"].append({"action": "bind", "by": entry["bound_by"], "at": entry["bound_at"], "run": alias})
                runs._atomic(packets._path(root, serial, ".json"), runs._json(record))
    packets._refresh_after_write(root)
    return packets._public(record)
