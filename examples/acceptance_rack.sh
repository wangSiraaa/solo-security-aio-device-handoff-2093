#!/usr/bin/env bash
# Acceptance sequence for the simulated exhibition page-rack domain.
# It shows, on one shared linkage, who actually moves and who waits at which page.
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
H="$ROOT/handoff"
STATE="${HANDOFF_STATE:-/tmp/rack-acceptance.json}"
rm -f "$STATE" "$STATE.lock"

"$H" --state "$STATE" seed >/dev/null

say() { printf '\n### %s\n' "$1"; }
issue() { "$H" --state "$STATE" --compact call --op itinerary_issue --rack RACK-A "$@" \
          | python3 -c 'import json,sys; print(json.load(sys.stdin)["ticket_id"])'; }

say '1. Free linkage: witnessed, entrusted knob turns to the next page'
TICKET="$(issue)"
"$H" --state "$STATE" call --op rack_advance --ticket "$TICKET"

say '2. Retrofit to a block safe only when stationary: no move ticket can be issued'
"$H" --state "$STATE" call --op component_move_policy --component BLK-DUO-1 --policy stationary_only
"$H" --state "$STATE" call --op itinerary_issue --rack RACK-A || true

say '3. Restore the original block; the reader physically holds the linkage under RSV-1'
"$H" --state "$STATE" call --op component_move_policy --component BLK-DUO-1 --policy movable
TICKET="$(issue)"
"$H" --state "$STATE" call --op reservation_occupy --reservation RSV-1
"$H" --state "$STATE" call --op rack_advance --ticket "$TICKET" || true
"$H" --state "$STATE" call --op show \
  | python3 -c 'import json,sys; s=json.load(sys.stdin)["state"]; print("page held at:", s["racks"]["RACK-A"]["page"]); print("open todos:", [(t["id"], t["kind"]) for t in s["todos"] if t["status"]=="open"])'

say '4. Reader returns: motion resumes; reservation lookup shows the real page and to-dos'
"$H" --state "$STATE" call --op reservation_release --reservation RSV-1
TICKET="$(issue)"
"$H" --state "$STATE" call --op rack_advance --ticket "$TICKET"
"$H" --state "$STATE" call --op reservation_lookup --reservation RSV-1
"$H" --state "$STATE" order WO-V

say '5. Whole-run exhibition block: urgent read waits; only the exhibition owner moves'
"$H" --state "$STATE" call --op exhibition_block --id EXH-1 --linkage LK-MAIN \
  --from-page 3 --to-page 8 --order WO-SHOW
"$H" --state "$STATE" call --op urgent_read_request --linkage LK-MAIN --order WO-URGENT
TICKET="$(issue --order WO-SHOW)"
"$H" --state "$STATE" call --op rack_advance --ticket "$TICKET" --exhibition EXH-1
TICKET="$(issue)"
"$H" --state "$STATE" call --op rack_advance --ticket "$TICKET" || true

say '6. Safe-stop hand-off at the real page; nothing moves until the reader returns in person'
"$H" --state "$STATE" call --op linkage_handoff --reservation RSV-1 --exhibition EXH-1 \
  --request early-proofread
"$H" --state "$STATE" call --op reservation_release --reservation RSV-1 || true
"$H" --state "$STATE" call --op linkage_return --reservation RSV-1 --late \
  --note "reader overran the proofreading window"
TICKET="$(issue --order WO-SHOW)"
"$H" --state "$STATE" call --op rack_advance --ticket "$TICKET" --exhibition EXH-1

say '7. Exhibition ends: the urgent order is accepted; late-return slip stays on record'
"$H" --state "$STATE" call --op exhibition_release --id EXH-1
"$H" --state "$STATE" call --op urgent_read_request --linkage LK-MAIN --order WO-URGENT
"$H" --state "$STATE" call --op reservation_lookup --reservation RSV-1
