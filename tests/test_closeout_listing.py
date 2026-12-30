import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_query
import closeout_cli
import closeout_index
import closeout_owed
import closeout_listing
import mover


class CloseoutListingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "box"
        self.now = "2026-12-20T00:00:00Z"

    def letter(self, seat, tier, ident, *, sender="beta", recipient=None,
               kind="info", requires_ack="false", sent="2026-11-01T00:00:00Z",
               relation=None, thread=None, filename=None):
        for folder in ("inbox", "processed"):
            (self.root / seat / folder).mkdir(parents=True, exist_ok=True)
        directory = self.root / seat / tier
        directory.mkdir(parents=True, exist_ok=True)
        recipient = recipient or seat
        thread = ident if thread is None else thread
        relation = relation or ""
        path = directory / (filename or (ident + ".md"))
        sent_header = f"sent: {sent}\n" if sent is not None else ""
        thread_header = f"thread: {thread}\n" if thread else ""
        path.write_text(
            "---\n"
            f"id: {ident}\nfrom: {sender}\nto: {recipient}\ntype: {kind}\n"
            f"{sent_header}re: {relation}\n{thread_header}"
            f"requires_ack: {requires_ack}\n---\nbody\n",
            encoding="utf-8",
        )
        return path

    def closed_thread(self, ident="2026-11-01T000000-beta-request-done-0123abcd", sent="2026-11-01T00:00:00Z", thread=None):
        self.letter("alpha", "processed", ident, kind="request", requires_ack="true", sent=sent, thread=thread)
        self.letter("beta", "processed", ident + "--alpha--result", kind="result",
                    sender="alpha", recipient="beta", relation=ident, thread=thread or ident, sent=sent)
        return ident

    def archived_open(self):
        ident = "2026-10-01T000000-beta-request-open-0123abd0"
        archive = self.root / "alpha/archive/processed/2026-11"
        archive.mkdir(parents=True, exist_ok=True)
        path = self.letter("alpha", "archive/processed/2026-11", ident, kind="request", requires_ack="true",
                           sent="2026-10-01T00:00:00Z")
        ledger = {
            "version": 1, "seat": "alpha", "month": "2026-11",
            "entries": [{
                "id": ident, "name": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "bytes": path.stat().st_size, "source": "processed/" + path.name,
            }],
        }
        (archive / "ledger.json").write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n")
        return path

    def snapshot(self):
        return {str(path.relative_to(self.root)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in self.root.rglob("*") if path.is_file()}

    def test_whole_finished_thread_is_sealable(self):
        ident = self.closed_thread()
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual([item["thread"] for item in report["sealable"]], [ident])
        self.assertEqual(report["counts"]["sealable_letters"], 2)

    def test_unfiled_occurrence_is_carried_forward(self):
        ident = self.closed_thread()
        self.letter("beta", "inbox", "2026-11-01T000001-alpha-info-open-0123abce", thread=ident, sent="2026-11-01T00:00:01Z")
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["sealable"], [])
        self.assertIn("unfiled_occurrence", report["carried_forward"][0]["reasons"])

    def test_recent_thread_is_carried_forward(self):
        self.closed_thread(ident="2026-12-19T000000-beta-request-done-0123abcd", sent="2026-12-19T00:00:00Z")
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["sealable"], [])
        self.assertIn("recent", report["carried_forward"][0]["reasons"])

    def test_re_only_followup_joins_parent_thread_and_prevents_sealing(self):
        ident = self.closed_thread()
        self.letter("beta", "processed", "2026-12-18T000000-alpha-info-followup-0123abce",
                    sender="alpha", relation=ident, thread="", sent="2026-12-18T00:00:00Z")
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["sealable"], [])
        self.assertEqual(report["left_out"], [])
        carried = next(item for item in report["carried_forward"] if item["thread"] == ident)
        self.assertEqual(carried["letters"], 3)
        self.assertIn("recent", carried["reasons"])

    def test_re_only_followup_uses_parents_explicit_thread(self):
        thread = "2026-10-31T000000-beta-request-root-0123abcd"
        self.closed_thread(thread=thread)
        self.letter("beta", "processed", "2026-12-18T000000-alpha-info-followup-0123abce",
                    sender="alpha", relation="2026-11-01T000000-beta-request-done-0123abcd",
                    thread="", sent="2026-12-18T00:00:00Z")
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["left_out"], [])
        self.assertEqual(report["counts"]["threads"], 1)
        self.assertEqual(report["carried_forward"][0]["thread"], thread)
        self.assertEqual(report["carried_forward"][0]["letters"], 3)

    def test_re_only_followup_with_explicit_parent_thread_applies_whole(self):
        thread = "2026-10-31T000000-beta-request-root-0123abcd"
        ident = self.closed_thread(thread=thread)
        self.letter("beta", "processed", "2026-11-02T000000-alpha-info-followup-0123abce",
                    sender="alpha", relation=ident, thread="", sent="2026-11-02T00:00:00Z")
        plan = closeout_cli.build_plan(self.root, self.now)
        self.assertEqual(len(plan["mover_plan"]["items"]), 3)
        closeout_cli.apply(plan, allow_live=True)
        rows = plan["manifest_lines"][1:]
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["thread"] for row in rows}, {thread})

    def test_re_only_chain_never_overwrites_midchain_explicit_thread(self):
        parent = "2026-11-01T000000-beta-request-done-0123abcd"
        thread = "2026-10-31T000000-beta-request-root-0123abcd"
        result = parent + "--alpha--result"
        followup = "2026-11-03T000000-alpha-info-followup-0123abce"
        self.letter("alpha", "processed", parent, kind="request", requires_ack="true", thread="")
        self.letter("beta", "processed", result, kind="result", sender="alpha",
                    relation=parent, thread=thread)
        self.letter("beta", "processed", followup, sender="alpha", relation=result, thread="",
                    sent="2026-11-03T00:00:00Z")
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["sealable"], [])
        left_out = next(item for item in report["left_out"] if item["thread"] == thread)
        self.assertEqual(left_out["reasons"], ["unresolved-relation"])
        self.assertEqual(set(left_out["paths"]), {
            "beta/processed/" + result + ".md",
            "beta/processed/" + followup + ".md",
        })
        carried = next(item for item in report["carried_forward"] if item["thread"] == parent)
        self.assertEqual(carried["letters"], 1)

    def test_alias_suffix_is_not_an_odd_letter(self):
        ident = "2026-11-01T000000-beta-info-alias-0123abcd"
        self.letter("alpha", "processed", ident, filename=ident + "-deadbeef.md")
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual([item["thread"] for item in report["sealable"]], [ident])
        self.assertEqual(report["left_out"], [])

    def test_duplicate_identity_is_left_out(self):
        ident = "2026-11-01T000000-beta-info-duplicate-0123abcd"
        self.letter("alpha", "processed", ident)
        self.letter("beta", "processed", ident)
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["sealable"], [])
        self.assertEqual(next(item for item in report["left_out"] if item["thread"] == ident)["reasons"], ["duplicate_identity"])

    def test_missing_sent_uses_id_time_for_closeout_age_only(self):
        ident = self.closed_thread(sent=None)
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual([item["thread"] for item in report["sealable"]], [ident])
        self.assertEqual(report["left_out"], [])

    def test_non_ack_request_closure_and_manifest_write_once(self):
        ident = "2026-11-01T000000-beta-request-open-0123abcd"
        self.letter("alpha", "processed", ident, kind="request", requires_ack="false")
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        manifest = closeout_cli.manifest_path(plan, self.root)
        original = manifest.read_bytes()
        row = json.loads(original.decode().splitlines()[1])
        self.assertEqual(row["closure_state"], "closed")
        self.assertEqual(row["closing_letter"], "info only, filed")
        self.assertTrue((manifest.parent / "index.sqlite").is_file())
        self.assertTrue((self.root / ".closeout/routing.sqlite").is_file())
        with self.assertRaises(ValueError):
            closeout_cli.apply(plan, allow_live=True)
        self.assertEqual(manifest.read_bytes(), original)

    def test_closure_is_tracked_per_ack_requiring_letter(self):
        ident = self.closed_thread()
        delegate = "2026-11-01T000002-beta-delegate-open-0123abce"
        blocker = "2026-11-01T000003-beta-blocker-open-0123abcf"
        self.letter("alpha", "processed", delegate, kind="delegate", requires_ack="true", thread=ident,
                    sent="2026-11-01T00:00:02Z")
        self.letter("alpha", "processed", blocker, kind="blocker", requires_ack="true", thread=ident,
                    sent="2026-11-01T00:00:03Z")
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        lines = closeout_cli.manifest_path(plan, self.root).read_text().splitlines()[1:]
        rows = {json.loads(line)["id"]: json.loads(line) for line in lines}
        self.assertEqual(rows[ident]["closure_state"], "closed")
        self.assertEqual(rows[ident]["closing_letter"], ident + "--alpha--result")
        self.assertEqual(rows[delegate]["closure_state"], "filed_no_result_on_record")
        self.assertEqual(rows[blocker]["closure_state"], "filed_no_result_on_record")

    def test_product_apply_and_rollback_restore_the_original_tree(self):
        self.closed_thread()
        archived = self.archived_open()
        before = self.snapshot()
        plan = closeout_cli.build_plan(self.root, self.now)
        result = closeout_cli.apply(plan, allow_live=True)
        self.assertEqual(result["moved"], 2)
        self.assertEqual(result["coverage_paths"], 2)
        self.assertTrue((self.root / "alpha/processed" / archived.name).is_file())
        closeout_cli.rollback(plan, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def test_partial_move_failure_rolls_back(self):
        self.closed_thread()
        self.archived_open()
        before = self.snapshot()
        plan = closeout_cli.build_plan(self.root, self.now)
        original = mover.apply_plan

        def fail(plan_arg, allow_live=True, require_opt_in=False):
            root, items = mover._parse_items(plan_arg, allow_live=allow_live, require_opt_in=require_opt_in)
            mover._commit(root, items[0], None)
            raise RuntimeError("injected move failure")

        with mock.patch.object(mover, "apply_plan", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "injected move failure"):
                closeout_cli.apply(plan, allow_live=True)
        self.assertEqual(mover.apply_plan, original)
        self.assertEqual(self.snapshot(), before)

    def test_plan_hash_is_required(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        path = self.root / "plan.json"
        payload = (json.dumps(plan, indent=2, sort_keys=True) + "\n").encode()
        path.write_bytes(payload)
        expected = hashlib.sha256(payload).hexdigest()
        with self.assertRaisesRegex(ValueError, "approved_plan_hash_mismatch"):
            closeout_cli.load_plan(path, "0" * 64)
        loaded, digest = closeout_cli.load_plan(path, expected)
        self.assertEqual(digest, expected)
        self.assertEqual(loaded["schema"], "letterbox.closeout-deployment.v1")

    def test_builder_refreshes_stale_index_with_identical_manifest_bytes(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        manifest = closeout_cli.manifest_path(plan, self.root)
        info = manifest.stat()
        os.utime(manifest, ns=(info.st_atime_ns, info.st_mtime_ns + 1000000))
        closeout_index.build_routing(self.root)
        scan, evidence = closeout_owed.live_scan(self.root, "alpha")
        self.assertTrue(evidence["closeout_used"])
        self.assertEqual(len(scan.entries), 0)

    def test_rebuild_index_repairs_deleted_routing(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        (self.root / ".closeout/routing.sqlite").unlink()
        result = closeout_cli.rebuild_index(self.root, allow_live=True)
        self.assertEqual(result["closeout_boxes"], 1)
        scan, evidence = closeout_owed.live_scan(self.root, "alpha")
        self.assertTrue(evidence["closeout_used"])

    def test_rebuild_index_without_closeout_refuses_cleanly(self):
        self.root.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "closeout_missing"):
            closeout_cli.rebuild_index(self.root, allow_live=True)

    def test_preflight_rejects_new_thread_membership(self):
        ident = self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        before = self.snapshot()
        late = self.letter("beta", "inbox", "2026-11-02T000000-beta-request-late-0123abce",
                           kind="request", requires_ack="true", thread=ident, sent="2026-11-02T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "stale-plan"):
            closeout_cli.apply(plan, allow_live=True)
        late.unlink()
        self.assertEqual(self.snapshot(), before)

    def test_preflight_rejects_re_only_late_followup(self):
        ident = self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        before = self.snapshot()
        late = self.letter("beta", "processed", "2026-12-18T000000-alpha-info-followup-0123abce",
                           sender="alpha", relation=ident, thread="", sent="2026-12-18T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "stale-plan"):
            closeout_cli.apply(plan, allow_live=True)
        late.unlink()
        self.assertEqual(self.snapshot(), before)

    def test_root_replacement_before_effect_is_refused(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        before = self.snapshot()
        moved = self.root.parent / "moved"

        def replace_root(*args):
            self.root.rename(moved)
            self.root.symlink_to(moved, target_is_directory=True)

        with mock.patch.object(closeout_cli, "baseline", side_effect=replace_root):
            with self.assertRaisesRegex(closeout_cli.mover.Refusal, "^allow-symlink$"):
                closeout_cli.apply(plan, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def test_manifest_tamper_is_refused_before_moves(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        plan["manifest_lines"][1]["re"] = "changed"
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "manifest_hash_mismatch"):
            closeout_cli.apply(plan, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def test_rollback_preflight_prevents_partial_mutation(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        item = plan["mover_plan"]["items"][0]
        archived = self.root / item["seat"] / "archive/processed" / item["month"] / item["name"]
        archived.write_text("different contents")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "rollback_hash_mismatch"):
            closeout_cli.rollback(plan, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def change_first_header(self, plan):
        path = closeout_cli.manifest_path(plan, self.root)
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        lines[0]["operator"] = "changed"
        path.write_text("\n".join(json.dumps(line, sort_keys=True) for line in lines) + "\n")
        (path.parent / "manifest.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n")
        closeout_index.build_index(self.root, plan["closeout_id"])
        closeout_index.build_routing(self.root)

    def test_stale_predecessor_is_refused_before_moves(self):
        self.closed_thread()
        first = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(first, allow_live=True)
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:01Z")
        self.change_first_header(first)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "stale-predecessor"):
            closeout_cli.apply(second, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def test_post_move_chain_break_rolls_back_completely(self):
        self.closed_thread()
        first = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(first, allow_live=True)
        after_first = {key: value for key, value in self.snapshot().items()
                       if not key.endswith("routing.sqlite") and not key.endswith("index.sqlite")
                       and not key.endswith("index.sha256") and not key.endswith("routing.sha256")
                       and not key.endswith("manifest.sha256") and not key.endswith("left-out.json")
                       and not key.endswith("carried-forward.json") and not key.endswith("apply-result.json")
                       and key != str(closeout_cli.manifest_path(first, self.root).relative_to(self.root))}
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:01Z")
        closeout_cli.apply(second, allow_live=True)
        self.change_first_header(first)
        closeout_cli.rollback(second, allow_live=True)
        second_names = {item["name"] for item in second["mover_plan"]["items"]}
        first_manifest = closeout_cli.manifest_path(first, self.root)
        after_rollback = {key: value for key, value in self.snapshot().items()
                          if not key.endswith("routing.sqlite") and not key.endswith("index.sqlite")
                          and not key.endswith("index.sha256") and not key.endswith("routing.sha256")
                          and not key.endswith("manifest.sha256") and not key.endswith("left-out.json")
                          and not key.endswith("carried-forward.json")
                          and not key.endswith("apply-result.json") and key != str(first_manifest.relative_to(self.root))
                          and not any(key.endswith("/" + name) for name in second_names)}
        self.assertEqual(after_rollback, after_first)
        self.assertEqual(hashlib.sha256(first_manifest.read_bytes()).hexdigest(),
                         (first_manifest.parent / "manifest.sha256").read_text().strip())
        for item in second["mover_plan"]["items"]:
            self.assertTrue((self.root / item["source"]).is_file())

    def test_whole_second_then_fractional_chain_is_ordered_by_time(self):
        self.closed_thread()
        first = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(first, allow_live=True)
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:00.500000Z")
        closeout_cli.apply(second, allow_live=True)
        _, previous_hash = closeout_cli.previous_closeouts(self.root)
        self.assertEqual(previous_hash, hashlib.sha256(closeout_cli.manifest_path(second, self.root).read_bytes()).hexdigest())

    def test_header_closeout_date_before_tip_is_refused(self):
        self.closed_thread()
        first = closeout_cli.build_plan(self.root, "2026-12-20T00:00:00.500000Z")
        closeout_cli.apply(first, allow_live=True)
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:01Z")
        second["generated_at"] = "2026-12-20T00:00:02Z"
        second["manifest_lines"][0]["closeout_date"] = "2026-12-20T00:00:00Z"
        manifest_bytes = ("\n".join(json.dumps(line, sort_keys=True) for line in second["manifest_lines"]) + "\n").encode()
        second["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "closeout_not_latest"):
            closeout_cli.apply(second, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def test_fractional_closeout_chain_uses_actual_predecessor(self):
        self.closed_thread()
        first = closeout_cli.build_plan(self.root, "2026-12-20T00:00:00.500000Z")
        closeout_cli.apply(first, allow_live=True)
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:00.600000Z")
        closeout_cli.apply(second, allow_live=True)
        self.closed_thread(ident="2026-11-03T000000-beta-request-last-0123abd2", sent="2026-11-03T00:00:00Z")
        third = closeout_cli.build_plan(self.root, "2026-12-20T00:00:00.700000Z")
        second_manifest = closeout_cli.manifest_path(second, self.root)
        self.assertEqual(third["manifest_lines"][0]["previous_manifest_sha256"],
                         hashlib.sha256(second_manifest.read_bytes()).hexdigest())

    def test_broken_predecessor_chain_is_refused(self):
        self.closed_thread()
        first = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(first, allow_live=True)
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:01Z")
        closeout_cli.apply(second, allow_live=True)
        closeout_cli.manifest_path(first, self.root).unlink()
        with self.assertRaisesRegex(closeout_index.Incomplete, "closeout_chain_changed"):
            closeout_cli.previous_closeouts(self.root)

    def test_second_closeout_chains_and_rolls_back_independently(self):
        self.closed_thread()
        self.archived_open()
        first = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(first, allow_live=True)
        after_first = {key: value for key, value in self.snapshot().items()
                       if not key.endswith("routing.sqlite") and not key.endswith("routing.sha256")}
        first_manifest = closeout_cli.manifest_path(first, self.root)
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:01Z")
        self.assertEqual(len(second["mover_plan"]["items"]), 2)
        self.assertEqual(second["manifest_lines"][0]["previous_manifest_sha256"],
                         hashlib.sha256(first_manifest.read_bytes()).hexdigest())
        result = closeout_cli.apply(second, allow_live=True)
        self.assertEqual(result["coverage_paths"], 4)
        self.assertNotEqual(closeout_cli.manifest_path(first, self.root),
                            closeout_cli.manifest_path(second, self.root))
        with self.assertRaisesRegex(ValueError, "closeout_not_latest"):
            closeout_cli.rollback(first, allow_live=True)
        closeout_cli.rollback(second, allow_live=True)
        after_rollback = {key: value for key, value in self.snapshot().items()
                          if not key.endswith("routing.sqlite") and not key.endswith("routing.sha256")}
        second_names = {item["name"] for item in second["mover_plan"]["items"]}
        self.assertEqual({key: value for key, value in after_rollback.items()
                          if not any(key.endswith("/" + name) for name in second_names)}, after_first)
        self.assertTrue(first_manifest.is_file())

    def interrupt_after_manifest(self, plan):
        """Leave the tree as a kill between manifest.jsonl and manifest.sha256 would."""
        closeout_cli.apply(plan, allow_live=True)
        directory = closeout_cli.manifest_path(plan, self.root).parent
        for name in ("manifest.sha256", "index.sqlite", "index.sha256",
                     "carried-forward.json", "left-out.json", "apply-result.json"):
            (directory / name).unlink()
        return directory

    def test_rollback_recovers_manifest_written_without_sidecar(self):
        self.closed_thread()
        self.archived_open()
        before = self.snapshot()
        plan = closeout_cli.build_plan(self.root, self.now)
        directory = self.interrupt_after_manifest(plan)
        for name in ("routing.sqlite", "routing.sha256"):
            (directory.parent / name).unlink()
        closeout_cli.rollback(plan, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def test_rollback_refuses_changed_manifest_without_sidecar(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        directory = self.interrupt_after_manifest(plan)
        with (directory / "manifest.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
        interrupted = self.snapshot()
        with self.assertRaisesRegex(closeout_index.Incomplete, "closeout_manifest_hash_missing"):
            closeout_cli.rollback(plan, allow_live=True)
        self.assertEqual(self.snapshot(), interrupted)

    def test_rollback_refuses_mismatched_manifest_sidecar(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        (closeout_cli.manifest_path(plan, self.root).parent / "manifest.sha256").write_text("0" * 64 + "\n")
        applied = self.snapshot()
        with self.assertRaisesRegex(closeout_index.Incomplete, "closeout_manifest_changed"):
            closeout_cli.rollback(plan, allow_live=True)
        self.assertEqual(self.snapshot(), applied)

    def test_rollback_recovers_only_its_own_latest_interrupted_closeout(self):
        self.closed_thread()
        first = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(first, allow_live=True)
        self.closed_thread(ident="2026-11-02T000000-beta-request-more-0123abd1", sent="2026-11-02T00:00:00Z")
        second = closeout_cli.build_plan(self.root, "2026-12-20T00:00:01Z")
        closeout_cli.apply(second, allow_live=True)
        first_sidecar = closeout_cli.manifest_path(first, self.root).parent / "manifest.sha256"
        saved = first_sidecar.read_text()
        first_sidecar.unlink()
        applied = self.snapshot()
        with self.assertRaisesRegex(ValueError, "closeout_not_latest"):
            closeout_cli.rollback(first, allow_live=True)
        with self.assertRaisesRegex(closeout_index.Incomplete, "closeout_manifest_hash_missing"):
            closeout_cli.rollback(second, allow_live=True)
        self.assertEqual(self.snapshot(), applied)
        first_sidecar.write_text(saved)
        closeout_cli.rollback(second, allow_live=True)
        self.assertTrue(closeout_cli.manifest_path(first, self.root).is_file())
        self.assertFalse(closeout_cli.manifest_path(second, self.root).exists())

    def test_apply_failure_and_rollback_failure_are_both_reported(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        with mock.patch.object(closeout_cli, "write_closeout", side_effect=ValueError("injected write failure")), \
                mock.patch.object(closeout_cli, "rollback_preflight", side_effect=ValueError("rollback_hash_mismatch: x")):
            with self.assertRaisesRegex(
                    ValueError, "^closeout_failed: injected write failure; rollback_failed: rollback_hash_mismatch: x$"):
                closeout_cli.apply(plan, allow_live=True)

    def test_same_words_from_a_different_error_type_are_both_reported(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        with mock.patch.object(closeout_cli, "write_closeout", side_effect=RuntimeError("same words")), \
                mock.patch.object(closeout_cli, "rollback_preflight", side_effect=ValueError("same words")):
            with self.assertRaisesRegex(ValueError, "^closeout_failed: same words; rollback_failed: same words$"):
                closeout_cli.apply(plan, allow_live=True)

    def test_malformed_manifest_is_refused_by_name(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        directory = closeout_cli.manifest_path(plan, self.root).parent
        for content in ("", "nonsense\n", "[]\n", '"text"\n', "{}\n", '{"closeout_date": "yesterday"}\n',
                        '{"closeout_date": "2026-12-20T00:00:00Z"}\n[]\n'):
            (directory / "manifest.jsonl").write_text(content)
            (directory / "manifest.sha256").write_text(hashlib.sha256(content.encode()).hexdigest() + "\n")
            with self.subTest(content=content, reader="manifest_chain"):
                with self.assertRaisesRegex(closeout_index.Incomplete, "^closeout_manifest_invalid$"):
                    closeout_index.manifest_chain(self.root)
            with self.subTest(content=content, reader="rebuild_index"):
                with self.assertRaisesRegex(closeout_index.Incomplete, "^closeout_manifest_invalid$"):
                    closeout_cli.rebuild_index(self.root, allow_live=True)

    def test_occurrence_reads_each_letter_once(self):
        self.closed_thread()
        reads = []
        original = Path.read_bytes

        def counting(path):
            reads.append(path.name)
            return original(path)

        with mock.patch.object(Path, "read_bytes", counting):
            report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["counts"]["sealable_letters"], 2)
        letters = sorted(name for name in reads if name.endswith(".md"))
        self.assertEqual(letters, sorted(set(letters)))
        self.assertEqual(len(letters), 2)

    def test_verify_archived_returns_the_bytes_it_hashed(self):
        ident = self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        closeout_cli.apply(plan, allow_live=True)
        relative = "alpha/archive/processed/2026-12/" + ident + ".md"
        stored = (self.root / relative).read_bytes()
        opens = []
        original = Path.open

        def counting(path, *args, **kwargs):
            if path.name == ident + ".md":
                opens.append(path.name)
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "open", counting):
            self.assertEqual(closeout_index.verify_archived(self.root, relative), stored)
        self.assertEqual(len(opens), 1)
        self.assertIsNone(closeout_index.verify_archived(self.root, "alpha/archive/processed/2026-12/absent.md"))
        (self.root / relative).write_bytes(stored + b"edited\n")
        with self.assertRaisesRegex(closeout_index.Incomplete, "^closeout_letter_changed$"):
            closeout_index.verify_archived(self.root, relative)

    def test_new_plan_records_neutral_closure_metadata(self):
        self.closed_thread()
        plan = closeout_cli.build_plan(self.root, self.now)
        self.assertEqual(plan["mover_plan"]["closure"],
                         {"decision": "closed", "decided_by": "operator", "evidence_id": "closeout-rule-v1"})

    def test_plan_with_earlier_closure_metadata_still_applies_and_rolls_back(self):
        self.closed_thread()
        before = self.snapshot()
        earlier = {"decision": "closed", "decided_by": "legacy-operator", "evidence_id": "legacy-closeout-evidence"}
        with mock.patch.object(closeout_listing, "RULING_CLOSURE", earlier):
            plan = closeout_cli.build_plan(self.root, self.now)
        self.assertEqual(plan["mover_plan"]["closure"], earlier)
        self.assertEqual(len(plan["mover_plan"]["items"]), 2)
        self.assertEqual(closeout_cli.apply(plan, allow_live=True)["moved"], 2)
        closeout_cli.rollback(plan, allow_live=True)
        self.assertEqual(self.snapshot(), before)

    def test_any_named_decider_is_accepted_and_a_missing_one_is_refused(self):
        self.closed_thread()
        base = {"decision": "closed", "decided_by": "operator", "evidence_id": "closeout-rule-v1"}
        for decider in ("operator", "legacy-operator", "someone-else"):
            with self.subTest(decider=decider), mock.patch.object(closeout_listing, "RULING_CLOSURE", {**base, "decided_by": decider}):
                report = closeout_listing.closeout_listing(self.root, self.now)
                self.assertEqual(report["counts"]["sealable_letters"], 2)
        for decider in ("", None, 7, ["operator"]):
            with self.subTest(decider=decider), mock.patch.object(closeout_listing, "RULING_CLOSURE", {**base, "decided_by": decider}):
                report = closeout_listing.closeout_listing(self.root, self.now)
                self.assertEqual(report["counts"]["sealable_letters"], 0)
                self.assertEqual([item["reasons"] for item in report["left_out"]], [["invalid-input"]])

    def test_invalid_relation_is_left_out(self):
        ident = self.closed_thread()
        self.letter("beta", "processed", "2026-11-01T000002-alpha-result-bad-0123abce",
                    kind="result", sender="alpha", recipient="beta",
                    relation="not a letter id", thread=ident)
        report = closeout_listing.closeout_listing(self.root, self.now)
        self.assertEqual(report["sealable"], [])
        self.assertIn("invalid_relation", next(item for item in report["left_out"] if item["thread"] == ident)["reasons"])


if __name__ == "__main__":
    unittest.main()
