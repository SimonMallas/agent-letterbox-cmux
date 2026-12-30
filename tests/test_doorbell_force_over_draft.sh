#!/usr/bin/env bash
# cmux refuses `cmux send` when it reads text in the agent's prompt, and it
# counts an agent's own greyed suggestion or a queued message as text. The
# doorbell rings over a draft by design, so that one refusal is retried once
# with --force. Nothing else is forced: an open dialog, any other failure and
# a timeout keep their outcome.
set -euo pipefail

EDITION="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
work="$(mktemp -d /tmp/lb-force.XXXXXX)"
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/bin" "$work/box/agent/inbox"

# Mock cmux: one live surface and a log of every call. MOCK_SEND decides the
# plain send, MOCK_FORCE the forced one: ok, holds_text, dialog, fail, hang.
cat > "$work/bin/cmux" <<'MOCK'
#!/usr/bin/env bash
echo "$*" >> "$MOCK_LOG"
act() {
  case "$1" in
    holds_text) echo 'Error: send: the agent prompt in surface:1 holds text someone is typing, so nothing was sent. Retry when the prompt is clear, or pass --force to send anyway.' >&2; exit 1 ;;
    dialog) echo 'Error: send: surface:1 is waiting on a question or dialog, so nothing was sent. Retry once it is answered, or pass --force to send anyway.' >&2; exit 1 ;;
    fail) echo 'Error: send: surface not found' >&2; exit 1 ;;
    hang) sleep 30 ;;
  esac
}
case "$1" in
  tree) echo 'surface:1 [terminal] "agent - pane"' ;;
  send) if [[ " $* " == *" --force "* ]]; then act "${MOCK_FORCE:-ok}"; else act "${MOCK_SEND:-ok}"; fi ;;
esac
exit 0
MOCK
chmod +x "$work/bin/cmux"
printf 'agent\tsurface:1\n' > "$work/box/cmux-agents.tsv"
export MOCK_LOG="$work/calls.log"

pass=0
ok() { printf 'PASS: %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf 'FAIL: %s\n' "$1" >&2; cat "$MOCK_LOG" >&2; exit 1; }
adapter() { # [env assignments...]
  : > "$MOCK_LOG"
  env PATH="$work/bin:$PATH" LETTERBOX_DIR="$work/box" LETTERBOX_CMUX_SUBMIT=1 \
    LETTERBOX_DOORBELL_ENTER_DELAY=0 LETTERBOX_DOORBELL_TIMEOUT=1 "$@" \
    "$EDITION/adapters/cmux.sh" agent info 0a1b2c3d 2>/dev/null
}
# The typing calls only, in order, one word each: send, force, enter.
calls() {
  grep -E '^(send|send-key) ' "$MOCK_LOG" | while IFS= read -r c; do
    case "$c" in
      'send --force '*) printf 'force ' ;;
      'send-key '*' Enter') printf 'enter ' ;;
      'send '*) printf 'send ' ;;
    esac
  done
}
submitted="doorbell-outcome v=1 outcome=submitted reason=- target=surface:1"
failed="doorbell-outcome v=1 outcome=no_live_surface reason=send_failed target=-"
unconfirmed="doorbell-outcome v=1 outcome=no_live_surface reason=unconfirmed target=-"
line="📬 letterbox doorbell: unacked info in $work/box/agent/inbox/ — please check · 0a1b2c3d"

out="$(adapter)"
[[ "$out" == "$submitted" && "$(calls)" == "send enter " ]] || bad "a clear prompt rings without --force ($out; $(calls))"
ok "a clear prompt rings without --force"

out="$(adapter MOCK_SEND=holds_text)"
[[ "$out" == "$submitted" ]] || bad "a prompt that holds text still rings ($out)"
[[ "$(calls)" == "send force enter " ]] || bad "holds text: one plain send, one forced send, one Enter ($(calls))"
[[ "$(grep -E '^send --force ' "$MOCK_LOG")" == "send --force --surface surface:1 $line" ]] \
  || bad "the forced send types the same doorbell line to the same surface"
ok "holds text: exactly one --force retry, then one Enter"

for refusal in dialog fail; do
  out="$(adapter MOCK_SEND="$refusal")"
  [[ "$out" == "$failed" && "$(calls)" == "send " ]] || bad "$refusal is not forced ($out; $(calls))"
done
ok "an open dialog and any other failure are not forced"

out="$(adapter MOCK_SEND=hang)"
[[ "$out" == "$unconfirmed" && "$(calls)" == "send " ]] || bad "a timed-out send is not forced ($out; $(calls))"
ok "a timed-out send is unconfirmed and not forced"

for refusal in holds_text dialog fail; do
  out="$(adapter MOCK_SEND=holds_text MOCK_FORCE="$refusal")"
  [[ "$out" == "$failed" && "$(calls)" == "send force " ]] || bad "forced send refused ($refusal): send_failed, no Enter, no third send ($out; $(calls))"
done
out="$(adapter MOCK_SEND=holds_text MOCK_FORCE=hang)"
[[ "$out" == "$unconfirmed" && "$(calls)" == "send force " ]] || bad "forced send timed out: unconfirmed, no Enter ($out; $(calls))"
ok "a failed forced send keeps its outcome and presses no Enter"

printf 'doorbell force over draft: PASS (%d)\n' "$pass"
