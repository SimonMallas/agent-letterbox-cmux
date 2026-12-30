"""Closeout acceleration for compat owed, with unchanged non-owed queries."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest

from test_query import MailboxCase
import closeout_index
import closeout_owed
from graph import evaluate
from owed import owed_document
from scope import collect


NOW = dt.datetime(2026, 2, 1, tzinfo=dt.timezone.utc)


class CloseoutOwedTests(MailboxCase):
    def closeout(self):
        archive = self.box / "beta/archive/processed/2026-12"
        archive.mkdir(parents=True)
        old = self.letter(
            "2026-01-01T000000-alpha-info-old-0123abcd",
            agent="beta", folder="archive/processed/2026-12",
            type="info", requires_ack="false", sent="2026-01-01T00:00:00Z",
        )
        relative = str(old.relative_to(self.box))
        row = {
            "id": old.stem, "seat": "beta", "filename": relative,
            "sha256": hashlib.sha256(old.read_bytes()).hexdigest(),
            "size": old.stat().st_size, "from": "alpha", "to": "beta",
            "type": "letter", "kind": "info", "manifest_sent": "2026-01-01T00:00:00Z",
            "id_time": None, "re": "", "thread": old.stem, "supersedes": "",
            "requires_ack": False, "closure_state": "closed", "closing_letter": "info only, filed",
        }
        directory = self.box / ".closeout/2026-12"
        directory.mkdir(parents=True)
        manifest = directory / "manifest.jsonl"
        manifest.write_text("\n".join([
            json.dumps({"type": "closeout", "closeout_date": "2026-02-01T00:00:00Z"}, sort_keys=True),
            json.dumps(row, sort_keys=True),
        ]) + "\n")
        (directory / "manifest.sha256").write_text(hashlib.sha256(manifest.read_bytes()).hexdigest() + "\n")
        closeout_index.build_index(self.box, "2026-12")
        closeout_index.build_routing(self.box)
        return old

    def owed(self, code=0):
        result = self.command("query", "view=owed", "to=beta", "--now", "2026-02-01T00:00:00Z")
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_owed_parity_and_sparse_miss_counters(self):
        self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false")
        expected = owed_document(evaluate(collect(str(self.box), None)), str(self.box), "beta", limit=20, now=NOW)
        actual = self.owed()
        self.assertEqual(actual["scope"]["closeout"], {
            "closeout_used": True, "closed_boxes": 1, "closed_letters": 1, "related_only": True,
        })
        self.assertEqual({key: value for key, value in actual.items() if key != "scope"},
                         {key: value for key, value in expected.items() if key != "scope"})
        closeout_index.reset_io_counters()
        scan, evidence = closeout_owed.live_scan(self.box, "beta")
        self.assertTrue(evidence["closeout_used"])
        self.assertEqual(closeout_index.IO_COUNTERS, {"boxes_opened": 0, "letter_files_read": 0})
        self.assertEqual([entry.basename for entry in scan.entries],
                         ["2026-01-02T000000-alpha-info-live-0123abce.md"])

    def test_related_archive_is_included_without_letter_payload_reads(self):
        old = self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false", re=old.stem)
        closeout_index.reset_io_counters()
        scan, evidence = closeout_owed.live_scan(self.box, "beta")
        self.assertTrue(evidence["closeout_used"])
        self.assertEqual(closeout_index.IO_COUNTERS, {"boxes_opened": 1, "letter_files_read": 0})
        self.assertIn(old.name, [entry.basename for entry in scan.entries])
        self.assertTrue(self.owed()["complete"])

    def test_non_owed_query_still_reads_the_full_archive(self):
        self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false")
        result = self.query("type=info", compat=True)
        self.assertEqual(result["observed_counts"]["selected"], 2)

    def test_uncovered_archive_falls_back_to_full_scan(self):
        self.closeout()
        request = self.letter("2026-01-02T000000-alpha-request-live-0123abce")
        (self.box / "alpha/archive/processed/2026-12").mkdir(parents=True)
        self.letter(
            "2026-01-02T000001-beta-result-live-0123abcf",
            agent="alpha", folder="archive/processed/2026-12",
            **{"from": "beta", "to": "alpha"}, type="result", re=request.stem,
        )
        expected = owed_document(evaluate(collect(str(self.box), None)), str(self.box), "beta", limit=20, now=NOW)
        actual = self.owed()
        self.assertEqual(actual["scope"]["closeout"], {"closeout_used": False, "fallback": "archive_coverage"})
        self.assertEqual({key: value for key, value in actual.items() if key != "scope"},
                         {key: value for key, value in expected.items() if key != "scope"})

    def test_empty_closeout_month_falls_back_to_full_scan(self):
        self.closeout()
        (self.box / ".closeout/2027-01").mkdir()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false")
        actual = self.owed()
        self.assertEqual(actual["scope"]["closeout"], {"closeout_used": False, "fallback": "archive_coverage"})

    def test_archived_supersedes_edge_is_preserved(self):
        self.closeout()
        live = self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false")
        manifest = self.box / ".closeout/2026-12/manifest.jsonl"
        lines = [json.loads(line) for line in manifest.read_text().splitlines()]
        lines[1]["supersedes"] = live.stem
        manifest.write_text("\n".join(json.dumps(line, sort_keys=True) for line in lines) + "\n")
        (manifest.parent / "manifest.sha256").write_text(hashlib.sha256(manifest.read_bytes()).hexdigest() + "\n")
        closeout_index.build_index(self.box, "2026-12")
        closeout_index.build_routing(self.box)
        expected = owed_document(evaluate(collect(str(self.box), None)), str(self.box), "beta", limit=20, now=NOW)
        actual = self.owed()
        self.assertEqual({key: value for key, value in actual.items() if key != "scope"},
                         {key: value for key, value in expected.items() if key != "scope"})

    def test_damaged_box_index_fails_closed(self):
        old = self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false", re=old.stem)
        (self.box / ".closeout/2026-12/index.sqlite").write_bytes(b"not sqlite")
        result = self.owed(code=2)
        self.assertEqual(result["error"], "closeout_index_changed")

    def test_semantic_index_row_deletion_fails_closed(self):
        old = self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false", re=old.stem)
        scan, _ = closeout_owed.live_scan(self.box, "beta")
        self.assertIn(old.name, [entry.basename for entry in scan.entries])
        with sqlite3.connect(self.box / ".closeout/2026-12/index.sqlite") as connection:
            connection.execute("DELETE FROM letters WHERE id = ?", (old.stem,))
            connection.commit()
        result = self.owed(code=2)
        self.assertEqual(result["error"], "closeout_index_changed")

    def test_semantic_index_wrong_relation_fails_closed(self):
        old = self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false", re=old.stem)
        with sqlite3.connect(self.box / ".closeout/2026-12/index.sqlite") as connection:
            connection.execute("UPDATE letters SET re = ? WHERE id = ?", ("2020-01-01T000000-alpha-request-wrong-0123abcd", old.stem))
            connection.commit()
        result = self.owed(code=2)
        self.assertEqual(result["error"], "closeout_index_changed")

    def test_semantic_routing_row_deletion_fails_closed(self):
        old = self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false", re=old.stem)
        with sqlite3.connect(self.box / ".closeout/routing.sqlite") as connection:
            connection.execute("DELETE FROM routes WHERE key = ?", (old.stem,))
            connection.commit()
        result = self.owed(code=2)
        self.assertEqual(result["error"], "closeout_routing_changed")

    def test_semantic_routing_box_metadata_fails_closed(self):
        self.closeout()
        with sqlite3.connect(self.box / ".closeout/routing.sqlite") as connection:
            connection.execute("UPDATE boxes SET letter_count = 99")
            connection.commit()
        result = self.owed(code=2)
        self.assertEqual(result["error"], "closeout_routing_changed")

    def test_older_valid_index_copy_falls_back_to_full_scan(self):
        old = self.closeout()
        backup = self.work / "index-old.sqlite"
        backup.write_bytes((self.box / ".closeout/2026-12/index.sqlite").read_bytes())
        added = self.letter("2026-01-03T000000-alpha-info-added-0123abce", agent="beta",
                            folder="archive/processed/2026-12", type="info", requires_ack="false")
        manifest = self.box / ".closeout/2026-12/manifest.jsonl"
        lines = [json.loads(line) for line in manifest.read_text().splitlines()]
        row = dict(lines[1])
        row.update({
            "id": added.stem,
            "filename": str(added.relative_to(self.box)),
            "sha256": hashlib.sha256(added.read_bytes()).hexdigest(),
            "size": added.stat().st_size,
        })
        lines.append(row)
        manifest.write_text("\n".join(json.dumps(line, sort_keys=True) for line in lines) + "\n")
        (manifest.parent / "manifest.sha256").write_text(hashlib.sha256(manifest.read_bytes()).hexdigest() + "\n")
        closeout_index.build_index(self.box, "2026-12")
        (self.box / ".closeout/2026-12/index.sqlite").write_bytes(backup.read_bytes())
        result = self.owed()
        self.assertEqual(result["scope"]["closeout"], {"closeout_used": False, "fallback": "archive_coverage"})

    def test_max_names_is_preserved(self):
        self.closeout()
        self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false")
        self.letter("2026-01-03T000000-alpha-info-other-0123abd0", type="info", requires_ack="false")
        result = self.command("query", "view=owed", "to=beta", "--max-names", "1")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertFalse(json.loads(result.stdout)["complete"])

    def test_missing_routing_is_not_rebuilt_by_a_query(self):
        self.closeout()
        routing = self.box / ".closeout/routing.sqlite"
        routing.unlink()
        result = self.owed(code=2)
        self.assertEqual(result["error"], "closeout_routing_missing")
        self.assertFalse(routing.exists())

    def test_same_size_manifest_edit_with_restored_mtime_fails_closed(self):
        old = self.closeout()
        manifest = self.box / ".closeout/2026-12/manifest.jsonl"
        lines = [json.loads(line) for line in manifest.read_text().splitlines()]
        lines[1]["re"] = old.stem
        manifest.write_text("\n".join(json.dumps(line, sort_keys=True) for line in lines) + "\n")
        (manifest.parent / "manifest.sha256").write_text(hashlib.sha256(manifest.read_bytes()).hexdigest() + "\n")
        closeout_index.build_index(self.box, "2026-12")
        closeout_index.build_routing(self.box)
        live = self.letter("2026-01-02T000000-alpha-info-live-0123abce", type="info", requires_ack="false",
                           re="2026-01-02T000000-alpha-info-live-0123abce")
        stat = manifest.stat()
        lines[1]["re"] = live.stem
        manifest.write_text("\n".join(json.dumps(line, sort_keys=True) for line in lines) + "\n")
        os.utime(manifest, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        result = self.owed(code=2)
        self.assertEqual(result["error"], "closeout_manifest_changed")

    def test_symlink_archive_falls_back_to_the_refusing_full_scan(self):
        self.closeout()
        archive = self.box / "beta/archive"
        target = self.work / "archive-copy"
        archive.rename(target)
        archive.symlink_to(target, target_is_directory=True)
        result = self.owed(code=2)
        self.assertFalse(result["complete"])

    def test_duplicate_id_in_another_closeout_box_is_not_lost(self):
        old = self.closeout()
        request = self.letter("2026-01-02T000000-alpha-request-live-0123abce")
        (self.box / "alpha/archive/processed/2027-01").mkdir(parents=True)
        duplicate = self.letter(
            old.stem, agent="alpha", folder="archive/processed/2027-01",
            **{"from": "beta", "to": "alpha"}, type="result", re=request.stem, requires_ack="false",
        )
        directory = self.box / ".closeout/2027-01"
        directory.mkdir(parents=True)
        row = {
            "id": old.stem, "seat": "alpha", "filename": str(duplicate.relative_to(self.box)),
            "sha256": hashlib.sha256(duplicate.read_bytes()).hexdigest(),
            "size": duplicate.stat().st_size, "from": "beta", "to": "alpha",
            "type": "letter", "kind": "result", "manifest_sent": "2026-01-01T12:00:00Z",
            "id_time": None, "re": request.stem, "thread": request.stem, "supersedes": "",
            "requires_ack": False, "closure_state": "closed", "closing_letter": "info only, filed",
        }
        manifest = directory / "manifest.jsonl"
        previous_manifest = self.box / ".closeout/2026-12/manifest.jsonl"
        manifest.write_text("\n".join([
            json.dumps({"type": "closeout", "closeout_date": "2027-01-01T00:00:00Z",
                        "previous_manifest_sha256": hashlib.sha256(previous_manifest.read_bytes()).hexdigest()}, sort_keys=True),
            json.dumps(row, sort_keys=True),
        ]) + "\n")
        (directory / "manifest.sha256").write_text(hashlib.sha256(manifest.read_bytes()).hexdigest() + "\n")
        closeout_index.build_index(self.box, "2027-01")
        closeout_index.build_routing(self.box)
        expected = owed_document(evaluate(collect(str(self.box), None)), str(self.box), "beta", limit=20, now=NOW)
        actual = self.owed()
        self.assertEqual({key: value for key, value in actual.items() if key != "scope"},
                         {key: value for key, value in expected.items() if key != "scope"})

    def test_invalid_archive_month_falls_back_to_the_refusing_full_scan(self):
        self.closeout()
        (self.box / "beta/archive/processed/not-a-month").mkdir()
        result = self.owed(code=2)
        self.assertFalse(result["complete"])
        self.assertEqual(result["scope"]["closeout"]["fallback"], "archive_coverage")

    def test_symlinked_archive_leaf_falls_back_to_the_refusing_full_scan(self):
        old = self.closeout()
        target = self.work / "archived-letter-copy.md"
        old.rename(target)
        old.symlink_to(target)
        result = self.owed(code=2)
        self.assertFalse(result["complete"])
        self.assertEqual(result["scope"]["closeout"]["fallback"], "archive_coverage")

    def test_closeout_cli_plan_apply_and_rollback(self):
        output = self.work / "closeout-plan.json"
        result = self.command("closeout", "plan", "--now", "2026-02-01T00:00:00Z", "--output", str(output))
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        plan_hash = json.loads(result.stdout)["plan_sha256"]
        for command in ("preflight", "apply", "rollback"):
            result = self.command("closeout", command, "--plan", str(output),
                                  "--expect-plan-sha256", plan_hash, "--allow-live")
            self.assertEqual(result.returncode, 0, (command, result.stdout, result.stderr))
            self.assertTrue(json.loads(result.stdout)["complete"])

    def test_emptied_archive_file_falls_back_to_incomplete_full_scan(self):
        old = self.closeout()
        old.write_text("")
        result = self.owed(code=2)
        self.assertFalse(result["complete"])
        self.assertEqual(result["scope"]["closeout"]["fallback"], "archive_coverage")

    def test_changed_manifest_fails_closed(self):
        self.closeout()
        (self.box / ".closeout/2026-12/manifest.sha256").write_text("0" * 64 + "\n")
        result = self.owed(code=2)
        self.assertFalse(result["complete"])
        self.assertEqual(result["error"], "closeout_manifest_changed")


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    unittest.main(verbosity=1)
