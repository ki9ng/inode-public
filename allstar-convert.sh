#!/bin/bash
# allstar-convert.sh — batch GSM → WAV conversion utility
CONF_ENV="$(dirname "$0")/inode-config-env.sh"
source "$CONF_ENV" || exit 1

CONVERTED="$(dirname "$GSM_DIR")/converted"
mkdir -p "$CONVERTED"

for f in "$GSM_DIR"/*.gsm; do
    base=$(basename "$f" .gsm)
    out="$CONVERTED/${base}.wav"
    [ -f "$out" ] && continue
    sox -t gsm -r 8000 -c 1 "$f" -t wav -r 16000 -e signed -b 16 "$out" && echo "converted: $base"
done
