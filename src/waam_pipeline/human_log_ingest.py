from __future__ import annotations

from . import human_log_compat as compat, record_store as records, run_log_store, run_workbooks, runs


def excel(root, actor, copy, obj, layer_rows, items, temperature_rows, replace, moment, request_sha):

    from . import run_workbook_sync as sync
    run, push_id = obj["run"], obj["push_id"]
    replay = run_workbooks.push_replay(root, copy["workbook_id"], push_id, request_sha)
    if replay is not None:
        return {**replay, "replayed": True}
    service = compat.service_for(root, actor)
    current = compat.resolve(service, actor, run)
    op = compat.operation(actor, copy["workbook_id"], push_id, "excel-push", {})
    pairs = [(row["layer"], row.get("pass")) for row, _ in layer_rows]
    provenance = {"source": "excel", "workbook": copy["workbook_id"], "release": copy["release"],
                  "code_sha256": copy["code_sha256"], "push": push_id, "pushed_by": actor, "pushed_at": moment.isoformat()}
    def compute(data):
        human = data["human"]
        saved = {(row["layer"], row.get("pass")): row for row in human["layer_log"]}
        clashes = [pair for pair, item in zip(pairs, items) if pair in saved and pair not in replace
                   and not runs.same_layer_values(saved[pair], runs.keep_unpushed(saved[pair], item))]
        if clashes:
            raise run_log_store.ConflictError("Pull the changed rows or explicitly confirm their replacement: " +
                                               ", ".join(sync._row_name(*pair) for pair in clashes))
        for item, (_, digest) in zip(items, layer_rows):
            previous = saved.get((item["layer"], item.get("pass")))
            merged = runs.keep_unpushed(previous, item)
            if previous is None or not runs.same_layer_values(previous, merged):
                source = runs._provenance({**provenance, "row_sha256": digest}, "excel")
                runs._upsert_layer(human["layer_log"], merged, source)
        human["temperatures"].extend(runs.temperature_item(**fields, now=moment) for fields, _ in temperature_rows)
    try:
        committed = service.import_entries(actor, op, current.ref, obj["revision"], "excel-push", obj, compute)
    except records.Conflict as exc:
        raise run_log_store.ConflictError(str(exc)) from None
    record = compat.projection(service, actor, committed)
    saved = {(row["layer"], row.get("pass")): row for row in record["layer_log"]}
    first = len(record["temperatures"]) - len(temperature_rows)
    echo = [{"dataset": "layers", **sync._row("layers", sync.layer_texts(run, saved[pair]))} for pair in pairs]
    echo += [{"dataset": "temperatures", **sync._row("temperatures", sync.temperature_texts(run, number, item))}
             for number, item in enumerate(record["temperatures"][first:], first)]
    result = {"run": run, "revision": committed.sha256, "rows": echo}
    run_workbooks.record_push(root, copy["workbook_id"], push_id, request_sha, result)
    return result


def scan(root, actor, identity, revision, draft, page, packet_page, reviewed, body, extension,
         *, values, acknowledged, replace, replace_rows, note, admin, key_path, moment):
    from . import human_log_packets, run_packets as packets
    service = compat.service_for(root, actor)
    current = compat.resolve(service, actor, identity)
    payload = {"draft": draft["id"], "page": page["page"], "values": values, "acknowledged": acknowledged,
               "replace": replace, "replace_rows": list(replace_rows), "note": note, "source_sha256": draft["source"]["sha256"]}
    op = compat.operation(actor, draft["id"], revision, "scan-page", {"page": page["page"]})
    name = page["serial"] + "-scan" + extension
    attached = "asset-" + records._sha(body) + "-" + name
    with service.store._boundary(), packets._registry_lock(root):
        packet = packets._registered(root, page["serial"])
        packets._proven(packet, packet_page, packets.load_keyring(key_path))
        belongs = packets._belongs(packet)
        if belongs is not None and compat.resolve(service, actor, belongs).ref != current.ref:
            raise packets.PacketError("This signed packet belongs to another log.")
        for other in service.all(actor):
            if other.ref != current.ref and any(item["serial"] == page["serial"] for item in other.record["data"]["human"].get("packets", [])):
                raise packets.PacketError("This packet is already bound to another log.")
        def compute(data):
            human = data["human"]
            earlier = [entry for entry in human.get("packet_pages", []) if (entry["serial"], entry["page"]) == (page["serial"], page["page"])]
            if earlier and not replace:
                raise run_log_store.ConflictError("This page was already confirmed. Review and confirm its replacement explicitly.")
            if earlier and not (admin or data["owner"] == actor):
                raise run_log_store.ManageRefused("Only the log owner or an administrator can replace a confirmed page.")
            saved = {f"{row['layer']}:{row.get('pass') or ''}": row for row in human["layer_log"]}
            ours = {key for key, row in saved.items() if runs._from_page(row, page)}
            items = []
            for fields, provenance, _ in reviewed:
                key = f"{fields['layer']}:{fields.get('pass') or ''}"
                if key in saved and key not in ours and key not in replace_rows:
                    raise run_log_store.ConflictError("Saved measurements need explicit replacement: " + key)
                previous = saved.get(key, {})
                fields = {**fields, "note": previous.get("note") or "", "park_travel_s_est": previous.get("park_travel_s_est")}
                source = runs._provenance({**provenance, "scan_sha256": draft["source"]["sha256"],
                                          "scan_file": attached, "draft": draft["id"]})
                items.append((runs.layer_item(fields, moment), source))
            asset = service.store.preserve_asset(actor, current.ref, body,
                media_type={".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(
                    extension.lower(), "image/png"), name=name)
            if asset not in data["sources"]:
                data["sources"].append(asset)
            written = {(item["layer"], item["pass"]) for item, _ in items}
            dropped = {tuple(pair) for entry in earlier for pair in entry.get("rows", [])} - written
            human["layer_log"] = [row for row in human["layer_log"]
                if not ((row["layer"], row.get("pass")) in dropped and runs._from_page(row, page))]
            for item, source in items:
                runs._upsert_layer(human["layer_log"], item, source)
            entry = {"serial": page["serial"], "page": page["page"], "nonce": page["nonce"],
                     "scan_sha256": draft["source"]["sha256"], "scan_file": attached, "draft": draft["id"],
                     "rows": [[item["layer"], item["pass"]] for item, _ in items],
                     "confirmed_by": actor, "confirmed_at": moment.isoformat()}
            human["packet_pages"] = [item for item in human.get("packet_pages", []) if item not in earlier] + [entry]
            if not any(item["serial"] == packet["serial"] for item in human.get("packets", [])):
                human.setdefault("packets", []).append({"serial": packet["serial"], "nonce": packet["nonce"],
                    "reserved": packet["reserved"], "form": packet["form"], "rev": packet["rev"], "layout": packet["layout"],
                    "units": packet["units"], "pages": packet["pages"], "pdf_sha256": packet["pdf"]["sha256"],
                    "bound_at": moment.isoformat(), "bound_by": actor})
            if note.strip():
                human["notes"].append({"text": note, "at": moment.isoformat(), "by": actor})
        try:
            committed = service.import_entries(actor, op, current.ref, revision, "scan-page", payload, compute)
        except records.Conflict as exc:
            raise run_log_store.ConflictError(str(exc)) from None
    human_log_packets.bind(root, actor, packet_page, identity, key_path=key_path, admin=admin, now=moment)
    return compat.detail(service, actor, committed, admin), attached
