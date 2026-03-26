#!/bin/bash
# inode-backlog.sh — re-process all stuck utterances via Oracle (or locally).
# Safe to run while allstar-infer.sh is active — uses per-file locks.

CONF_ENV="$(dirname "$0")/inode-config-env.sh"
source "$CONF_ENV" || exit 1
source "$VENV_PATH/bin/activate"

LOG="$(dirname "$DB")/allstar-logs/backlog-$(date +%Y%m%d-%H%M%S).log"
RESULTS_DIR="/tmp/inode-backlog-results"
mkdir -p "$RESULTS_DIR" "$(dirname "$DB")/allstar-logs"

echo "[$(date)] inode-backlog starting" | tee -a "$LOG"

sqlite3 "$DB" \
  "SELECT gsm_path FROM utterances
   WHERE status='transcribing' AND gsm_path LIKE '%/2026%.gsm'
   ORDER BY timestamp ASC;" > /tmp/inode-backlog-queue.txt

TOTAL=$(wc -l < /tmp/inode-backlog-queue.txt)
echo "[$(date)] Found $TOTAL stuck utterances" | tee -a "$LOG"

PROCESSED=0; FAILED=0; INDEX=0

while IFS= read -r gsm_path <&3; do
    [ -z "$gsm_path" ] && continue
    INDEX=$((INDEX + 1))
    base=$(basename "$gsm_path")
    stem="${base%.gsm}"
    LOCK="/tmp/infer_${base}.lock"

    if [ -f "$LOCK" ]; then
        echo "[$INDEX/$TOTAL] SKIP $base — locked" | tee -a "$LOG"
        continue
    fi
    touch "$LOCK"

    if [ ! -f "$gsm_path" ]; then
        echo "[$INDEX/$TOTAL] SKIP $base — not on disk" | tee -a "$LOG"
        sqlite3 "$DB" "UPDATE utterances SET status='done', transcript='' WHERE gsm_path='$gsm_path';"
        rm -f "$LOCK"; continue
    fi

    sqlite3 "$DB" "UPDATE utterances SET status='processing' WHERE gsm_path='$gsm_path' AND status='transcribing';"
    echo "[$(date)] [$INDEX/$TOTAL] Processing $base..." | tee -a "$LOG"

    if [ -n "$ORACLE_HOST" ]; then
        scp -i "$ORACLE_KEY" -o StrictHostKeyChecking=no -o BatchMode=yes -o ConnectTimeout=15 \
            "$gsm_path" "${ORACLE_HOST}:~/backlog/${base}" >> "$LOG" 2>&1
        if [ $? -ne 0 ]; then
            echo "[FAIL] SCP failed for $base" | tee -a "$LOG"
            sqlite3 "$DB" "UPDATE utterances SET status='transcribing' WHERE gsm_path='$gsm_path' AND status='processing';"
            rm -f "$LOCK"; FAILED=$((FAILED + 1)); continue
        fi

        RESULT_JSON=$(ssh -i "$ORACLE_KEY" -n -o StrictHostKeyChecking=no -o ConnectTimeout=90 \
            "$ORACLE_HOST" \
            ". ~/tf-env/bin/activate && export OPENBLAS_NUM_THREADS=1 && \
             python3 ~/inode-infer.py ~/backlog/${base} 2>/dev/null && \
             sqlite3 ~/allstar.db \
               \"SELECT json_object('gsm_path','${gsm_path}','transcript',COALESCE(transcript,''),'confidence',COALESCE(confidence,0.0),'mdc_id',mdc_id,'embedding',null) FROM utterances WHERE gsm_path LIKE '%${base}' ORDER BY id DESC LIMIT 1;\"" 2>>"$LOG")

        if [ $? -ne 0 ] || [ -z "$RESULT_JSON" ]; then
            echo "[FAIL] Oracle inference failed for $base — falling back to local" | tee -a "$LOG"
            sqlite3 "$DB" "UPDATE utterances SET status='transcribing' WHERE gsm_path='$gsm_path' AND status='processing';"
            python3 "$APP_DIR/inode-infer.py" "$gsm_path" >> "$LOG" 2>&1
            if [ $? -eq 0 ]; then
                PROCESSED=$((PROCESSED + 1))
            else
                FAILED=$((FAILED + 1))
            fi
            rm -f "$LOCK"; continue
        fi

        JSON_LINE=$(echo "$RESULT_JSON" | grep '^{' | tail -1)
        RESULT_FILE="$RESULTS_DIR/${stem}.json"
        echo "$JSON_LINE" > "$RESULT_FILE"
        python3 "$APP_DIR/inode-sync.py" "$RESULT_FILE" >> "$LOG" 2>&1
        if [ $? -eq 0 ]; then
            PROCESSED=$((PROCESSED + 1))
            echo "[OK] $base done. ($PROCESSED/$TOTAL)" | tee -a "$LOG"
            ssh -i "$ORACLE_KEY" -n -o StrictHostKeyChecking=no "$ORACLE_HOST" "rm -f ~/backlog/${base}" 2>/dev/null
        else
            echo "[FAIL] inode-sync failed for $base" | tee -a "$LOG"
            sqlite3 "$DB" "UPDATE utterances SET status='transcribing' WHERE gsm_path='$gsm_path' AND status='processing';"
            FAILED=$((FAILED + 1))
        fi
    else
        # Local fallback
        python3 "$APP_DIR/inode-infer.py" "$gsm_path" >> "$LOG" 2>&1
        if [ $? -eq 0 ]; then
            PROCESSED=$((PROCESSED + 1))
            echo "[OK] $base done locally. ($PROCESSED/$TOTAL)" | tee -a "$LOG"
        else
            echo "[FAIL] Local inference failed for $base" | tee -a "$LOG"
            sqlite3 "$DB" "UPDATE utterances SET status='transcribing' WHERE gsm_path='$gsm_path' AND status='processing';"
            FAILED=$((FAILED + 1))
        fi
    fi

    rm -f "$LOCK"
done 3< /tmp/inode-backlog-queue.txt

rm -f /tmp/inode-backlog-queue.txt
echo "" | tee -a "$LOG"
echo "[$(date)] Backlog complete. Processed: $PROCESSED / $TOTAL, Failed: $FAILED" | tee -a "$LOG"
echo "Log: $LOG"
