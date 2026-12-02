#!/bin/bash
# Daily check, for Hermes' cron in no-agent mode: what this script prints is delivered as is, and
# an empty output stays silent. patch-queue-check prints nothing when all is well, so this speaks
# only when something needs a look.
#   hermes cron create "0 9 * * *" --name patch-queue-check --script patch-queue-check.sh --no-agent --deliver telegram
QUEUE_TOOLS="$HOME/src/hermes-patch-queue/bin"

out=$(/usr/bin/python3 -I "$QUEUE_TOOLS/patch-queue-check" 2>&1)
rc=$?
[ -z "$out" ] || printf '%s\n' "$out"
# 1 = problems, listed above. Anything else means the check itself failed: let Hermes flag it.
[ "$rc" -le 1 ] || exit "$rc"
