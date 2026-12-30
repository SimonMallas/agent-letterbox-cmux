"""W5b archive reader tests: read/reply/query over monthly archives."""
import hashlib
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/letterbox"
PARENT = "2026-11-01T000000-alpha-request-arch-aaaa0001"
DERIVED = PARENT + "--beta--result"


def letter(letter_id, sender, recipient, kind, body="body", re=None, requires_ack="false"):
    fields = ["---", f"id: {letter_id}", "sent: 2026-11-01T00:00:00Z",
              f"from: {sender}", f"to: {recipient}", f"type: {kind}",
              "re: " + (re or ""), "thread: " + (re or letter_id),
              f"requires_ack: {requires_ack}", "---", body]
    return ("\n".join(fields) + "\n").encode()


class ArchiveReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="archive-reader-")
        self.root = Path(self.temp.name).resolve()
        for seat in ("alpha", "beta"):
            for folder in ("inbox", "processed"):
                (self.root / seat / folder).mkdir(parents=True)
        self.doorbell = self.root / "record-doorbell.sh"
        self.doorbell.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$LETTERBOX_TEST_RING_LOG\"\n"
            "printf 'doorbell-outcome v=1 outcome=submitted reason=- target=fixture\\n'\n")
        self.doorbell.chmod(0o755)
        self.ring_log = self.root / "notifications.log"
        self.tools_temp = tempfile.TemporaryDirectory(prefix="archive-reader-tools-")
        tools = Path(self.tools_temp.name)
        (tools / "python3").symlink_to(sys.executable)
        self.env = dict(os.environ, LETTERBOX_DIR=str(self.root), LETTERBOX_AGENT="beta",
                        LETTERBOX_DOORBELL=str(self.doorbell),
                        LETTERBOX_TEST_RING_LOG=str(self.ring_log),
                        PATH=str(tools) + os.pathsep + os.environ["PATH"])
        self.parent_path = (self.root / "beta/archive/processed/2026-11" / (PARENT + ".md"))
        self.parent_path.parent.mkdir(parents=True)
        self.parent_path.write_bytes(letter(PARENT, "alpha", "beta", "request",
                                            body="archived parent body"))

    def tearDown(self):
        self.temp.cleanup()
        self.tools_temp.cleanup()

    def run_cli(self, *args, body=None):
        return subprocess.run(["/bin/bash", str(CLI), *args], env=self.env,
                              input=body, capture_output=True, text=True, timeout=20)

    def add_derived(self, seat_folder):
        path = self.root / seat_folder / (DERIVED + ".md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(letter(DERIVED, "beta", "alpha", "result",
                                body="RESULT: archived answer", re=PARENT))
        return path

    def rings(self):
        return self.ring_log.read_text().splitlines() if self.ring_log.exists() else []

    def test_read_archived_exact_id_and_token(self):
        for ref in (PARENT, "aaaa0001"):
            result = self.run_cli("read", ref)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("archived parent body", result.stdout)

    def test_read_token_live_archive_ambiguity_refuses(self):
        live = self.root / "beta/inbox/2026-12-01T000000-alpha-other-aaaa0001.md"
        live.write_bytes(letter("2026-12-01T000000-alpha-other-aaaa0001",
                                "alpha", "beta", "info", body="live body"))
        result = self.run_cli("read", "aaaa0001")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ambiguous", result.stderr)
        self.assertNotIn("archived parent body", result.stdout)
        self.assertNotIn("live body", result.stdout)

    def test_symlink_month_refuses_read(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "2026-12-01T000000-alpha-secret-cccc0009.md").write_bytes(
            letter("2026-12-01T000000-alpha-secret-cccc0009", "alpha", "beta",
                   "info", body="SECRET-BODY"))
        (self.root / "beta/archive/processed/2026-12").symlink_to(outside)
        result = self.run_cli("read", "2026-12-01T000000-alpha-secret-cccc0009")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("SECRET-BODY", result.stdout)

    def test_reply_archived_parent_with_live_processed_derived(self):
        derived = self.add_derived("alpha/processed")
        before = self.parent_path.read_bytes()
        result = self.run_cli("reply", PARENT, "result", "archived-answer",
                              body="RESULT: duplicate attempt\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already closed", result.stdout)
        self.assertEqual(self.parent_path.read_bytes(), before)
        self.assertEqual(derived.read_bytes(),
                         letter(DERIVED, "beta", "alpha", "result",
                                body="RESULT: archived answer", re=PARENT))
        self.assertEqual(list((self.root / "alpha/inbox").glob("*.md")), [])
        self.assertEqual(self.rings(), [])

    def test_owned_file_and_reply_use_fastpath(self):
        self.add_derived("alpha/processed")
        python_log = self.root / "python-calls.log"
        self.env["LETTERBOX_TEST_PYTHON_LOG"] = str(python_log)
        python = Path(self.env["PATH"].split(os.pathsep, 1)[0]) / "python3"
        python.unlink()
        python.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$LETTERBOX_TEST_PYTHON_LOG\"\n"
            "exec " + shlex.quote(sys.executable) + ' "$@"\n'
        )
        python.chmod(0o755)
        live = "2026-12-01T000000-alpha-info-file-eeee0010"
        (self.root / "beta/inbox" / (live + ".md")).write_bytes(
            letter(live, "alpha", "beta", "info", body="file me"))
        filed = self.run_cli("file", live)
        self.assertEqual(filed.returncode, 0, filed.stderr)
        replied = self.run_cli("reply", PARENT, "result", "archived-answer",
                               body="RESULT: duplicate attempt\n")
        self.assertEqual(replied.returncode, 0, replied.stderr)
        self.assertIn("already closed", replied.stdout)
        missing_file = self.run_cli("file", "deadbeef")
        self.assertNotEqual(missing_file.returncode, 0)
        missing_reply = self.run_cli("reply", "deadbeef", "result", "missing",
                                     body="RESULT: missing\n")
        self.assertNotEqual(missing_reply.returncode, 0)
        calls = python_log.read_text().splitlines()
        self.assertEqual(sum("/fastpath.py resolve " in call for call in calls), 4)

    def test_reply_archived_parent_with_archived_derived(self):
        self.add_derived("alpha/archive/processed/2026-12")
        result = self.run_cli("reply", PARENT, "result", "archived-answer",
                              body="RESULT: duplicate attempt\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already closed", result.stdout)
        self.assertEqual(list((self.root / "alpha/inbox").glob("*.md")), [])
        self.assertEqual(self.rings(), [])

    def test_reply_archived_without_derived_refuses_no_publication(self):
        before = self.parent_path.read_bytes()
        result = self.run_cli("reply", PARENT, "result", "archived-answer",
                              body="RESULT: late answer\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already closed without your result reply", result.stderr + result.stdout)
        self.assertEqual(self.parent_path.read_bytes(), before)
        self.assertEqual(list((self.root / "alpha/inbox").glob("*.md")), [])

    def test_query_answered_with_archived_answer(self):
        live_parent = "2026-12-01T000000-alpha-request-live-dddd0010"
        path = self.root / "beta/inbox" / (live_parent + ".md")
        path.write_bytes(letter(live_parent, "alpha", "beta", "request",
                                requires_ack="true"))
        answer = self.root / "alpha/archive/processed/2026-12" / (live_parent + "--beta--result.md")
        answer.parent.mkdir(parents=True)
        answer.write_bytes(letter(live_parent + "--beta--result", "beta", "alpha",
                                  "result", re=live_parent))
        result = self.run_cli("query", "--compat-v2", "type=request", "answered=yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(live_parent, result.stdout)



class StrictArchiveQueryTests(ArchiveReaderTests):
    def plain(self):
        return self.run_cli("query")

    def test_plain_query_tolerates_valid_archive_without_broadening(self):
        result = self.plain()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(PARENT, result.stdout)
        self.assertNotIn("unsupported_archive_layout", result.stdout + result.stderr)

    def test_plain_query_tolerates_empty_restored_archive(self):
        (self.root / "beta/archive/processed/2027-01").mkdir(parents=True)
        result = self.plain()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_plain_query_refuses_invalid_archive_layouts(self):
        import shutil
        archive = self.root / "beta/archive"
        # Plain-file month.
        (archive / "processed/2026-13").write_bytes(b"x")
        result = self.plain()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported_archive_layout", result.stdout + result.stderr)
        (archive / "processed/2026-13").unlink()
        # Non-month directory under processed.
        (archive / "processed/notes").mkdir()
        result = self.plain()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported_archive_layout", result.stdout + result.stderr)
        shutil.rmtree(archive / "processed/notes")
        # Symlinked month.
        outside = self.root / "outside-month"
        outside.mkdir()
        (archive / "processed/2026-12").symlink_to(outside)
        result = self.plain()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported_archive_layout", result.stdout + result.stderr)


class ClosedOutReadTests(unittest.TestCase):
    """letterbox read of a letter that a real closeout archived."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="closed-out-read-")
        self.root = Path(self.temp.name).resolve() / "box"
        for seat in ("alpha", "beta"):
            for folder in ("inbox", "processed"):
                (self.root / seat / folder).mkdir(parents=True)
        (self.root / "beta/processed" / (PARENT + ".md")).write_bytes(
            letter(PARENT, "alpha", "beta", "request", body="closed out body", requires_ack="true"))
        (self.root / "alpha/processed" / (DERIVED + ".md")).write_bytes(
            letter(DERIVED, "beta", "alpha", "result", body="RESULT: done", re=PARENT))
        self.live = "2026-12-01T000000-alpha-info-live-bbbb0002"
        (self.root / "beta/inbox" / (self.live + ".md")).write_bytes(
            letter(self.live, "alpha", "beta", "info", body="live body"))
        self.env = dict(os.environ, LETTERBOX_DIR=str(self.root), LETTERBOX_AGENT="beta")
        plan = Path(self.temp.name) / "plan.json"
        self.closeout("plan", "--now", "2026-12-20T00:00:00Z", "--output", str(plan))
        digest = hashlib.sha256(plan.read_bytes()).hexdigest()
        self.closeout("apply", "--plan", str(plan), "--expect-plan-sha256", digest, "--allow-live")
        self.archived = self.root / "beta/archive/processed/2026-12" / (PARENT + ".md")
        self.assertTrue(self.archived.is_file())

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args):
        return subprocess.run(["/bin/bash", str(CLI), *args], env=self.env,
                              capture_output=True, text=True, timeout=20)

    def closeout(self, *args):
        result = self.run_cli("closeout", *args)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_intact_closed_out_letter_reads_by_id_display_id_and_token(self):
        for ref in (PARENT, "2026-11-01T000000 · aaaa0001", "aaaa0001"):
            result = self.run_cli("read", ref)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("closed out body", result.stdout)

    def test_covered_read_prints_the_verified_bytes_and_never_runs_cat(self):
        tools = Path(self.temp.name) / "tools"
        tools.mkdir()
        marker = Path(self.temp.name) / "cat-ran"
        (tools / "cat").write_text('#!/bin/sh\necho ran >> "%s"\nexec /bin/cat "$@"\n' % marker)
        (tools / "cat").chmod(0o755)
        self.env["PATH"] = str(tools) + os.pathsep + self.env["PATH"]
        result = subprocess.run(["/bin/bash", str(CLI), "read", PARENT], env=self.env, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.archived.read_bytes())
        self.assertFalse(marker.exists())
        live = self.run_cli("read", self.live)
        self.assertIn("live body", live.stdout)
        self.assertTrue(marker.exists())

    def test_changed_closed_out_letter_refuses_every_reference(self):
        self.archived.write_bytes(self.archived.read_bytes().replace(b"closed out body", b"edited body"))
        for ref in (PARENT, "2026-11-01T000000 · aaaa0001", "aaaa0001"):
            result = self.run_cli("read", ref)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("closeout_letter_changed", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_changed_header_id_cannot_dodge_the_check(self):
        self.archived.write_bytes(self.archived.read_bytes().replace(
            ("id: " + PARENT).encode(), b"id: 2026-11-01T000000-alpha-request-arch-aaaa0009"))
        result = self.run_cli("read", "2026-11-01T000000-alpha-request-arch-aaaa0009")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_live_read_is_unaffected_by_a_changed_archive(self):
        self.archived.write_bytes(b"gone")
        result = self.run_cli("read", self.live)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("live body", result.stdout)

    def test_archived_letter_no_closeout_covers_still_reads(self):
        other = "2026-10-01T000000-alpha-info-older-cccc0003"
        (self.root / "beta/archive/processed/2026-12" / (other + ".md")).write_bytes(
            letter(other, "alpha", "beta", "info", body="uncovered body"))
        result = self.run_cli("read", other)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("uncovered body", result.stdout)

    def test_damaged_index_refuses_the_read_by_name(self):
        index = next((self.root / ".closeout").glob("*/index.sqlite"))
        index.write_bytes(index.read_bytes() + b"x")
        result = self.run_cli("read", PARENT)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("closeout_index_changed", result.stderr)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
