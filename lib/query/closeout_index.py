"""Per-closeout disposable index with manifest-bound rebuilds."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote

from envelopes import publication_time
from scanner import Entry

SCHEMA = "closeout-index-v1"
ROUTING_SCHEMA = "closeout-routing-v2"
TOOL = "closeout-ledger-prototype-20261220"
IO_COUNTERS = {"boxes_opened": 0, "letter_files_read": 0}


def reset_io_counters():
    for key in IO_COUNTERS:
        IO_COUNTERS[key] = 0


class Incomplete(ValueError):
    pass


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_lines(manifest):
    """The manifest's rows: a header object with a valid closeout_date, then
    one object per letter. Anything else is refused by name."""
    try:
        lines = [json.loads(line) for line in manifest.read_text().splitlines()]
    except ValueError:
        raise Incomplete("closeout_manifest_invalid")
    if not lines or not all(isinstance(line, dict) for line in lines) \
            or publication_time({"sent": lines[0].get("closeout_date")})[0] is None:
        raise Incomplete("closeout_manifest_invalid")
    return lines


def _token(identity):
    tail = identity.rsplit("-", 1)[-1]
    return tail if len(tail) == 8 and all(c in "0123456789abcdef" for c in tail) else hashlib.sha256(identity.encode()).hexdigest()[:8]


def _entry(row):
    source_ref, basename, location, fields_json, issue = row
    return Entry(source_ref, basename, location, json.loads(fields_json) if fields_json else None, issue)


def build_index(root, box):
    root = Path(root).resolve()
    directory = root / ".closeout" / box
    manifest = directory / "manifest.jsonl"
    sidecar = directory / "manifest.sha256"
    if not sidecar.is_file() or sidecar.is_symlink():
        raise Incomplete("closeout_manifest_hash_missing")
    expected = sidecar.read_text().strip()
    if _hash(manifest) != expected:
        raise Incomplete("closeout_manifest_changed")
    items = _manifest_lines(manifest)[1:]
    fd, temporary = tempfile.mkstemp(prefix="index-", dir=directory)
    os.close(fd)
    connection = None
    try:
        connection = sqlite3.connect(temporary)
        connection.executescript("""
            CREATE TABLE letters(
                id TEXT PRIMARY KEY,
                token TEXT NOT NULL,
                seat TEXT NOT NULL,
                path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                from_seat TEXT NOT NULL,
                to_seat TEXT NOT NULL,
                type TEXT NOT NULL,
                sent TEXT,
                id_time TEXT,
                re TEXT NOT NULL,
                thread TEXT NOT NULL,
                supersedes TEXT NOT NULL,
                requires_ack TEXT NOT NULL,
                closure TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                basename TEXT NOT NULL,
                location TEXT NOT NULL,
                fields_json TEXT NOT NULL,
                issue TEXT
            );
            CREATE INDEX letters_token ON letters(token);
            CREATE INDEX letters_re ON letters(re);
            CREATE INDEX letters_thread ON letters(thread);
            CREATE INDEX letters_supersedes ON letters(supersedes);
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        rows = []
        for item in items:
            identity = item["id"]
            fields = {
                "id": item["id"],
                "from": item["from"],
                "to": item["to"],
                "type": item.get("kind", item["type"]),
                "sent": item.get("manifest_sent", item.get("sent")),
                "re": item["re"],
                "thread": item["thread"],
                "supersedes": item.get("supersedes", ""),
                "requires_ack": "true" if item["requires_ack"] else "false",
            }
            fields["requires_ack"] = "true" if item["requires_ack"] else "false"
            rows.append((
                identity, _token(identity), item["seat"], item["filename"], item["sha256"], item["size"],
                item["from"], item["to"], item.get("kind", item["type"]), item.get("manifest_sent", item.get("sent")), item.get("id_time"),
                item["re"], item["thread"], item.get("supersedes", ""),
                "true" if item["requires_ack"] else "false", item["closure_state"],
                item["filename"], os.path.basename(item["filename"]), str(os.path.dirname(item["filename"])),
                json.dumps(fields, sort_keys=True), None,
            ))
        connection.executemany("INSERT INTO letters VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        meta = {
            "schema": SCHEMA,
            "tool": TOOL,
            "manifest_size": manifest.stat().st_size,
            "manifest_mtime_ns": manifest.stat().st_mtime_ns,
            "manifest_sha256": expected,
            "letter_count": len(items),
        }
        connection.executemany("INSERT INTO meta VALUES (?, ?)", list(meta.items()))
        connection.commit()
        connection.close()
        connection = None
        os.replace(temporary, directory / "index.sqlite")
        (directory / "index.sha256").write_text(_hash(directory / "index.sqlite") + "\n")
    except BaseException:
        if connection is not None:
            connection.close()
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return {"box": box, "letters": len(items), "database": str(directory / "index.sqlite")}


def _load(root, box):
    directory = Path(root).resolve() / ".closeout" / box
    manifest = directory / "manifest.jsonl"
    database = directory / "index.sqlite"
    sidecar = directory / "manifest.sha256"
    if not sidecar.is_file() or sidecar.is_symlink():
        raise Incomplete("closeout_manifest_hash_missing")
    if not database.is_file() or database.is_symlink():
        raise Incomplete("closeout_index_missing")
    index_hash = directory / "index.sha256"
    if not index_hash.is_file() or index_hash.is_symlink():
        raise Incomplete("closeout_index_hash_missing")
    if _hash(database) != index_hash.read_text().strip():
        raise Incomplete("closeout_index_changed")
    connection = None
    try:
        IO_COUNTERS["boxes_opened"] += 1
        connection = sqlite3.connect(f"file:{quote(str(database))}?immutable=1", uri=True, timeout=0)
        meta = dict(connection.execute("SELECT key, value FROM meta"))
        if meta.get("schema") != SCHEMA or meta.get("tool") != TOOL:
            raise Incomplete("closeout_index_incompatible")
        manifest_hash = _hash(manifest)
        if manifest_hash != meta["manifest_sha256"] or manifest_hash != sidecar.read_text().strip():
            raise Incomplete("closeout_manifest_changed")
        if int(meta["manifest_size"]) != manifest.stat().st_size or int(meta["manifest_mtime_ns"]) != manifest.stat().st_mtime_ns:
            raise Incomplete("closeout_index_stale")
        connection.execute("PRAGMA query_only = ON")
        return connection
    except Incomplete:
        if connection is not None:
            connection.close()
        raise
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        if connection is not None:
            connection.close()
        raise Incomplete("closeout_index_unreadable")


def _load_for_build(root, box):
    try:
        return _load(root, box)
    except Incomplete as error:
        if str(error) != "closeout_index_stale":
            raise
        build_index(root, box)
        return _load(root, box)


def build_routing(root):
    root = Path(root).resolve()
    directory = root / ".closeout"
    fd, temporary = tempfile.mkstemp(prefix="routing-", dir=directory)
    os.close(fd)
    connection = None
    try:
        connection = sqlite3.connect(temporary)
        connection.executescript("""
            CREATE TABLE boxes(
                name TEXT PRIMARY KEY,
                manifest_sha256 TEXT NOT NULL,
                letter_count INTEGER NOT NULL
            );
            CREATE TABLE routes(
                kind INTEGER NOT NULL,
                key TEXT NOT NULL,
                box TEXT NOT NULL,
                PRIMARY KEY(kind, key, box)
            );
            CREATE INDEX routes_key ON routes(kind, key);
            CREATE TABLE file_sizes(path TEXT PRIMARY KEY, size INTEGER NOT NULL);
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        for path in _boxes(root):
            box = path.name
            local = _load_for_build(root, box)
            try:
                meta = dict(local.execute("SELECT key, value FROM meta"))
                letters = local.execute("SELECT id, token, re, supersedes, path, size FROM letters").fetchall()
            finally:
                local.close()
            connection.execute(
                "INSERT INTO boxes VALUES (?, ?, ?)",
                (box, meta["manifest_sha256"], int(meta["letter_count"])),
            )
            routes = set()
            connection.executemany("INSERT INTO file_sizes VALUES (?, ?)", [(row[4], row[5]) for row in letters])
            for identity, token, reply_to, supersedes, filename, size in letters:
                routes.add((0, identity, box))
                routes.add((1, token, box))
                routes.add((4, filename, box))
                if reply_to:
                    routes.add((2, reply_to, box))
                if supersedes:
                    routes.add((3, supersedes, box))
            connection.executemany("INSERT INTO routes VALUES (?, ?, ?)", routes)
        connection.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("schema", ROUTING_SCHEMA),
            ("tool", TOOL),
        ])
        connection.commit()
        connection.close()
        connection = None
        os.replace(temporary, directory / "routing.sqlite")
        (directory / "routing.sha256").write_text(_hash(directory / "routing.sqlite") + "\n")
    except BaseException:
        if connection is not None:
            connection.close()
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return {"boxes": len(_boxes(root)), "database": str(directory / "routing.sqlite")}


def _load_routing(root):
    directory = Path(root).resolve() / ".closeout"
    database = directory / "routing.sqlite"
    if not database.is_file() or database.is_symlink():
        raise Incomplete("closeout_routing_missing")
    routing_hash = directory / "routing.sha256"
    if not routing_hash.is_file() or routing_hash.is_symlink():
        raise Incomplete("closeout_routing_hash_missing")
    if _hash(database) != routing_hash.read_text().strip():
        raise Incomplete("closeout_routing_changed")
    connection = None
    try:
        connection = sqlite3.connect(f"file:{quote(str(database))}?immutable=1", uri=True, timeout=0)
        meta = dict(connection.execute("SELECT key, value FROM meta"))
        if meta.get("schema") != ROUTING_SCHEMA or meta.get("tool") != TOOL:
            raise Incomplete("closeout_routing_incompatible")
        names = [row[0] for row in connection.execute("SELECT name FROM boxes ORDER BY name")]
        box_paths = _boxes(root)
        if names != [path.name for path in box_paths]:
            raise Incomplete("closeout_routing_changed")
        manifest_chain(root)
        connection.execute("PRAGMA query_only = ON")
        return connection
    except Incomplete:
        if connection is not None:
            connection.close()
        raise
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        if connection is not None:
            connection.close()
        raise Incomplete("closeout_routing_unreadable")


def _routing_boxes(root, identities, kinds, routing=None):
    directory = Path(root).resolve() / ".closeout"
    if not directory.is_dir():
        return []
    connection = routing if routing is not None else _load_routing(root)
    try:
        boxes = set()
        kind_slots = ",".join("?" for _ in kinds)
        for start in range(0, len(identities), 300):
            chunk = identities[start:start + 300]
            if not chunk:
                continue
            key_slots = ",".join("?" for _ in chunk)
            boxes.update(row[0] for row in connection.execute(f"""
                SELECT DISTINCT box FROM routes
                WHERE kind IN ({kind_slots}) AND key IN ({key_slots})
            """, (*kinds, *chunk)))
        return sorted(boxes)
    except sqlite3.Error:
        raise Incomplete("closeout_routing_unreadable")
    finally:
        if routing is None:
            connection.close()


def covered_paths(root, routing=None):
    if not (Path(root).resolve() / ".closeout").is_dir():
        return set()
    connection = routing if routing is not None else _load_routing(root)
    try:
        return {row[0]: row[1] for row in connection.execute("SELECT path, size FROM file_sizes")}
    except sqlite3.Error:
        raise Incomplete("closeout_routing_unreadable")
    finally:
        if routing is None:
            connection.close()


def _rows(connection, sql, values=()):
    try:
        return [_entry(row) for row in connection.execute(sql, values).fetchall()]
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        raise Incomplete("closeout_index_unreadable")


def _boxes(root):
    directory = Path(root).resolve() / ".closeout"
    if not directory.is_dir():
        return []
    return sorted(
        path for path in directory.iterdir()
        if path.is_dir() and not path.is_symlink() and (path / "manifest.jsonl").is_file()
    )


def _related_once(root, identities, routing=None):
    identities = sorted(set(identities))
    entries = []
    for box in _routing_boxes(root, identities, (0, 2, 3), routing):
        connection = _load(root, box)
        try:
            for start in range(0, len(identities), 300):
                chunk = identities[start:start + 300]
                placeholders = ",".join("?" for _ in chunk)
                entries.extend(_rows(connection, f"""
                    SELECT source_ref, basename, location, fields_json, issue FROM letters
                    WHERE id IN ({placeholders}) OR re IN ({placeholders}) OR supersedes IN ({placeholders})
                """, (*chunk, *chunk, *chunk)))
        finally:
            connection.close()
    return entries


def manifest_chain(root, validate=True, unfinished=None):
    """unfinished: (closeout id, manifest sha256) of one closeout whose sidecar
    write may have been interrupted; its manifest must still hash to that value."""
    entries = []
    for path in _boxes(root):
        manifest = path / "manifest.jsonl"
        sidecar = path / "manifest.sha256"
        digest = _hash(manifest)
        if not sidecar.exists() and not sidecar.is_symlink() and (path.name, digest) == unfinished:
            pass
        elif not sidecar.is_file() or sidecar.is_symlink():
            raise Incomplete("closeout_manifest_hash_missing")
        elif digest != sidecar.read_text().strip():
            raise Incomplete("closeout_manifest_changed")
        lines = _manifest_lines(manifest)
        closeout_date = publication_time({"sent": lines[0].get("closeout_date")})[0]
        entries.append((closeout_date, path.name, digest, lines))
    entries.sort(key=lambda item: item[0])
    previous = None
    for _, _, digest, lines in entries:
        if validate and lines[0].get("previous_manifest_sha256") != previous:
            raise Incomplete("closeout_chain_changed")
        previous = digest
    return entries


def related(root, identities, routing=None):
    seen = set(identities)
    pending = set(identities)
    entries = {}
    while pending:
        batch = _related_once(root, pending, routing)
        for entry in batch:
            entries[entry.source_ref] = entry
        fetched = {entry.fields.get("id") for entry in batch if entry.fields is not None and entry.fields.get("id")}
        pending = fetched - seen
        seen.update(fetched)
    return [entries[key] for key in sorted(entries)]


def all_entries(root):
    entries = []
    for box in _boxes(root):
        connection = _load(root, box)
        try:
            entries.extend(_rows(connection, "SELECT source_ref, basename, location, fields_json, issue FROM letters"))
        finally:
            connection.close()
    return entries


def closed_counts(root, routing=None):
    if not (Path(root).resolve() / ".closeout").is_dir():
        return 0, 0
    connection = routing if routing is not None else _load_routing(root)
    try:
        return connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(letter_count), 0) FROM boxes").fetchone()
    except sqlite3.Error:
        raise Incomplete("closeout_routing_unreadable")
    finally:
        if routing is None:
            connection.close()


def verify_archived(root, path):
    """The bytes of an archived letter, read once and checked against the
    closeout index that lists its path. None when no closeout lists it."""
    root = Path(root).resolve()
    for box in _boxes(root):
        connection = _load(root, box.name)
        try:
            row = connection.execute("SELECT sha256 FROM letters WHERE path = ?", (path,)).fetchone()
        except sqlite3.Error:
            raise Incomplete("closeout_index_unreadable")
        finally:
            connection.close()
        if row:
            IO_COUNTERS["letter_files_read"] += 1
            with (root / path).open("rb") as stream:
                content = stream.read()
            if hashlib.sha256(content).hexdigest() != row[0]:
                raise Incomplete("closeout_letter_changed")
            return content
    return None


def exact(root, reference):
    hits = []
    for box in _routing_boxes(root, [reference], (0, 1)):
        connection = _load(root, box)
        try:
            hits.extend(connection.execute(
                "SELECT path, sha256 FROM letters WHERE id = ? OR token = ?", (reference, reference)).fetchall())
        except sqlite3.Error:
            raise Incomplete("closeout_index_unreadable")
        finally:
            connection.close()
    if len(hits) > 1:
        raise ValueError("ambiguous_message")
    if not hits:
        return None
    path, expected = hits[0]
    IO_COUNTERS["letter_files_read"] += 1
    if _hash(Path(root).resolve() / path) != expected:
        raise Incomplete("closeout_letter_changed")
    return path
