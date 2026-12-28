#!/usr/bin/env bash
# Used by .github/workflows/clock.yml. Starts 5 rounds, one each hour at :23.
set -u

start_round() {
  for _ in 1 2 3; do
    if gh workflow run arena.yml -f action=trade; then
      echo "Round started at $(date -u)"
      return
    fi
    sleep 20
  done
  echo "Could not start this round. Trying again next hour."
}

# Catch up right away if the last round was more than 90 minutes ago.
last=$(python3 -c 'import json; print(json.load(open("data/state.json"))["updated"])' 2>/dev/null || echo 0)
if (( $(date +%s) - last > 5400 )); then start_round; fi

for _ in 1 2 3 4 5; do
  sleep 60 # so one :23 can never start two rounds
  now=$(date +%s)
  sleep $(( (3600 + 23 * 60 - now % 3600) % 3600 ))
  start_round
done
