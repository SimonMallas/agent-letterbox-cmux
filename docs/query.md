# Queryable envelope memory

`letterbox query` reads envelope headers, not message bodies. It does not send,
ring, acknowledge, file, archive, update an index, or change letters. It uses the
same `LETTERBOX_DIR` / configured default directory as other commands. No agent
identity is required. The command resolves the box to its physical path once, so
a box reached through a symlink (macOS `/tmp`, a linked shared folder) is read as
its real directory. The scanner then pins every path component: a symlink that
appears in the root during the scan is refused as `root_component_symlink`, as is
a symlinked `--root` given to `lib/query/query.py` directly. A regular file in
that position reports `root_component_not_directory` instead.
Format gate G reads `format.mark` once before any listing; a mark replaced after that read is still served, which is barrier-class non-atomicity and is not closed by G.

Query requires **Python 3.9 or newer**, using only the standard library. Other
commands have no new Python requirement. Missing or older `python3` exits 1 with
exactly this stderr line and no stdout:

```text
letterbox: query requires Python 3.9 or newer (python3)
```

## Strict-v1 (default)

```bash
letterbox query
letterbox query from=planner to=reviewer type=request state=open
letterbox query thread=thread-id answered=no 'slug~=design'
letterbox query superseded=head since=2026-01-01T00:00:00Z
```

Filters are `from`, `to`, `type`, `thread`, `state=any|open|closed`,
`answered=yes|no|unknown`, `superseded=yes|no|head`, `since`, `until`, and
`slug~`. Repeat or empty filters are errors. Time bounds require a timezone and
are inclusive. Slug substring matching is case-insensitive. Default state is
`any`.

Output starts with `query-scope v=1` and names the participants, folders,
completeness, and non-atomic consistency. Envelope cards follow the counts.
Strict mode requires unique canonical filenames (`<id>.md`) and flat,
two-delimiter headers with unambiguous fields and valid relation identifiers.
An unsafe/unreadable leaf, malformed envelope, repeated identity, missing folder,
or supersession cycle makes the query fail closed (exit 2). No partial cards are
presented as complete results.

Strict ordering is newest envelope time first, then ID. When `sent` is absent,
strict mode uses the UTC compact-ID fallback only for letters whose endpoints
are known participants. Potentially external letters have unknown time; a time
filter does not select them. The query does not consult mtime.

## Explicit compatibility-v2

```bash
letterbox query --compat-v2
letterbox query --compat-v2 type=request answered=unknown
letterbox query --compat-v2 --participant planner --participant reviewer legacy=yes
```

This produces JSON with schema `letterbox.query.compat.v2`, not strict-v1 cards.
It accounts for aliases, repeated IDs, unresolved identity, degraded relations,
and unknown timestamps instead of silently treating them as canonical letters.
Filters also include `head=yes|no|unknown`, `legacy=yes|no|any`, and explicit
`unknown` selectors for `state` and `superseded`. `head` and `superseded` cannot
be combined. `--max-names N` bounds each directory enumeration (1..100000);
exceeding it denies completeness, rather than claiming no matches.

Compatibility output uses source-reference order, not chronological order.
Only an explicit valid `sent` supplies publication time. An ID or filesystem
timestamp is not a substitute. New v0.5.0 sends and replies provide `sent`;
letters produced by an older writer without it therefore have unknown time,
and their time-filter matches may be indeterminate. A reply's `sent` is its own
publication time even though its stable id embeds the parent's timestamp.
Cards distinguish selected from indeterminate rows, and diagnostics remain
visible even when a display predicate excludes other cards.

`complete` describes enumeration/header syntax and graph safety in the declared
scope, **not a defect-free corpus**. A complete result may still contain aliases,
repeated IDs, diagnostics, or unknown facts. `complete_counts` is null on an
incomplete scan; `observed_counts` reports only observed material. Exit 0 means
complete within this contract, not successful delivery. Exit 2 means an invalid
query or incomplete scan.

## Open loops: `view=owed`

```bash
letterbox query view=owed to=reviewer             # oldest 20
letterbox query view=owed to=reviewer --limit 0   # all of them
```

What does this agent still owe? A compatibility-v2 preset over the same facts,
so `view=` runs compatibility-v2 without `--compat-v2`. It is not a second
definition of answered. A letter is **owed** when it is unfiled in the agent's
own inbox and can obligate (`type: request`, or `requires_ack: true`). Answering
does not take it off the view; filing does. It is answered when a result or
nack from the agent to its sender carries `re:` equal to its id. A reply of any
other type, or anyone else's, does not answer it. `to=` names the agent and is
the only filter the view takes; the scan is always box-wide.

- **Tiers:** `UNACKED` means the letter does not say `requires_ack: false`
  (it says `true`, or the field is missing or unreadable) and there is no `ack` letter from the agent to the
  sender with `re:` equal to the id; `OPEN` means a request or phone letter that says
  `requires_ack: false` and has no answer yet: it needs a result, a nack or filing,
  and `counts.open` counts these; `ACCEPTED-OPEN` means acknowledged but no result or
  nack yet; `ANSWERED` means a result or nack answers it and it waits only to
  be filed. Tiers come from letters, never from `.ack` sidecars. Until a dispute
  verb exists, `UNACKED` is also the signal for work that may be contested.
- **Phone letters:** a letter whose sender has no mailbox in the box (Agent
  Letter Bridge writes these) or is `external-bridge` is owed whatever its type,
  because nobody can mark a phone message as a request. Its answer never lands
  in an inbox, so the view reads exactly one file, `<agent>/outbox/reply-<id>.md`.
  That file, which the bridge writes before sending, makes the tier
  `ANSWERED-UNPROVEN`, with the note "answered (delivery unproven)". It shows
  a reply was composed, not delivered, so the letter stays listed until it is
  filed. The outbox is never scanned as a folder, and no transport receipt is read.
- **Time:** the envelope `sent:` only; anything else is unknown time. Cards run
  oldest first, unknown-time letters last, and `counts.unknown_time` counts
  them. `overdue` is `yes` when `deadline:` is strictly before `--now` (default:
  the current UTC instant), `unknown` when the deadline does not parse.
- **Budget:** `--limit` (default 20; 0 for no limit) cuts the oldest-first list.
  A cut list says `truncated: true`; `counts` always covers every owed letter.
- An incomplete scan lists candidates as `owed: unknown`, never as owed or
  settled, and exits 2. An empty list is scoped to the folders read.
- An agent with no mailbox in the box is refused with `no_mailbox_for_agent`
  and exit 2, not shown as owing nothing. Check `LETTERBOX_DIR` and the name.

## Shared boundaries

- The graph is evaluated before display filters. A hidden matching result can
  still close a visible request. ACK is not terminal; result and nack are.
- An answer requires reversed sender/recipient provenance, not just a `re` value.
  A filed letter is closed but not necessarily answered.
- `external-bridge` is reserved. A sender or recipient absent from the scanned
  participants is also treated conservatively as potentially external: the reply
  route is `external` and delivery is answer-unknown. This includes unknown
  senders that are not bridges; it does not prove their transport. When a
  compatibility query explicitly narrows participants, an agent outside that
  scope is likewise treated as potentially external. With both endpoints in the
  scope, the route is `letterbox` unless an endpoint is `external-bridge`. No
  transport receipts are consulted.
- Scans cover direct `*.md` leaves in each participant's `inbox` and `processed`.
  `locks`, outbox drafts, and ordinary sidecars are not inbound letters.
- Compatibility-v2 scans enumerate monthly `archive/processed/YYYY-MM` folders; strict-v1 keeps the existing `inbox`/`processed` scope. `view=owed` can use exact closeout ledgers for related archived rows; an exact archive-coverage mismatch selects the full archive scan and reports that fallback in scope. See [whole-thread closeout](closeout.md).
- Header reads are bounded and stop at the closing delimiter. Both modes make
  best-effort checks for observed directory and leaf changes, including a second
  header read. Neither mode is an atomic snapshot, a global-absence proof, or a
  transport-delivery receipt. A rewrite after the second header read can escape
  if metadata collides; a create-then-delete between listings, a byte-for-byte
  reverted rewrite, or a body-only change can also escape. A guarantee requires
  coordinating writers with readers; query does not provide that writer barrier.
- Query itself never writes. The v0.5.0 writer separately adds `sent` and
  `send --supersedes <id>` with bounded reference validation. See the
  [publication timestamp and supersession rules](../SPEC.md#publication-timestamps-and-supersession-v050).
  Supersession is an annotation, not authorization: no sender-ownership lookup
  is performed, and a reference does not rewrite its predecessor.

Both query modes accept ids and id references of 1–243 ASCII characters from
`[A-Za-z0-9._:-]`, matching the writer's 255-byte filename budget minus the
12-byte temporary-name wrapper. Long v0.4.0 ids are not truncated or rewritten.
New sends separately reserve room for the recipient's reply suffix when bounding
their slug; see [SPEC.md](../SPEC.md) for the per-send formula and legacy limits.

Older writers could accept line breaks in reference, deadline, or session inputs.
Duplicate-key envelopes from that behavior make strict mode refuse and compatibility
mode report incomplete results; neither mode rewrites them. A syntactically valid
forged legacy field is indistinguishable from intentional metadata: query is not
writer authentication. Current send/reply header validation prevents these input
injection paths for newly published letters.

Validation uses disposable synthetic mailboxes, including refusal and negative
controls. Passing these tests does not qualify a live adapter, a private corpus,
hardware crash durability, or a platform that has not run the tests.
