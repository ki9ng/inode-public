#!/bin/bash
# allstar-infer.sh — inotifywait loop for iNode inference
# Offloads to Oracle ARM; falls back to local on failure.
# Config is read from inode.conf via inode-config-env.sh

CONF_ENV="$(dirname "$0")/inode-config-env.sh"
if [ ! -f "$CONF_ENV" ]; then
    echo "ERROR: inode-config-env.sh not found alongside allstar-infer.sh" >&2
    exit 1
fi
# shellcheck source=inode-config-env.sh
source "$CONF_ENV"

# Validate required vars
for v in RAW DB VENV_PATH APP_DIR; do
    if [ -z "${!v}" ]; then
        echo "ERROR: $v is not set. Check inode.conf." >&2
        exit 1
    fi
done

source "$VENV_PATH/bin/activate"

run_inference() {
    local gsm="$1"
    local base
    base=$(basename "$gsm")
    local LOCK="/tmp/infer_${base}.lock"

    [ -f "$LOCK" ] && return
    touch "$LOCK"

    sqlite3 "$DB" \
      "UPDATE utterances SET status='processing' WHERE gsm_path='$gsm' AND status IN ('transcribing','processing');" 2>/dev/null

    if [ -n "$ORACLE_HOST" ]; then
        scp -i "$ORACLE_KEY" -o StrictHostKeyChecking=no -o BatchMode=yes -o ConnectTimeout=10 \
            "$gsm" "${ORACLE_HOST}:~/backlog/${base}" 2>/dev/null

        if [ $? -ne 0 ]; then
            echo "WARNING: SCP to Oracle failed for $base — falling back to local"
            sqlite3 "$DB" "UPDATE utterances SET status='transcribing' WHERE gsm_path='$gsm' AND status='processing';" 2>/dev/null
            python3 "$APP_DIR/inode-infer.py" "$gsm"
            rm -f "$LOCK"
            return
        fi

        ssh -i "$ORACLE_KEY" -n -o StrictHostKeyChecking=no -o ConnectTimeout=60 \
            "$ORACLE_HOST" \
            ". ~/tf-env/bin/activate && export OPENBLAS_NUM_THREADS=1 && python3 ~/inode-infer.py ~/backlog/${base}" 2>&1

        if [ $? -ne 0 ]; then
            echo "WARNING: Oracle inference failed for $base — falling back to local"
            sqlite3 "$DB" "UPDATE utterances SET status='transcribing' WHERE gsm_path='$gsm' AND status='processing';" 2>/dev/null
            python3 "$APP_DIR/inode-infer.py" "$gsm"
        else
            RESULT_JSON=$(ssh -i "$ORACLE_KEY" -n -o StrictHostKeyChecking=no "$ORACLE_HOST" \
              "sqlite3 ~/allstar.db \"SELECT json_object('gsm_path','${gsm}','transcript',COALESCE(transcript,''),'confidence',COALESCE(confidence,0.0),'mdc_id',mdc_id,'embedding',lower(hex(embedding))) FROM utterances WHERE gsm_path LIKE '%${base}' ORDER BY id DESC LIMIT 1;\"" 2>/dev/null)
            if [ -n "$RESULT_JSON" ]; then
                RESULT_FILE="/tmp/infer_result_${base%.gsm}.json"
                echo "$RESULT_JSON" > "$RESULT_FILE"
                python3 "$APP_DIR/inode-sync.py" "$RESULT_FILE" 2>/dev/null
                rm -f "$RESULT_FILE"
                ssh -i "$ORACLE_KEY" -n -o StrictHostKeyChecking=no "$ORACLE_HOST" "rm -f ~/backlog/${base}" 2>/dev/null
            fi
        fi
    else
        # No Oracle configured — run locally
        python3 "$APP_DIR/inode-infer.py" "$gsm"
    fi

    rm -f "$LOCK"
}

# Reset stale 'processing' stubs from previous crash
sqlite3 "$DB" \
  "UPDATE utterances SET status='transcribing' WHERE status='processing';"

# Startup sweep — find missed/untranscribed files
sqlite3 "$DB" "SELECT gsm_path FROM utterances;" | sort > /tmp/infer_processed.txt
ls "$RAW"/*.gsm 2>/dev/null | sort > /tmp/infer_ondisk.txt
comm -23 /tmp/infer_ondisk.txt /tmp/infer_processed.txt > /tmp/infer_missed.txt
sqlite3 "$DB" \
  "SELECT gsm_path FROM utterances WHERE transcript IS NULL AND status != 'transcribing';" >> /tmp/infer_missed.txt
sort -u /tmp/infer_missed.txt -o /tmp/infer_missed.txt

while read -r missed; do
    [ -z "$missed" ] && continue
    ts=$(basename "$missed" .gsm)
    [[ "$ts" =~ ^[0-9]{14}$ ]] || continue
    iso_ts="${ts:0:4}-${ts:4:2}-${ts:6:2}T${ts:8:2}:${ts:10:2}:${ts:12:2}"
    sqlite3 "$DB" \
      "INSERT OR IGNORE INTO utterances (speaker_id, transcript, timestamp, gsm_path, status) \
       VALUES (NULL, NULL, '${iso_ts}', '${missed}', 'transcribing');
       UPDATE utterances SET status='transcribing' WHERE gsm_path='${missed}' AND transcript IS NULL AND status NOT IN ('processing','done');"
done < /tmp/infer_missed.txt
echo "Startup sweep: $(wc -l < /tmp/infer_missed.txt) files queued"

while read -r missed; do
    [ -z "$missed" ] && continue
    [[ "$(basename "$missed" .gsm)" =~ ^[0-9]{14}$ ]] || continue
    echo "Startup sweep: processing $missed"
    run_inference "$missed"
done < /tmp/infer_missed.txt
rm -f /tmp/infer_processed.txt /tmp/infer_ondisk.txt /tmp/infer_missed.txt

# Stub inserter — immediate queued bubble in UI for each new GSM
inotifywait -m -e close_write --format '%f' "$RAW" 3>/dev/null | while read -r filename; do
    [[ "$filename" == *.gsm ]] || continue
    [[ "${filename%.gsm}" =~ ^[0-9]{14}$ ]] || continue
    ts="${filename%.gsm}"
    iso_ts="${ts:0:4}-${ts:4:2}-${ts:6:2}T${ts:8:2}:${ts:10:2}:${ts:12:2}"
    sqlite3 "$DB" \
      "INSERT OR IGNORE INTO utterances (speaker_id, transcript, timestamp, gsm_path, status) \
       VALUES (NULL, NULL, '${iso_ts}', '${RAW}/${filename}', 'transcribing');" 2>/dev/null
done &

# Processor — sequential inference, one file at a time
inotifywait -m -e close_write --format '%f' "$RAW" 3>/dev/null | while read -r filename; do
    [[ "$filename" == *.gsm ]] || continue
    [[ "${filename%.gsm}" =~ ^[0-9]{14}$ ]] || continue
    [ -f "$PAUSE_FLAG" ] && continue
    run_inference "$RAW/$filename"
done
