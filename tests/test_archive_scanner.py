"""Archive-aware compat scanner controls (synthetic, descriptor-bound)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib/query"))
import scanner  # noqa: E402


def letter(path, ident, **fields):
    values = {"id": ident, "from": "alpha", "to": "beta", "type": "request",
              "sent": "2026-11-01T12:00:00Z", "requires_ack": "true"}
    values.update(fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "".join(f"{k}: {v}\n" for k, v in values.items())
                    + "---\nbody\n", encoding="utf-8")


class ArchiveScannerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        for seat in ("alpha", "beta"):
            for folder in ("inbox", "processed"):
                (self.root / seat / folder).mkdir(parents=True)
        letter(self.root / "beta/archive/processed/2026-11/parent-a.md", "parent-a")
        letter(self.root / "beta/inbox/live-a.md", "live-a")

    def tearDown(self):
        self.temp.cleanup()

    def scan(self):
        fd = os.open(self.root, os.O_RDONLY)
        try:
            return scanner.scan(fd, ("alpha", "beta"))
        finally:
            os.close(fd)

    def test_monthly_archive_enumerated_with_exact_location(self):
        result = self.scan()
        self.assertTrue(result.complete, result.scope_issues)
        by_id = {e.fields["id"]: e for e in result.entries if e.fields}
        self.assertEqual(by_id["parent-a"].location,
                         "beta/archive/processed/2026-11")
        self.assertEqual(by_id["parent-a"].source_ref,
                         "beta/archive/processed/2026-11/parent-a.md")
        self.assertIn("archive/processed/YYYY-MM", result.folder_patterns)

    def test_bad_month_and_archive_junk_stay_incomplete(self):
        (self.root / "beta/archive/processed/2026-13").mkdir(parents=True)
        result = self.scan()
        self.assertFalse(result.complete)
        self.assertIn("unsupported_archive_layout",
                      [i.code for i in result.scope_issues])

    def test_symlinked_month_refused(self):
        target = self.root / "elsewhere"
        target.mkdir()
        letter(target / "x.md", "x")
        (self.root / "beta/archive/processed/2026-10").symlink_to(target)
        result = self.scan()
        self.assertFalse(result.complete)
        self.assertNotIn("x", {e.fields["id"] for e in result.entries if e.fields})


    def test_fullwidth_month_is_never_read(self):
        letter(self.root / "beta/archive/processed/２０２６-11/fullwidth.md", "fullwidth-x")
        result = self.scan()
        self.assertFalse(result.complete)
        self.assertNotIn("fullwidth-x",
                         {e.fields["id"] for e in result.entries if e.fields})

    def test_empty_month_still_declares_archive_scope(self):
        # Separate box whose only archive content is one empty month, so
        # the declaration cannot come from an accepted archive letter.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            for seat in ("alpha", "beta"):
                for folder in ("inbox", "processed"):
                    (root / seat / folder).mkdir(parents=True)
            (root / "beta/archive/processed/2027-01").mkdir(parents=True)
            letter(root / "beta/inbox/only-live.md", "only-live")
            fd = os.open(root, os.O_RDONLY)
            try:
                result = scanner.scan(fd, ("alpha", "beta"))
            finally:
                os.close(fd)
        self.assertTrue(result.complete, result.scope_issues)
        self.assertIn("archive/processed/YYYY-MM", result.folder_patterns)
        self.assertEqual([e.location for e in result.entries
                          if "/archive/" in e.location], [])

    def test_stray_names_at_archive_levels_stay_incomplete(self):
        (self.root / "beta/archive/.DS_Store").write_bytes(b"junk")
        self.assertFalse(self.scan().complete)
        (self.root / "beta/archive/.DS_Store").unlink()
        (self.root / "beta/archive/processed/.DS_Store").write_bytes(b"junk")
        self.assertFalse(self.scan().complete)


class ArchiveFiledCliTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        for seat in ("alpha", "beta"):
            for folder in ("inbox", "processed"):
                (self.root / seat / folder).mkdir(parents=True)
        letter(self.root / "beta/processed/2026-11-01T120000-alpha-info-filedlive-aaaa1111.md", "2026-11-01T120000-alpha-info-filedlive-aaaa1111",
               type="info", requires_ack="false")
        letter(self.root / "beta/archive/processed/2026-11/2026-11-02T120000-alpha-info-filedarch-bbbb2222.md", "2026-11-02T120000-alpha-info-filedarch-bbbb2222",
               type="info", requires_ack="false", sent="2026-11-02T12:00:00Z")
        letter(self.root / "beta/inbox/2026-11-03T120000-alpha-info-inboxopen-cccc3333.md", "2026-11-03T120000-alpha-info-inboxopen-cccc3333",
               type="info", requires_ack="false", sent="2026-11-03T12:00:00Z")
        self.env = dict(os.environ, LETTERBOX_DIR=str(self.root), LETTERBOX_AGENT="beta",
                        LETTERBOX_DOORBELL=str(ROOT / "adapters/noop.sh"))

    def tearDown(self):
        self.temp.cleanup()

    def query(self, *filters):
        import json
        import subprocess
        result = subprocess.run(["/bin/bash", str(ROOT / "bin/letterbox"),
                                 "query", "--compat-v2", *filters],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_archived_info_is_closed_not_open(self):
        data = self.query("state=open")
        ids = [c["identity"] for c in data["cards"]]
        self.assertIn("2026-11-03T120000-alpha-info-inboxopen-cccc3333", ids)
        self.assertNotIn("2026-11-02T120000-alpha-info-filedarch-bbbb2222", ids)
        self.assertNotIn("2026-11-01T120000-alpha-info-filedlive-aaaa1111", ids)
        closed = self.query("state=closed")
        closed_ids = [c["identity"] for c in closed["cards"]]
        self.assertIn("2026-11-02T120000-alpha-info-filedarch-bbbb2222", closed_ids)

    def test_live_and_archive_overlap_both_filed(self):
        letter(self.root / "beta/archive/processed/2026-11/2026-11-01T120000-alpha-info-filedlive-aaaa1111.md",
               "2026-11-01T120000-alpha-info-filedlive-aaaa1111",
               type="info", requires_ack="false")
        data = self.query("state=closed")
        card = [c for c in data["cards"]
                if c["identity"] == "2026-11-01T120000-alpha-info-filedlive-aaaa1111"]
        self.assertTrue(card)
        self.assertEqual(card[0]["state"], "closed")


if __name__ == "__main__":
    unittest.main()
