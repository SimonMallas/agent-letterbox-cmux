#!/usr/bin/env python3
"""Read-only whole-thread closeout listing for a disposable mailbox."""
import argparse
from collections import Counter
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re

import scope
from envelopes import LETTER_ID, publication_time
import thread_planner


RULING_CLOSURE = {
    "decision": "closed",
    "decided_by": "operator",
    "evidence_id": "closeout-rule-v1",
}

ARCHIVE_LOCATION = re.compile(r"^[a-z][a-z0-9-]*/archive/processed/[0-9]{4}-(?:0[1-9]|1[0-2])$")
ALIAS_SUFFIX = re.compile(r"^(.+)-[0-9a-f]{8}\.md$")


def filed(location):
    return location.endswith("/processed") or ARCHIVE_LOCATION.fullmatch(location) is not None


def occurrence(root, entry, participants):
    fields = dict(entry.fields) if entry.fields is not None else {}
    identity = fields.get("id") or entry.basename[:-3]
    id_time = None
    match = thread_planner.ID_TIME.match(identity)
    content = (root / entry.source_ref).read_bytes()
    if match:
        id_time = dt.datetime.strptime(match.group(1), "%Y-%m-%dT%H%M%S").replace(tzinfo=dt.timezone.utc)
    return {
        "id": identity,
        "thread": fields.get("thread") or fields.get("re") or identity,
        "explicit_thread": bool(fields.get("thread")),
        "seat": entry.location.split("/")[0],
        "path": entry.location.split("/")[0] + "/processed/" + entry.basename if ARCHIVE_LOCATION.fullmatch(entry.location) else entry.source_ref,
        "source_ref": entry.source_ref,
        "archived": ARCHIVE_LOCATION.fullmatch(entry.location) is not None,
        "location": "processed" if filed(entry.location) else "inbox",
        "type": fields.get("type", "info"),
        "from": fields.get("from", ""),
        "to": fields.get("to", ""),
        "re": fields.get("re", ""),
        "requires_ack": fields.get("requires_ack", "false") == "true",
        "role": "participant" if fields.get("from", "") in participants else "nonparticipant",
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "path_kind": "regular-file",
        **{key: fields[key] for key in ("sent", "protection_reason", "supersedes") if key in fields},
        **({"id_time": id_time} if "sent" not in fields and id_time is not None else {}),
        "manifest_sent": fields.get("sent"),
        "sent": fields.get("sent") or (id_time.isoformat().replace("+00:00", "Z") if id_time is not None else None),
    }


def latest(items):
    return max(publication_time(item)[0] if "sent" in item else item["id_time"] for item in items)


def group_occurrences(occurrences):
    counts = Counter(item["id"] for item in occurrences)
    by_id = {item["id"]: item for item in occurrences if counts[item["id"]] == 1}
    for item in occurrences:
        if item["explicit_thread"]:
            continue
        chain = []
        seen = set()
        current = item
        while not current["explicit_thread"] and current["re"] and current["re"] in by_id and current["id"] not in seen:
            seen.add(current["id"])
            chain.append(current)
            current = by_id[current["re"]]
        if current["id"] in seen:
            continue
        for child in chain:
            child["thread"] = current["thread"]
    grouped = {}
    for item in occurrences:
        grouped.setdefault(item["thread"], []).append(item)
    return grouped


def closeout_listing(root, now):
    root = Path(root).resolve()
    now = publication_time({"sent": now})[0]
    if now is None:
        raise ValueError("invalid_now")
    scan = scope.collect(str(root), None)
    occurrences = [occurrence(root, entry, scan.participants) for entry in scan.entries]
    grouped = group_occurrences(occurrences)
    identity_counts = Counter(item["id"] for item in occurrences)
    left_out = []
    excluded_threads = set()
    for issue in scan.scope_issues:
        left_out.append({"thread": None, "path": issue.source_ref, "reason": issue.code})
    for thread, items in grouped.items():
        reasons = set()
        if len(items) != len({item["id"] for item in items}) or any(identity_counts[item["id"]] > 1 for item in items):
            reasons.add("duplicate_identity")
        for item in items:
            if any(key not in item or not item[key] for key in ("from", "to", "type")):
                reasons.add("invalid_envelope")
            if item["re"] and not LETTER_ID.fullmatch(item["re"]):
                reasons.add("invalid_relation")
            if item.get("supersedes"):
                reasons.add("unsupported_supersession")
            if "sent" not in item:
                reasons.add("unknown_publication_time")
        if reasons:
            excluded_threads.add(thread)
            left_out.append({
                "thread": thread,
                "paths": [item["path"] for item in items],
                "reasons": sorted(reasons),
            })
    sealable = []
    carried = []
    for thread, items in grouped.items():
        if thread in excluded_threads:
            continue
        output = thread_planner.plan_thread(
            occurrences=items,
            as_of=now.isoformat().replace("+00:00", "Z"),
            operation_month=now.strftime("%Y-%m"),
            registry_generation=1,
            months="disabled",
            inventory_complete=True,
            closure_decision=RULING_CLOSURE,
            own_seats=set(scan.participants),
        )
        if output.get("kind") == "refusal":
            left_out.append({
                "thread": thread,
                "paths": [item["path"] for item in items],
                "reasons": [output.get("code", "planner_refusal")],
            })
            continue
        latest_time = latest(items)
        record = {
            "thread": thread,
            "seats": sorted({item["seat"] for item in items}),
            "letters": len(items),
            "latest": latest_time.isoformat().replace("+00:00", "Z"),
        }
        structurally_closed = output.get("structurally_closed") is True
        all_filed = all(item["location"] == "processed" for item in items)
        cutoff = now - dt.timedelta(days=30)
        if structurally_closed and all_filed and latest_time < cutoff:
            sealable.append(record)
        else:
            reasons = list(output.get("reasons", []))
            if not all_filed:
                reasons.append("unfiled_occurrence")
            if latest_time >= cutoff:
                reasons.append("recent")
            carried.append({**record, "reasons": reasons})
    return {
        "schema": "letterbox.closeout-listing.v1",
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "root": str(root),
        "rule": "whole thread filed and structurally closed in every seat; latest activity older than 30 days",
        "counts": {
            "letters": len(occurrences),
            "threads": len(grouped),
            "sealable_threads": len(sealable),
            "sealable_letters": sum(item["letters"] for item in sealable),
            "carried_forward_threads": len(carried),
            "carried_forward_letters": sum(item["letters"] for item in carried),
            "left_out_threads": len(left_out),
        },
        "sealable": sorted(sealable, key=lambda item: item["thread"]),
        "carried_forward": sorted(carried, key=lambda item: item["thread"]),
        "left_out": left_out,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--now", help="UTC instant for the listing cutoff")
    args = parser.parse_args(argv)
    now = args.now or dt.datetime.now(dt.timezone.utc).isoformat()
    print(json.dumps(closeout_listing(args.root, now), ensure_ascii=True, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
