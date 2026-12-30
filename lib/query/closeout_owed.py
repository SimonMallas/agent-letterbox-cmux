"""Live-folder scan with closeout rows related to live inbox work."""
from dataclasses import replace
import os
from pathlib import Path

import closeout_index
import scope
from scanner import MONTH


def available(root):
    return (Path(root) / ".closeout").is_dir()


def relation_ids_for(scan, agent):
    inbox = set()
    live = set()
    relations = set()
    for entry in scan.entries:
        identity = entry.fields.get("id") if entry.fields is not None and entry.fields.get("id") else entry.basename[:-3]
        live.add(identity)
        if entry.location.endswith("/inbox") and entry.location == agent + "/inbox":
            inbox.add(identity)
        for key in ("re", "supersedes"):
            value = entry.fields.get(key, "") if entry.fields is not None else ""
            if value and value not in live and entry.location == agent + "/inbox":
                relations.add(value)
    return inbox | relations


def archive_names(root, max_names):
    root = Path(root).resolve()
    closeout = root / ".closeout"
    try:
        with os.scandir(closeout) as entries:
            boxes = [entry for entry in entries if entry.is_dir(follow_symlinks=False)]
        if not boxes or any(not os.path.isfile(os.path.join(box.path, "manifest.jsonl")) for box in boxes):
            return None
        actual = {}
        with os.scandir(root) as seats:
            for seat in seats:
                if seat.name == ".closeout":
                    continue
                archive = os.path.join(seat.path, "archive")
                if seat.is_symlink():
                    if os.path.exists(archive):
                        return None
                    continue
                if not seat.is_dir(follow_symlinks=False) or not os.path.exists(archive):
                    continue
                if os.path.islink(archive) or not os.path.isdir(archive):
                    return None
                with os.scandir(archive) as entries:
                    children = list(entries)
                if len(children) > max_names or any(path.name != "processed" for path in children):
                    return None
                processed = os.path.join(archive, "processed")
                if os.path.islink(processed) or not os.path.isdir(processed):
                    return None
                with os.scandir(processed) as entries:
                    months = list(entries)
                if len(months) > max_names:
                    return None
                for month in months:
                    if (not MONTH.fullmatch(month.name) or month.is_symlink()
                            or not month.is_dir(follow_symlinks=False)):
                        return None
                    with os.scandir(month.path) as entries:
                        leaves = list(entries)
                    if len(leaves) > max_names:
                        return None
                    for leaf in leaves:
                        if leaf.is_symlink() or leaf.is_dir(follow_symlinks=False):
                            return None
                        if leaf.name.endswith(".md"):
                            if not leaf.is_file(follow_symlinks=False):
                                return None
                            actual[seat.name + "/archive/processed/" + month.name + "/" + leaf.name] = leaf.stat(follow_symlinks=False).st_size
        return actual
    except OSError:
        return None


def live_scan(root, agent, max_names=100000):
    actual = archive_names(root, max_names)
    try:
        routing = closeout_index._load_routing(root) if actual is not None else None
    except closeout_index.Incomplete as error:
        if str(error) != "closeout_routing_incompatible":
            raise
        return scope.collect(str(root), None, max_names=max_names), {
            "closeout_used": False,
            "fallback": "closeout_routing_incompatible",
        }
    try:
        covered = closeout_index.covered_paths(root, routing) if routing is not None else {}
        if actual is None or actual != covered:
            return scope.collect(str(root), None, max_names=max_names), {
                "closeout_used": False,
                "fallback": "archive_coverage",
            }
        scan = scope.collect(str(root), None, max_names=max_names, include_archive=False)
        archived = closeout_index.related(root, relation_ids_for(scan, agent), routing)
        patterns = scan.folder_patterns
        if archived and "archive/processed/YYYY-MM" not in patterns:
            patterns = patterns + ("archive/processed/YYYY-MM",)
        boxes, letters = closeout_index.closed_counts(root, routing)
        return replace(scan, entries=scan.entries + tuple(archived), folder_patterns=patterns), {
            "closeout_used": True,
            "closed_boxes": boxes,
            "closed_letters": letters,
            "related_only": True,
        }
    finally:
        if routing is not None:
            routing.close()
