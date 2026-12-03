#!/bin/bash
# Fill in your topic, then: ./run.sh   (Ctrl+C to stop)
cd "$(dirname "$0")"
export NTFY_TOPIC="${NTFY_TOPIC:-CHANGE-ME-to-a-long-random-topic}"
export MIN_PRICE_EUR="${MIN_PRICE_EUR:-800}"
# caffeinate keeps a Mac from idle-sleeping (lid closed still sleeps).
if command -v caffeinate >/dev/null; then
  exec caffeinate -i python3 -u campus_watch.py
else
  exec python3 -u campus_watch.py
fi
