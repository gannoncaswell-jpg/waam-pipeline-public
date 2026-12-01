from __future__ import annotations

from . import build_records, build_routes, human_logs, record_store as records, run_drafts, run_log_store

GET_PATHS = ("/api/logs", "/api/logs/detail", "/api/logs/resolve", "/api/logs/archives", "/api/logs/evidence", "/api/logs/report")
POST_PATHS = ("/api/logs/create", "/api/logs/update", "/api/logs/link", "/api/logs/unlink",
              "/api/logs/select-attempt", "/api/logs/build-target", "/api/logs/issue-amendment")


def store_for(root, workspace, actor):
    total, personal = records.configured_limits()
    return records.Store(root, total_bytes=total, workspace_bytes=personal,
        authorize=lambda identity, action, ref: identity == actor and (
            ref.kind == "log" or (ref.kind == "build" and ref.workspace == workspace)),
        validators={"log": human_logs.validate_log, "build": build_records.validate_build})


def find(service, actor, identity):
    records._uuid(identity, "log_")
    result = next((value for value in service.all(actor) if value.ref.id == identity), None)
    if result is None:
        raise FileNotFoundError("Log not found")
    return service._get(actor, result.ref)


def public(value, actor, admin=False):
    return {"record": value.record, "sha256": value.sha256,
            "can_manage": admin or value.record["data"]["owner"] == run_log_store._actor(actor)}


def dispatch(handler, root, workspace, path, method, query, *, admin=False):
    who = handler._who()
    actor = who.get("email")
    if not actor or who.get("guest") or workspace.startswith("guest-"):
        handler._json(403, {"ok": False, "error": "Sign in with your account to use logs."})
        return
    if query.get("ws") != [workspace]:
        handler._json(409, {"ok": False, "error": "Your account context changed. Reload before continuing."})
        return
    actor = run_log_store._actor(actor)
    try:
        store = store_for(root, workspace, actor)
    except ValueError as exc:
        handler._json(503, {"ok": False, "error": str(exc)})
        return
    service = human_logs.Logs(store)
    try:
        if method == "GET":
            if path == "/api/logs":
                result = {"logs": [public(value, actor, admin) for value in service.all(actor)
                                   if not value.record["data"]["legacy"] or value.record["data"]["legacy"]["state"] == "ready"]}
            elif path == "/api/logs/archives":
                result = {"archives": run_log_store.list_runs(root, actor, admin=admin)}
            elif path == "/api/logs/resolve":
                run_id = query.get("run", [""])[0]
                source_workspace = run_log_store.run_workspace(root, run_id)
                value = service.resolve_legacy(actor, source_workspace, run_id) if source_workspace else None
                if value is None:
                    raise FileNotFoundError("No migrated log for this archive")
                result = public(value, actor, admin)
            else:
                value = find(service, actor, query.get("id", [""])[0])
                if path == "/api/logs/detail":
                    result = public(value, actor, admin)
                elif path == "/api/logs/report":
                    from . import log_reports
                    name = query.get("file", ["package.zip"])[0]
                    body, media = log_reports.download(service, actor, value.ref, name, draft=query.get("draft") == ["1"])
                    from pathlib import PurePosixPath
                    handler._send(200, body, media, extra={"Content-Disposition":
                        'attachment; filename="' + PurePosixPath(name).name + '"'})
                    return
                elif path == "/api/logs/evidence":
                    run_id = query.get("run", [""])[0]
                    link = next((item for item in value.record["data"]["links"]
                                 if item["active"] and item["archive"]["run"] == run_id), None)
                    if link is None:
                        raise FileNotFoundError("This archive is not linked to the log")
                    result = {"role": link["role"], "archive": link["archive"],
                              "evidence": run_drafts.cell_view(root, actor, run_id)}
                else:
                    raise FileNotFoundError("Log route not found")
        elif path == "/api/logs/create":
            obj = build_routes._body(handler, {"operation_id", "id", "name", "crew"})
            value = service.create(actor, obj["operation_id"], records.Ref(workspace, "log", obj["id"]),
                                   obj["name"], crew=obj["crew"])
            result = public(value, actor, admin)
        elif path == "/api/logs/build-target":
            obj = build_routes._body(handler, {"operation_id", "build_id", "expected", "log_id"})
            target = find(service, actor, obj["log_id"])
            value = service.set_build_target(actor, obj["operation_id"], records.Ref(workspace, "build", obj["build_id"]),
                                             obj["expected"], target.ref)
            result = {"record": value.record, "sha256": value.sha256}
        else:
            fields = {"operation_id", "id", "expected"}
            fields |= {"/api/logs/update": {"action", "data"},
                       "/api/logs/link": {"archive", "role", "reason", "previous"},
                       "/api/logs/unlink": {"link_id", "reason"},
                       "/api/logs/select-attempt": {"archive", "layer", "pass", "run_key", "evidence_sha256"},
                       "/api/logs/issue-amendment": {"generation"}}[path]
            obj = build_routes._body(handler, fields)
            current = find(service, actor, obj["id"])
            args = (actor, obj["operation_id"], current.ref, obj["expected"])
            if path == "/api/logs/update":
                value = service.update(*args, obj["action"], obj["data"], admin=admin)
            elif path == "/api/logs/link":
                changed = service.link(*args, obj["archive"], obj["role"], obj["reason"],
                                       previous=obj["previous"], admin=admin)
                value = next(item for item in changed if item.ref == current.ref)
            elif path == "/api/logs/unlink":
                value = service.unlink(*args, obj["link_id"], obj["reason"], admin=admin)
            elif path == "/api/logs/issue-amendment":
                from . import log_reports
                value = log_reports.issue(service, *args, obj["generation"], admin=admin)
            else:
                value = service.select_attempt(*args, obj["archive"], obj["layer"], obj["run_key"], obj["evidence_sha256"],
                                               pass_number=obj["pass"])
            result = public(value, actor, admin)
        handler._json(200, {"ok": True, **result})
    except records.Conflict as exc:
        handler._json(409, {"ok": False, "error": str(exc)})
    except PermissionError as exc:
        handler._json(403, {"ok": False, "error": str(exc)})
    except FileNotFoundError:
        handler._json(404, {"ok": False, "error": "Log or source not found."})
    except (ValueError, KeyError, TypeError) as exc:
        handler._json(400, {"ok": False, "error": str(exc) if isinstance(exc, ValueError) else "Invalid log command."})
    except OSError:
        handler._json(503, {"ok": False, "error": "Log storage is unavailable. Your saved evidence is retained."})
