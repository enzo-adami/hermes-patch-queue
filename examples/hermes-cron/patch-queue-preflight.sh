#!/bin/bash
# Preflight, for Hermes' cron in no-agent mode: what this script prints is delivered as is, and an
# empty output stays silent. The preflight prints its verdict on every run; this passes it on only
# when a unit is about to break or upstream could not be read (exit 1).
#   hermes cron create "15 */6 * * *" --name patch-queue-preflight --script patch-queue-preflight.sh --no-agent --deliver telegram
QUEUE_TOOLS="$HOME/src/hermes-patch-queue/bin"

out=$(/usr/bin/python3 -I "$QUEUE_TOOLS/patch-queue-preflight" 2>&1) || printf '%s\n' "$out"
exit 0
