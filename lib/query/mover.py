#!/usr/bin/env python3
"""Allow-listed mover for one operator-named root.

The mailbox must be that root, or inside it, with the same directory
identity. Apply and rollback require an explicit opt-in.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from pathlib import Path


class Refusal(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


MAX_BYTES = 8 * 1024 * 1024
LEDGER_NAME = "ledger.json"
LIVE_ROOTS = ()


def _identity(path: Path) -> tuple[int, int]:
    info = os.lstat(path)
    return info.st_dev, info.st_ino


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _is_live(path: str) -> bool:
    resolved = os.path.realpath(path)
    absolute = os.path.abspath(path)
    for candidate in (absolute, resolved):
        for prefix in LIVE_ROOTS:
            if _under(candidate, prefix):
                return True
    return False


def bind_allowed(mailbox: str, allowed_root: str, allowed_dev: int, allowed_ino: int,
                 allow_live: bool = False, require_opt_in: bool = False) -> Path:
    """Return the mailbox only within the named root and identity."""
    if require_opt_in and not allow_live:
        raise Refusal("live-root-not-allowed")
    if not isinstance(mailbox, str) or not os.path.isabs(mailbox):
        raise Refusal("mailbox-not-absolute")
    if not isinstance(allowed_root, str) or not os.path.isabs(allowed_root):
        raise Refusal("allow-not-absolute")
    if not allow_live and (_is_live(allowed_root) or _is_live(mailbox)):
        raise Refusal("live-root-not-allowed")
    allowed = Path(os.path.abspath(allowed_root))
    if allowed.is_symlink():
        raise Refusal("allow-symlink")
    if not allowed.is_dir():
        raise Refusal("allow-not-directory")
    try:
        expected = (int(allowed_dev), int(allowed_ino))
    except (TypeError, ValueError) as exc:
        raise Refusal("allow-identity") from exc
    current = _identity(allowed)
    if current != expected:
        raise Refusal("allow-identity")
    absolute = os.path.abspath(mailbox)
    if not _under(absolute, str(allowed)):
        raise Refusal("allow-refused")
    root = Path(absolute)
    if root.is_symlink():
        raise Refusal("allow-symlink")
    cursor = root
    while True:
        if cursor.is_symlink():
            raise Refusal("allow-symlink")
        if _identity(cursor) == current:
            break
        if cursor.parent == cursor:
            raise Refusal("allow-refused")
        cursor = cursor.parent
    resolved = os.path.realpath(root)
    if not _under(resolved, os.path.realpath(allowed)):
        raise Refusal("allow-symlink")
    if not root.is_dir():
        raise Refusal("mailbox-not-directory")
    return root


def _one_component(value, code: str) -> str:
    if not isinstance(value, str) or value in ("", ".", ".."):
        raise Refusal(code)
    if "/" in value or "\\" in value or "\x00" in value:
        raise Refusal(code)
    return value


def _check_seat(seat: str) -> str:
    seat = _one_component(seat, "bad-seat")
    if not seat[0].isalpha():
        raise Refusal("bad-seat")
    if not all(ch.isalnum() or ch in "._-" for ch in seat):
        raise Refusal("bad-seat")
    return seat


def _check_name(name: str) -> str:
    name = _one_component(name, "bad-name")
    if name.startswith(".") or not name.endswith(".md") or len(name) < 4:
        raise Refusal("bad-name")
    return name


def _check_month(month: str) -> str:
    month = _one_component(month, "bad-month")
    if len(month) != 7 or month[4] != "-":
        raise Refusal("bad-month")
    year, mon = month[:4], month[5:]
    if not (year.isdigit() and mon.isdigit() and 1 <= int(mon) <= 12):
        raise Refusal("bad-month")
    return month


def _read_regular(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Refusal("symlink-refused") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refusal("not-regular-file")
        if info.st_size > MAX_BYTES:
            raise Refusal("file-too-large")
        data = os.read(fd, info.st_size)
        if len(data) != info.st_size:
            raise Refusal("short-read")
        return data
    finally:
        os.close(fd)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_symlink(path: Path) -> bool:
    return path.is_symlink()


def _protected(path: Path) -> bool:
    sidecars = (path.with_suffix(".protection"), path.with_name(path.name + ".protection"))
    for sidecar in sidecars:
        try:
            os.lstat(sidecar)
        except FileNotFoundError:
            continue
        return True
    return False


def _require_real_dir(path: Path, code: str) -> None:
    if _is_symlink(path):
        raise Refusal(code)
    if not path.is_dir():
        raise Refusal(code)


def _seat_dirs(root: Path, seat: str) -> tuple[Path, Path]:
    seat_dir = root / seat
    processed = seat_dir / "processed"
    _require_real_dir(seat_dir, "seat-missing")
    _require_real_dir(processed, "processed-missing")
    return seat_dir, processed


def _month_dir(seat_dir: Path, month: str) -> Path:
    return seat_dir / "archive" / "processed" / month


def _ancestor_dev(seat_dir: Path, month: str) -> int:
    month_dir = _month_dir(seat_dir, month)
    for candidate in (month_dir, month_dir.parent, month_dir.parent.parent, seat_dir):
        if candidate.exists() and not _is_symlink(candidate) and candidate.is_dir():
            return os.lstat(candidate).st_dev
    raise Refusal("seat-missing")


def _refuse_archive_symlink(seat_dir: Path, month: str) -> None:
    archive = seat_dir / "archive"
    processed = archive / "processed"
    month_dir = processed / month
    for path, code in (
        (archive, "archive-symlink"),
        (processed, "archive-symlink"),
        (month_dir, "month-symlink"),
    ):
        if _is_symlink(path):
            raise Refusal(code)
        if path.exists() and not path.is_dir():
            raise Refusal("archive-not-directory")


def _ensure_month(seat_dir: Path, month: str) -> tuple[Path, list[Path]]:
    _refuse_archive_symlink(seat_dir, month)
    archive = seat_dir / "archive"
    processed = archive / "processed"
    month_dir = processed / month
    created = []
    for path in (archive, processed, month_dir):
        if not path.exists():
            os.mkdir(path)
            created.append(path)
    _refuse_archive_symlink(seat_dir, month)
    return month_dir, created


def _remove_created(created: list[Path]) -> None:
    for path in reversed(created):
        try:
            os.rmdir(path)
        except OSError:
            return


def _empty_ledger(seat: str, month: str) -> dict:
    return {"version": 1, "seat": seat, "month": month, "entries": []}


def _load_ledger(month_dir: Path, seat: str, month: str) -> dict:
    path = month_dir / LEDGER_NAME
    if not path.exists() and not _is_symlink(path):
        return _empty_ledger(seat, month)
    if _is_symlink(path):
        raise Refusal("ledger-symlink")
    try:
        loaded = json.loads(_read_regular(path).decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise Refusal("ledger-corrupt") from exc
    if not isinstance(loaded, dict) or loaded.get("version") != 1:
        raise Refusal("ledger-version")
    if loaded.get("seat") != seat or loaded.get("month") != month:
        raise Refusal("ledger-mismatch")
    entries = loaded.get("entries")
    if not isinstance(entries, list):
        raise Refusal("ledger-corrupt")
    for entry in entries:
        if not isinstance(entry, dict):
            raise Refusal("ledger-corrupt")
        name = entry.get("name")
        if entry.get("source") != f"processed/{name}":
            raise Refusal("ledger-source")
        if entry.get("id") != name[:-3]:
            raise Refusal("ledger-corrupt")
    return loaded


def _store_ledger(month_dir: Path, ledger: dict) -> None:
    ledger["entries"] = sorted(ledger["entries"], key=lambda item: item["name"])
    payload = (json.dumps(ledger, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temporary = month_dir / ".ledger.json.tmp"
    if _is_symlink(temporary):
        raise Refusal("ledger-symlink")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    try:
        written = os.write(fd, payload)
        if written != len(payload):
            raise Refusal("short-write")
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, month_dir / LEDGER_NAME)
    dir_fd = os.open(month_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _entry(name: str, data: bytes) -> dict:
    return {
        "id": name[:-3],
        "name": name,
        "sha256": _digest(data),
        "bytes": len(data),
        "source": f"processed/{name}",
    }


def _by_name(ledger: dict) -> dict:
    return {entry["name"]: entry for entry in ledger["entries"]}


def _same_file(left: Path, right: Path) -> bool:
    a = os.lstat(left)
    b = os.lstat(right)
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _upsert(ledger: dict, entry: dict) -> None:
    current = _by_name(ledger).get(entry["name"])
    if current is not None and current.get("sha256") != entry["sha256"]:
        raise Refusal("ledger-mismatch")
    ledger["entries"] = [item for item in ledger["entries"] if item["name"] != entry["name"]]
    ledger["entries"].append(entry)


def _parse_items(plan: dict, allow_live: bool = False, require_opt_in: bool = False) -> tuple[Path, list[dict]]:
    if not isinstance(plan, dict):
        raise Refusal("bad-plan")
    unknown = set(plan) - {
        "version", "allowed_root", "allowed_dev", "allowed_ino",
        "mailbox", "as_of", "months", "closure", "items", "excluded", "pilot",
    }
    if unknown:
        raise Refusal("plan-unknown-key")
    excluded = plan.get("excluded", [])
    if not isinstance(excluded, list) or any(
        not isinstance(item, dict) or set(item) != {"path", "reason"}
        or not isinstance(item["path"], str) or not isinstance(item["reason"], str)
        for item in excluded
    ):
        raise Refusal("bad-plan")
    root = bind_allowed(
        plan.get("mailbox"),
        plan.get("allowed_root"),
        plan.get("allowed_dev"),
        plan.get("allowed_ino"),
        allow_live=allow_live,
        require_opt_in=require_opt_in,
    )
    items = plan.get("items")
    if not isinstance(items, list):
        raise Refusal("bad-plan")
    seen = set()
    parsed = []
    for raw in items:
        if not isinstance(raw, dict):
            raise Refusal("bad-plan")
        if set(raw) != {"seat", "name", "month", "source", "sha256"}:
            raise Refusal("plan-unknown-key")
        seat = _check_seat(raw.get("seat"))
        name = _check_name(raw.get("name"))
        source = raw.get("source")
        digest = raw.get("sha256")
        if source != f"{seat}/processed/{name}":
            raise Refusal("bad-plan")
        if not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise Refusal("bad-plan")
        item = {
            "seat": seat,
            "name": name,
            "month": _check_month(raw.get("month")),
            "source": source,
            "sha256": digest,
        }
        key = (item["seat"], item["name"])
        if key in seen:
            raise Refusal("duplicate-item")
        seen.add(key)
        parsed.append(item)
    parsed.sort(key=lambda item: (item["seat"], item["month"], item["name"]))
    return root, parsed


def _classify(root: Path, item: dict) -> str:
    seat_dir, processed = _seat_dirs(root, item["seat"])
    _refuse_archive_symlink(seat_dir, item["month"])
    source = processed / item["name"]
    dest = _month_dir(seat_dir, item["month"]) / item["name"]
    if source.parent != processed or dest.parent != _month_dir(seat_dir, item["month"]):
        raise Refusal("bad-name")
    source_link = _is_symlink(source)
    dest_link = _is_symlink(dest)
    if source_link or dest_link:
        raise Refusal("source-symlink" if source_link else "destination-symlink")
    source_exists = source.exists()
    dest_exists = dest.exists()
    if source_exists and _protected(source):
        raise Refusal("protected")
    if dest_exists and _protected(dest):
        raise Refusal("protected")
    if source_exists and _digest(_read_regular(source)) != item["sha256"]:
        raise Refusal("stale-plan")
    if dest_exists and not source_exists and _digest(_read_regular(dest)) != item["sha256"]:
        raise Refusal("stale-plan")
    if source_exists and dest_exists:
        if not _same_file(source, dest) or _digest(_read_regular(source)) != _digest(_read_regular(dest)):
            raise Refusal("destination-conflict")
        return "finish"
    if source_exists:
        if os.lstat(source).st_dev != _ancestor_dev(seat_dir, item["month"]):
            raise Refusal("exdev")
        return "move"
    if dest_exists:
        return "record"
    raise Refusal("source-missing")


def _link(source: Path, dest: Path) -> None:
    try:
        os.link(source, dest)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise Refusal("exdev") from exc
        if exc.errno == errno.EEXIST:
            raise Refusal("destination-conflict") from exc
        raise


def _ledger_matches(root: Path, item: dict) -> bool:
    month_dir = _month_dir(root / item["seat"], item["month"])
    ledger = _load_ledger(month_dir, item["seat"], item["month"])
    current = _by_name(ledger).get(item["name"])
    if current is None:
        return False
    data = _read_regular(month_dir / item["name"])
    return current.get("sha256") == _digest(data) and current.get("bytes") == len(data)


def _commit(root: Path, item: dict, hook) -> str:
    action = _classify(root, item)
    seat_dir, _processed = _seat_dirs(root, item["seat"])
    month_dir, created = _ensure_month(seat_dir, item["month"])
    source = seat_dir / "processed" / item["name"]
    dest = month_dir / item["name"]
    if action == "move":
        before = _read_regular(source)
        try:
            _link(source, dest)
        except Refusal:
            _remove_created(created)
            raise
        if hook is not None:
            hook("after-link", item)
        after = _read_regular(dest)
        if after != before or not _same_file(source, dest):
            raise Refusal("hash-mismatch")
        os.unlink(source)
        entry = _entry(item["name"], after)
    elif action == "finish":
        after = _read_regular(dest)
        if _read_regular(source) != after or not _same_file(source, dest):
            raise Refusal("destination-conflict")
        os.unlink(source)
        entry = _entry(item["name"], after)
    elif action == "record":
        after = _read_regular(dest)
        entry = _entry(item["name"], after)
    else:
        raise Refusal("bad-plan")
    if hook is not None:
        hook("before-ledger", item)
    ledger = _load_ledger(month_dir, item["seat"], item["month"])
    _upsert(ledger, entry)
    _store_ledger(month_dir, ledger)
    if hook is not None:
        hook("after-commit", item)
    return {"move": "moved", "finish": "resumed", "record": "resumed"}[action]


def apply_plan(plan: dict, hook=None, allow_live: bool = False, require_opt_in: bool = False) -> dict:
    """Move planned letters. A Refusal raised in preflight writes nothing."""
    root, items = _parse_items(plan, allow_live=allow_live, require_opt_in=require_opt_in)
    for item in items:
        _classify(root, item)
    result = {"moved": [], "resumed": [], "unchanged": []}
    for item in items:
        action = _classify(root, item)
        if action == "record" and _ledger_matches(root, item):
            result["unchanged"].append(item["name"])
            continue
        result[_commit(root, item, hook)].append(item["name"])
    return result


def _archive_letters(month_dir: Path) -> list[Path]:
    found = []
    for path in month_dir.iterdir():
        if path.name in (LEDGER_NAME, ".ledger.json.tmp"):
            continue
        if _is_symlink(path):
            if path.name.endswith(".md"):
                raise Refusal("destination-symlink")
            continue
        if path.is_file() and path.name.endswith(".md"):
            found.append(path)
    return found


def _restore_action(processed: Path, month_dir: Path, entry: dict) -> str:
    name = entry["name"]
    source = processed / name
    dest = month_dir / name
    if _is_symlink(source):
        raise Refusal("source-symlink")
    if _is_symlink(dest):
        raise Refusal("destination-symlink")
    if source.exists() and _protected(source):
        raise Refusal("protected")
    if dest.exists() and _protected(dest):
        raise Refusal("protected")
    if dest.exists() and source.exists():
        data = _read_regular(dest)
        if _digest(data) != entry["sha256"] or len(data) != entry["bytes"]:
            raise Refusal("ledger-mismatch")
        if not _same_file(source, dest) or _read_regular(source) != data:
            raise Refusal("restore-conflict")
        return "unlink-archive"
    if dest.exists():
        data = _read_regular(dest)
        if _digest(data) != entry["sha256"] or len(data) != entry["bytes"]:
            raise Refusal("ledger-mismatch")
        if os.lstat(dest).st_dev != os.lstat(processed).st_dev:
            raise Refusal("exdev")
        return "link-back"
    if source.exists():
        data = _read_regular(source)
        if _digest(data) != entry["sha256"] or len(data) != entry["bytes"]:
            raise Refusal("ledger-mismatch")
        return "drop"
    raise Refusal("restore-missing")


def _drop_entry(month_dir: Path, seat: str, month: str, name: str) -> None:
    ledger = _load_ledger(month_dir, seat, month)
    ledger["entries"] = [entry for entry in ledger["entries"] if entry["name"] != name]
    if ledger["entries"]:
        _store_ledger(month_dir, ledger)
        return
    path = month_dir / LEDGER_NAME
    if path.exists() and not _is_symlink(path):
        os.unlink(path)
        dir_fd = os.open(month_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def restore_month(mailbox: str, seat: str, month: str, allowed_root: str, allowed_dev: int, allowed_ino: int, hook=None, allow_live: bool = False) -> dict:
    """Put one month's ledgered letters back into that seat's processed directory."""
    root = bind_allowed(mailbox, allowed_root, allowed_dev, allowed_ino, allow_live=allow_live)
    seat = _check_seat(seat)
    month = _check_month(month)
    seat_dir, processed = _seat_dirs(root, seat)
    _refuse_archive_symlink(seat_dir, month)
    month_dir = _month_dir(seat_dir, month)
    if not month_dir.exists():
        return {"restored": [], "unchanged": []}
    _require_real_dir(month_dir, "month-symlink")
    ledger = _load_ledger(month_dir, seat, month)
    recorded = {entry["name"] for entry in ledger["entries"]}
    for path in _archive_letters(month_dir):
        if path.name not in recorded:
            raise Refusal("unrecorded-letter")
    entries = sorted(ledger["entries"], key=lambda entry: entry["name"])
    for entry in entries:
        _restore_action(processed, month_dir, entry)
    result = {"restored": [], "unchanged": []}
    for entry in entries:
        name = entry["name"]
        source = processed / name
        dest = month_dir / name
        action = _restore_action(processed, month_dir, entry)
        item = {"seat": seat, "name": name, "month": month}
        if action == "link-back":
            before = _read_regular(dest)
            _link(dest, source)
            if hook is not None:
                hook("after-link", item)
            if _read_regular(source) != before or not _same_file(source, dest):
                raise Refusal("hash-mismatch")
            os.unlink(dest)
            bucket = "restored"
        elif action == "unlink-archive":
            os.unlink(dest)
            bucket = "restored"
        else:
            bucket = "unchanged"
        if hook is not None:
            hook("before-ledger", item)
        _drop_entry(month_dir, seat, month, name)
        if hook is not None:
            hook("after-commit", item)
        result[bucket].append(name)
    return result
