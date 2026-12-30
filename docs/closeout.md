# Whole-thread closeout

`letterbox closeout` moves finished, filed threads out of the live folders and into monthly archives. It keeps open and recent work active. Age alone never declares work finished.

## Plan, approve, apply

```bash
letterbox closeout plan --now 2026-12-22T12:00:00Z --output closeout-plan.json
letterbox closeout preflight --plan closeout-plan.json --expect-plan-sha256 <hash> --allow-live
letterbox closeout apply --plan closeout-plan.json --expect-plan-sha256 <hash> --allow-live
```

`plan` is read-only. `--now` defaults to the current UTC time. It records the exact root identity, mover items, restored open archived letters, manifest rows, hashes, closure labels and original ledger state. Preflight, apply and rollback require the plan's exact SHA-256 and the separate live-root opt-in for a live box. Any source, destination, ledger, root-identity or hash mismatch stops before moves. A later failure invokes rollback using the same plan. Preflight also reruns eligibility: a planned thread that gained mail or is no longer closed stops as stale.

```bash
letterbox closeout rollback --plan closeout-plan.json --expect-plan-sha256 <hash> --allow-live
```

Rollback reverses only planned moves and restores. Letters arriving after apply are left alone. Restore the old state before deleting a plan or its evidence. Run apply and rollback at a quiet time with team notice: the scan and move sequence is not an atomic snapshot.

## What gets sealed

A thread is eligible only when its whole thread is filed and structurally closed in every seat and its latest activity is older than 30 days. A reply with `re` but no `thread` joins the referenced parent's thread, stopping at the nearest ancestor with an explicit thread label without rewriting that ancestor. Open and recent threads are carried forward. A new letterbox therefore normally has nothing to seal for its first 30 days. To rehearse closeout on one, on a copy or a test letterbox, pass a later time to `plan`, for example `--now 2027-02-01T12:00:00Z`; the plan then treats that as the current time. Odd, duplicated, unsupported or unresolved threads are left out with reasons rather than being silently sealed.

Each ack-requiring request, delegate or blocker is labelled separately. Without a result or nack naming its id in `re`, its state is `filed_no_result_on_record`, not `closed`. The manifest stores the original `sent` value separately as `manifest_sent`; an ID timestamp is used only for closeout age, never to infer graph publication time.

Carried-forward archived letters are restored to `processed` before the closeout so every remaining archive file has an exact manifest row. An uncovered archive outside this rule stops planning.

Each closeout has a compact unique ID and links `previous_manifest_sha256`. Later closeouts do not re-seal earlier threads. Rolling back a later closeout leaves earlier manifests in place and rebuilds routing from those remaining boxes. Only the newest closeout can be rolled back; repeated rollback of that same closeout is allowed.

## Rebuilding derived indexes

```bash
letterbox closeout rebuild-index --allow-live
```

This verifies every manifest against its sidecar, rebuilds each per-closeout index and rebuilds global routing from the remaining ledgers. Use it after an index or routing file is deleted or damaged. It never changes letters or manifests and is the supported recovery path when owed reports `closeout_index_missing` or `closeout_routing_missing`.

## Reader behavior

Each per-closeout index and the global routing database are hashed as raw SQLite bytes into `index.sha256` and `routing.sha256` at build time and checked on every load. A deleted row or wrong relationship refuses with `closeout_index_changed` or `closeout_routing_changed` without serializing every row on each query; an older valid index copy selects the original full scan and reports that fallback. Rebuild derived files with `letterbox closeout rebuild-index` after proving the manifest is intact.

The reader compares exact archived path sets. An uncovered, missing, added or malformed archive path, or an incomplete closeout directory, selects the original full archive scan. That fallback is correct but slower. Owed scope output states either `closeout_used: true` with box/letter counts and `related_only: true`, or `closeout_used: false` with `fallback: archive_coverage`.

Other query commands retain their existing full-scan behavior. Exact archived reads use the monthly archive paths directly and verify full bytes only for letters listed in a closeout. If the covering index is damaged or cannot be loaded, the read refuses with the named integrity error. An archived letter not listed in any closeout reads without verification; archived files are not continuously monitored for in-place edits.

## Limits

- If a crash leaves `manifest.jsonl` present without `manifest.sha256`, rollback with the exact approved plan can recover when the manifest still matches the plan. `rebuild-index` reports `closeout_manifest_changed` in that state and does not recover the incomplete write; use rollback first.
- Index and routing sidecars detect accidental damage; they are unkeyed checksums, not protection against deliberate tampering by a writer who can change both the database and its sidecar.
- Closeout and rollback are not atomic and require a quiet window. A crash after moves but before manifest publication makes the old plan ineligible for re-apply; use that plan's rollback to restore its tree.
- An empty plan is valid and writes a header-only closeout with zero letters. It can be rolled back like any other tip closeout.
- Sealed malformed history is outside current-answer graph evaluation; it does not make current answers unknown merely because it exists in a closeout.
- `complete` is scoped enumeration/header and graph safety, not delivery, absence or a defect-free corpus.
- Platform timing depends on directory-entry file types and the filesystem. The optimized `os.scandir` path was measured on macOS; other filesystems may do more per-file stats with the same correctness rules.
- Desk, Bridge and notes-map consumers need separate compatibility checks before a product release.
