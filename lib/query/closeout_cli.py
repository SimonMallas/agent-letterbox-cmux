#!/usr/bin/env python3
"""Plan, preflight, apply, or roll back an exact whole-thread closeout."""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import closeout_index
import closeout_listing
import closeout_owed
from graph import evaluate
import mover
from owed import owed_document
from presentation import document
import scope
from selection import parse_filters


def load_plan(path, expected_hash):
    payload = path.read_bytes()
    plan = json.loads(payload)
    if plan.get("schema") != "letterbox.closeout-deployment.v1":
        raise ValueError("invalid_plan_schema")
    if hashlib.sha256(payload).hexdigest() != expected_hash:
        raise ValueError("approved_plan_hash_mismatch")
    return plan, expected_hash


def manifest_lines(report, sealed, operation_month, operator):
    counts = {}
    for item in sealed:
        counts[item["seat"]] = counts.get(item["seat"], 0) + 1
    lines = [{
        "type": "closeout", "closeout_date": report["generated_at"], "operator": operator,
        "tool_version": "letterbox-closeout-v1", "counts_by_seat": counts,
        "previous_manifest_sha256": None,
    }]
    for thread in sorted({item["thread"] for item in sealed}):
        thread_items = [item for item in sealed if item["thread"] == thread]
        for item in sorted(thread_items, key=lambda item: item["path"]):
            closing = "info only, filed"
            closure = "closed"
            if item["type"] in ("request", "delegate", "blocker") and item["requires_ack"]:
                terminals = [candidate for candidate in thread_items
                             if candidate["type"] in ("result", "nack") and candidate["re"] == item["id"]]
                if terminals:
                    closing = max(terminals, key=closeout_listing.publication_time)["id"]
                else:
                    closing = "no result on record"
                    closure = "filed_no_result_on_record"
            fields = {key: item[key] for key in (
                "id", "seat", "from", "to", "type", "manifest_sent", "re", "thread", "requires_ack")}
            fields.update({
                "kind": item["type"], "type": "letter",
                "filename": item["source_ref"] if item["archived"] else
                    item["seat"] + "/archive/processed/" + operation_month + "/" + Path(item["source_ref"]).name,
                "sha256": item["sha256"], "size": item["size"],
                "supersedes": item.get("supersedes", ""),
                "closure_state": closure, "closing_letter": closing,
            })
            lines.append(fields)
    return lines


def previous_closeouts(root):
    entries = closeout_index.manifest_chain(root)
    if not entries:
        return [], None
    return [row for _, _, _, lines in entries for row in lines[1:]], entries[-1][2]


def build_plan(root, now, operator="letterbox"):
    root = Path(root).resolve()
    now = closeout_listing.publication_time({"sent": now})[0]
    if now is None:
        raise ValueError("invalid_now")
    now_text = now.isoformat().replace("+00:00", "Z")
    previous_rows, previous_hash = previous_closeouts(root)
    previous_threads = {row["thread"] for row in previous_rows}
    report = closeout_listing.closeout_listing(root, now_text)
    scan = closeout_listing.scope.collect(str(root), None)
    occurrences = [closeout_listing.occurrence(root, entry, scan.participants) for entry in scan.entries]
    closeout_listing.group_occurrences(occurrences)
    sealable = {item["thread"] for item in report["sealable"]} - previous_threads
    sealed = [item for item in occurrences if item["thread"] in sealable]
    month = report["generated_at"][:7]
    items = [{
        "seat": item["seat"], "name": Path(item["path"]).name,
        "month": month, "source": item["path"], "sha256": item["sha256"],
    } for item in sealed if not item["archived"]]
    items.sort(key=lambda item: (item["seat"], item["month"], item["name"]))
    identity = os.lstat(root)
    mover_plan = {
        "version": 2, "allowed_root": str(root), "allowed_dev": identity.st_dev,
        "allowed_ino": identity.st_ino, "mailbox": str(root), "as_of": report["generated_at"],
        "months": 2, "closure": closeout_listing.RULING_CLOSURE, "items": items,
        "excluded": [{"path": path, "reason": "+".join(item["reasons"])}
                     for item in report["left_out"] for path in item.get("paths", [])],
    }
    lines = manifest_lines(report, sealed, month, operator)
    lines[0]["previous_manifest_sha256"] = previous_hash
    covered = {row["filename"] for row in previous_rows + lines[1:]}
    actual = {entry.source_ref for entry in scan.entries if "/archive/processed/" in entry.source_ref}
    carried = {item["thread"] for item in report["carried_forward"]}
    by_ref = {item["source_ref"]: item for item in occurrences}
    restores = []
    for source_ref in sorted(actual - covered):
        item = by_ref[source_ref]
        if item["thread"] not in carried:
            raise ValueError("uncovered archive is not carried forward: " + source_ref)
        source = root / source_ref
        destination = root / item["seat"] / "processed" / source.name
        if destination.exists():
            raise ValueError("restore destination exists: " + str(destination))
        ledger = mover._load_ledger(source.parent, item["seat"], source.parent.name)
        entries = [entry for entry in ledger["entries"] if entry["name"] == source.name]
        if len(entries) != 1:
            raise ValueError("restore ledger entry missing: " + source_ref)
        restores.append({
            "source": source_ref, "destination": str(destination.relative_to(root)),
            "sha256": item["sha256"], "ledger_entry": entries[0],
        })
    manifest_bytes = ("\n".join(json.dumps(line, sort_keys=True) for line in lines) + "\n").encode()
    ledgers = {}
    months = set()
    for item in items:
        relative = f"{item['seat']}/archive/processed/{item['month']}"
        months.add(relative)
        ledgers[relative + "/ledger.json"] = (root / relative / "ledger.json").exists()
    for action in restores:
        relative = str(Path(action["source"]).parent)
        months.add(relative)
        ledgers[relative + "/ledger.json"] = (root / relative / "ledger.json").exists()
    seats = {item["seat"] for item in items} | {action["source"].split("/")[0] for action in restores}
    return {
        "schema": "letterbox.closeout-deployment.v1", "generated_at": now_text,
        "closeout_id": now.strftime("%Y%m%dT%H%M%S") + (".%06d" % now.microsecond if now.microsecond else "") + "Z",
        "root": str(root), "mover_plan": mover_plan, "restore_open_archived": restores,
        "manifest_lines": lines, "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "carried_forward": report["carried_forward"], "left_out": report["left_out"],
        "counts": dict(report["counts"], sealable_threads=len(sealable), sealable_letters=len(sealed)),
        "original_state": {
            "ledgers": ledgers, "archive_month_candidates": sorted(months),
            "archive_months": sorted(relative for relative in months if (root / relative).is_dir()),
            "archive_parents": {seat: {
                "archive": (root / seat / "archive").is_dir(),
                "processed": (root / seat / "archive/processed").is_dir(),
            } for seat in sorted(seats)},
        },
        "verification": {"seats": sorted(scan.participants), "now": now_text},
    }


def manifest_path(plan, root):
    closeout_id = plan.get("closeout_id", plan["mover_plan"]["as_of"][:7])
    return root / ".closeout" / closeout_id / "manifest.jsonl"


def bind_root(plan, allow_live):
    return mover.bind_allowed(
        plan["mover_plan"]["mailbox"], plan["mover_plan"]["allowed_root"],
        plan["mover_plan"]["allowed_dev"], plan["mover_plan"]["allowed_ino"],
        allow_live=allow_live, require_opt_in=True)


def preflight(plan, allow_live):
    root = Path(plan["root"])
    root, items = mover._parse_items(plan["mover_plan"], allow_live=allow_live, require_opt_in=True)
    if root != Path(plan["root"]).resolve():
        raise ValueError("root_mismatch")
    manifest_bytes = ("\n".join(json.dumps(line, sort_keys=True) for line in plan["manifest_lines"]) + "\n").encode()
    if hashlib.sha256(manifest_bytes).hexdigest() != plan["manifest_sha256"]:
        raise ValueError("manifest_hash_mismatch")
    _, current_previous = previous_closeouts(root)
    if plan["manifest_lines"][0].get("previous_manifest_sha256") != current_previous:
        raise ValueError("stale-predecessor")
    current_chain = closeout_index.manifest_chain(root)
    planned_time = closeout_listing.publication_time({"sent": plan["manifest_lines"][0].get("closeout_date")})[0]
    if planned_time is None:
        raise ValueError("closeout_date_invalid")
    if current_chain and planned_time < current_chain[-1][0]:
        raise ValueError("closeout_not_latest")
    actions = {}
    for item in items:
        action = mover._classify(root, item)
        if action != "move":
            raise ValueError("stale-plan: " + item["source"])
        actions[action] = actions.get(action, 0) + 1
    report = closeout_listing.closeout_listing(root, plan["mover_plan"]["as_of"])
    sealable = {item["thread"] for item in report["sealable"]}
    scan = closeout_listing.scope.collect(str(root), None)
    occurrences = [closeout_listing.occurrence(root, entry, scan.participants) for entry in scan.entries]
    current = {thread: {item["id"] for item in items}
               for thread, items in closeout_listing.group_occurrences(occurrences).items()}
    for thread in {row["thread"] for row in plan["manifest_lines"][1:]}:
        if thread not in sealable:
            raise ValueError("stale-plan: thread no longer sealable: " + thread)
        planned = {row["id"] for row in plan["manifest_lines"][1:] if row["thread"] == thread}
        if current.get(thread, set()) != planned:
            raise ValueError("stale-plan: thread membership changed: " + thread)
    for action in plan["restore_open_archived"]:
        source = root / action["source"]
        destination = root / action["destination"]
        if source.is_symlink() or not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != action["sha256"]:
            raise ValueError("stale-plan: " + action["source"])
        if destination.exists():
            raise ValueError("restore_destination_exists")
        ledger = mover._load_ledger(source.parent, action["source"].split("/")[0], source.parent.name)
        if [entry for entry in ledger["entries"] if entry["name"] == source.name] != [action["ledger_entry"]]:
            raise ValueError("restore_ledger_changed")
    if manifest_path(plan, root).exists() or manifest_path(plan, root).is_symlink():
        raise ValueError("closeout_manifest_exists")
    return {"mover_actions": actions, "open_archive_restores": len(plan["restore_open_archived"]),
            "manifest_destination_available": True}


def store_ledger_without(month_dir, seat, name):
    ledger = mover._load_ledger(month_dir, seat, month_dir.name)
    ledger["entries"] = [entry for entry in ledger["entries"] if entry["name"] != name]
    mover._store_ledger(month_dir, ledger)


def restore_open(plan, root, allow_live):
    root = bind_root(plan, allow_live)
    for action in plan["restore_open_archived"]:
        bind_root(plan, allow_live)
        source = root / action["source"]
        destination = root / action["destination"]
        os.link(source, destination)
        if hashlib.sha256(destination.read_bytes()).hexdigest() != action["sha256"]:
            raise ValueError("restore_hash_mismatch")
        source.unlink()
        store_ledger_without(source.parent, action["source"].split("/")[0], source.name)


def write_closeout(plan, root, applied, allow_live):
    bind_root(plan, allow_live)
    directory = manifest_path(plan, root).parent
    directory.mkdir(parents=True, exist_ok=True)
    path = manifest_path(plan, root)
    with path.open("x", encoding="utf-8") as stream:
        stream.write("\n".join(json.dumps(line, sort_keys=True) for line in plan["manifest_lines"]) + "\n")
    if hashlib.sha256(path.read_bytes()).hexdigest() != plan["manifest_sha256"]:
        raise ValueError("manifest_hash_mismatch")
    (directory / "manifest.sha256").write_text(plan["manifest_sha256"] + "\n")
    (directory / "carried-forward.json").write_text(json.dumps(plan["carried_forward"], indent=2, sort_keys=True) + "\n")
    (directory / "left-out.json").write_text(json.dumps(plan["left_out"], indent=2, sort_keys=True) + "\n")
    (directory / "apply-result.json").write_text(json.dumps(applied, indent=2, sort_keys=True) + "\n")
    closeout_index.build_index(root, plan.get("closeout_id", plan["mover_plan"]["as_of"][:7]))
    bind_root(plan, allow_live)
    closeout_index.build_routing(root)


def baseline(plan, root):
    now = dt.datetime.fromisoformat(plan["verification"]["now"].replace("Z", "+00:00"))
    scan = scope.collect(str(root), None)
    graph = evaluate(scan)
    owed = {seat: owed_document(graph, str(root), seat, limit=0, now=now)
            for seat in plan["verification"]["seats"]}
    return {"owed": owed, "non_owed": document(graph, parse_filters(["state=open"]), discovery=True)}


def _verify_once(plan, root, expected):
    routing = closeout_index._load_routing(root)
    try:
        covered = closeout_index.covered_paths(root, routing)
    finally:
        routing.close()
    if closeout_owed.archive_names(root, 100000) != covered:
        raise ValueError("archive_coverage_mismatch")
    now = dt.datetime.fromisoformat(plan["verification"]["now"].replace("Z", "+00:00"))
    parity = {}
    for seat, before in expected["owed"].items():
        scan, evidence = closeout_owed.live_scan(root, seat)
        if not evidence.get("closeout_used"):
            raise ValueError("closeout_fast_path_unavailable: " + seat)
        after = owed_document(evaluate(scan), str(root), seat, limit=0, now=now)
        parity[seat] = {key: value for key, value in before.items() if key != "scope"} == {
            key: value for key, value in after.items() if key != "scope"}
        if not parity[seat]:
            raise ValueError("owed_parity_failed: " + seat)
    after_non = document(evaluate(scope.collect(str(root), None)), parse_filters(["state=open"]), discovery=True)
    if {key: value for key, value in after_non.items() if key != "scope"} != {
            key: value for key, value in expected["non_owed"].items() if key != "scope"}:
        raise ValueError("non_owed_parity_failed")
    return {"coverage_paths": len(covered), "owed_parity": parity, "non_owed_exact": True}


def verify(plan, root, expected):
    try:
        return _verify_once(plan, root, expected)
    except ValueError:
        return _verify_once(plan, root, expected)


def apply(plan, allow_live):
    root = Path(plan["root"])
    result = preflight(plan, allow_live)
    expected = baseline(plan, root)
    try:
        restore_open(plan, root, allow_live)
        applied = mover.apply_plan(plan["mover_plan"], allow_live=allow_live, require_opt_in=True)
        write_closeout(plan, root, applied, allow_live)
        result.update(verify(plan, root, expected))
        result["moved"] = len(applied["moved"])
        return result
    except BaseException as error:
        try:
            rollback(plan, allow_live)
        except Exception as failure:
            if (type(failure), str(failure)) != (type(error), str(error)):
                raise ValueError(f"closeout_failed: {error}; rollback_failed: {failure}") from error
        raise


def rollback_preflight(plan, allow_live):
    root = bind_root(plan, allow_live)
    for item in plan["mover_plan"]["items"]:
        source = root / item["source"]
        archive = root / item["seat"] / "archive/processed" / item["month"] / item["name"]
        if source.exists() and hashlib.sha256(source.read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError("rollback_hash_mismatch: " + item["source"])
        if archive.exists() and hashlib.sha256(archive.read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError("rollback_hash_mismatch: " + item["source"])
        if not source.exists() and not archive.exists():
            raise ValueError("rollback_source_missing: " + item["source"])
    for action in plan["restore_open_archived"]:
        processed = root / action["destination"]
        archived = root / action["source"]
        if processed.exists() and hashlib.sha256(processed.read_bytes()).hexdigest() != action["sha256"]:
            raise ValueError("rollback_restore_hash_mismatch")
        if archived.exists() and hashlib.sha256(archived.read_bytes()).hexdigest() != action["sha256"]:
            raise ValueError("rollback_restore_hash_mismatch")
        if not processed.exists() and not archived.exists():
            raise ValueError("rollback_source_missing: " + action["source"])


def rollback(plan, allow_live):
    root = Path(plan["root"])
    if manifest_path(plan, root).exists():
        closeout_id = plan.get("closeout_id", plan["mover_plan"]["as_of"][:7])
        chain = closeout_index.manifest_chain(root, validate=False, unfinished=(closeout_id, plan["manifest_sha256"]))
        if chain and chain[-1][1] != closeout_id:
            raise ValueError("closeout_not_latest")
    rollback_preflight(plan, allow_live)
    root = bind_root(plan, allow_live)
    for item in reversed(plan["mover_plan"]["items"]):
        bind_root(plan, allow_live)
        source = root / item["source"]
        archive = root / item["seat"] / "archive/processed" / item["month"] / item["name"]
        archive_present = archive.exists()
        if archive_present and not source.exists():
            os.link(archive, source)
        if source.exists():
            if hashlib.sha256(source.read_bytes()).hexdigest() != item["sha256"]:
                raise ValueError("rollback_hash_mismatch: " + item["source"])
            if archive_present:
                archive.unlink()
                store_ledger_without(archive.parent, item["seat"], item["name"])
        elif not archive_present:
            raise ValueError("rollback_source_missing: " + item["source"])
    for action in reversed(plan["restore_open_archived"]):
        bind_root(plan, allow_live)
        processed = root / action["destination"]
        archived = root / action["source"]
        if processed.exists() and not archived.exists():
            os.link(processed, archived)
        if not archived.exists() or hashlib.sha256(archived.read_bytes()).hexdigest() != action["sha256"]:
            raise ValueError("rollback_restore_hash_mismatch")
        if processed.exists():
            processed.unlink()
        ledger = mover._load_ledger(archived.parent, action["source"].split("/")[0], archived.parent.name)
        mover._upsert(ledger, action["ledger_entry"])
        mover._store_ledger(archived.parent, ledger)
    bind_root(plan, allow_live)
    directory = manifest_path(plan, root).parent
    for name in ("manifest.jsonl", "manifest.sha256", "index.sqlite", "index.sha256", "carried-forward.json", "left-out.json", "apply-result.json"):
        path = directory / name
        if path.exists():
            path.unlink()
    routing = directory.parent / "routing.sqlite"
    if routing.exists():
        routing.unlink()
    routing_hash = directory.parent / "routing.sha256"
    if routing_hash.exists():
        routing_hash.unlink()
    if directory.exists() and not any(directory.iterdir()):
        directory.rmdir()
    if directory.parent.exists() and not any(directory.parent.iterdir()):
        directory.parent.rmdir()
    original = plan["original_state"]
    for relative, existed in original["ledgers"].items():
        path = root / relative
        if path.exists() and not existed:
            ledger = json.loads(path.read_text())
            if not ledger["entries"]:
                path.unlink()
    for relative in original["archive_month_candidates"]:
        if relative in original["archive_months"]:
            continue
        path = root / relative
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    for seat, state in original["archive_parents"].items():
        processed = root / seat / "archive/processed"
        archive = processed.parent
        if not state["processed"] and processed.is_dir() and not any(processed.iterdir()):
            processed.rmdir()
        if not state["archive"] and archive.is_dir() and not any(archive.iterdir()):
            archive.rmdir()
    if closeout_index._boxes(root):
        bind_root(plan, allow_live)
        closeout_index.build_routing(root)
    return {"rollback_complete": True, "post_apply_arrivals_left_alone": True}


def rebuild_index(root, allow_live):
    root = bind_root({"mover_plan": {
        "mailbox": str(root), "allowed_root": str(root),
        "allowed_dev": os.lstat(root).st_dev, "allowed_ino": os.lstat(root).st_ino,
    }}, allow_live)
    if not (root / ".closeout").is_dir():
        raise ValueError("closeout_missing")
    boxes = closeout_index._boxes(root)
    for box in boxes:
        sidecar = box / "manifest.sha256"
        if not sidecar.is_file() or sidecar.is_symlink() or closeout_index._hash(box / "manifest.jsonl") != sidecar.read_text().strip():
            raise ValueError("closeout_manifest_changed")
        closeout_index.build_index(root, box.name)
    result = closeout_index.build_routing(root)
    return {"closeout_boxes": len(boxes), "routing": result}


def _main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan_parser = commands.add_parser("plan")
    plan_parser.add_argument("--root", required=True)
    plan_parser.add_argument("--now")
    plan_parser.add_argument("--output", required=True, type=Path)
    plan_parser.add_argument("--operator", default="letterbox")
    rebuild_parser = commands.add_parser("rebuild-index")
    rebuild_parser.add_argument("--root", required=True)
    rebuild_parser.add_argument("--allow-live", action="store_true")
    for name in ("preflight", "apply", "rollback"):
        command = commands.add_parser(name)
        command.add_argument("--plan", required=True, type=Path)
        command.add_argument("--expect-plan-sha256", required=True)
        command.add_argument("--allow-live", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "rebuild-index":
        result = rebuild_index(Path(args.root).resolve(), args.allow_live)
    elif args.command == "plan":
        now = args.now or dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        plan = build_plan(args.root, now, args.operator)
        payload = (json.dumps(plan, indent=2, sort_keys=True) + "\n").encode()
        with args.output.open("xb") as stream:
            stream.write(payload)
        result = {"plan": str(args.output), "plan_sha256": hashlib.sha256(payload).hexdigest(),
                  "counts": plan["counts"], "moves": len(plan["mover_plan"]["items"]),
                  "open_archive_restores": len(plan["restore_open_archived"])}
    else:
        plan, plan_hash = load_plan(args.plan, args.expect_plan_sha256)
        if args.command == "preflight":
            result = preflight(plan, args.allow_live)
        elif args.command == "apply":
            result = apply(plan, args.allow_live)
        else:
            result = rollback(plan, args.allow_live)
        result["plan"] = str(args.plan)
        result["plan_sha256"] = plan_hash
    result["complete"] = True
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def main(argv=None):
    try:
        return _main(argv)
    except (ValueError, mover.Refusal) as error:
        print(f"letterbox: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
