# Agent Letterbox for cmux roadmap

## Shipped in v0.3.0

Agent Letterbox for cmux is a filesystem-first coordination layer for live multi-agent coding teams.

- Durable letters with explicit ACK, RESULT, NACK, and filing lifecycle.
- One-shot RESULT/NACK for requests that explicitly opt out of ACK.
- Safe reference handling: full ID, display ID, or unique opaque doorbell token.
- Operational inbox view: live work first, stale work last, progress age, `--recent`, `read`, and read-only threads.
- Additive v0.2-compatible doorbell token and safe `nudge` for existing open letters.
- Honest cmux outcomes: `submitted`, `pasted_not_submitted`, or `no_live_surface`—never a claim that an agent read a letter.
- Public privacy, vocabulary, mutation, and early-abort test gates.

## Added in v0.8.0

- Whole-thread closeout moves finished, filed history into monthly archives while open and recent threads stay active.
- Exact plan hashes, root binding, preflight, rollback and repeated-closeout chains protect archive mutations.
- Archived exact reads, replies and file resolution use monthly paths; owed queries route through manifest-bound closeout indexes with a full-scan fallback.
- The cmux edition ships this support first. Other editions need their own verification before claiming archive support.

## Next

- Observe real archive closeout use before adding more helper surface.
- Consider a full outbox/open-bets view only after an explicit trust-model review.
- Consider intentional group send only if real team usage justifies it.
- Improve operator diagnostics without turning Letterbox into a dispatcher or task board.

## Deferred / out of scope

- Customer messaging apps remain native and independent of Letterbox.
- Any external messaging or external-doorbell transport requires a separate, app-neutral charter.
- Auto-registration, machine read receipts, automatic reassignment, and guaranteed wake claims remain out of scope.
- Cross-host transport, message signing, and external agent-runtime adapters require separate evidence-led work.
