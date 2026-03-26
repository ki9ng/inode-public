#!/usr/bin/env python3
"""
inode-oracle-pull.py — pulls embeddings Oracle already computed into OptiPlex DB.
Matches by GSM basename. Never touches transcript/status/timestamp.
Safe to run while allstar-infer.service is active.
"""
import sqlite3, json, subprocess, os
import numpy as np
from datetime import datetime
from inode_config import load as load_cfg

cfg               = load_cfg(require_keys=["DB_PATH", "ORACLE_HOST", "ORACLE_KEY"])
DB_PATH           = cfg["DB_PATH"]
ORACLE_KEY        = cfg["ORACLE_KEY"]
ORACLE_HOST       = cfg["ORACLE_HOST"]
THRESHOLD_KNOWN   = cfg["THRESHOLD_KNOWN"]
THRESHOLD_UNKNOWN = cfg["THRESHOLD_UNKNOWN"]


def cosine(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def find_speaker(con, embedding):
    speakers = con.execute("SELECT id, callsign, embedding, threshold FROM speakers").fetchall()
    best_id, best_score, best_is_known, best_threshold = None, -1, False, None
    for spk_id, cs, centroid_blob, spk_threshold in speakers:
        confirmed = con.execute(
            "SELECT embedding FROM speaker_embeddings WHERE speaker_id=?", (spk_id,)
        ).fetchall()
        if confirmed:
            score = max(cosine(embedding, np.frombuffer(r[0], dtype=np.float32)) for r in confirmed)
        elif centroid_blob:
            score = cosine(embedding, np.frombuffer(centroid_blob, dtype=np.float32))
        else:
            continue
        if score > best_score:
            best_score, best_id, best_is_known, best_threshold = score, spk_id, bool(cs), spk_threshold
    threshold = best_threshold if best_threshold is not None else (THRESHOLD_KNOWN if best_is_known else THRESHOLD_UNKNOWN)
    return best_id if best_score >= threshold else None


if not ORACLE_HOST:
    print("ERROR: ORACLE_HOST not set in inode.conf")
    raise SystemExit(1)

print("Fetching embeddings from Oracle...")
result = subprocess.run([
    "ssh", "-i", ORACLE_KEY, "-o", "StrictHostKeyChecking=no",
    ORACLE_HOST,
    "sqlite3 ~/allstar.db \"SELECT json_object('base',replace(replace(gsm_path,rtrim(gsm_path,replace(gsm_path,'/','')),''),'backlog/',''),'emb',lower(hex(embedding))) FROM utterances WHERE embedding IS NOT NULL;\""
], capture_output=True, text=True, timeout=30)

if result.returncode != 0:
    print(f"SSH failed: {result.stderr}")
    raise SystemExit(1)

lines = [l.strip() for l in result.stdout.strip().splitlines() if l.strip()]
print(f"Oracle returned {len(lines)} embedded utterances")

con = sqlite3.connect(DB_PATH)
updated = skipped = 0

for line in lines:
    try:
        obj     = json.loads(line)
        base    = obj.get("base", "").strip()
        emb_hex = obj.get("emb", "")
        if not base or not emb_hex:
            skipped += 1
            continue

        embedding = np.frombuffer(bytes.fromhex(emb_hex), dtype=np.float32)
        row = con.execute(
            "SELECT id, speaker_id FROM utterances WHERE gsm_path LIKE ? AND embedding IS NULL",
            (f"%{base}",)
        ).fetchone()
        if not row:
            skipped += 1
            continue

        utt_id, current_speaker_id = row
        speaker_id = find_speaker(con, embedding) or current_speaker_id

        con.execute(
            "UPDATE utterances SET embedding=?, speaker_id=COALESCE(?,speaker_id) WHERE id=?",
            (embedding.tobytes(), speaker_id, utt_id)
        )
        if speaker_id:
            con.execute(
                "UPDATE speakers SET embedding=?, last_seen=? WHERE id=?",
                (embedding.tobytes(), datetime.utcnow().isoformat(), speaker_id)
            )
        con.commit()
        updated += 1

    except Exception as e:
        print(f"  Error: {e}")
        skipped += 1

con.close()
print(f"Done — updated:{updated}  skipped:{skipped}")
