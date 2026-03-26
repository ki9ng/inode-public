#!/usr/bin/env python3
"""
iNode Oracle Sync — merges a JSON inference result into the local DB.
Called by allstar-infer.sh after each Oracle inference run.
Usage: python3 inode-sync.py <result.json>
"""
import sys, os, sqlite3, json
import numpy as np
from datetime import datetime
from inode_config import load as load_cfg

cfg               = load_cfg(require_keys=["DB_PATH"])
DB_PATH           = cfg["DB_PATH"]
THRESHOLD_KNOWN   = cfg["THRESHOLD_KNOWN"]
THRESHOLD_UNKNOWN = cfg["THRESHOLD_UNKNOWN"]


def cosine(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def find_or_create_speaker(con, embedding, callsign=None, mdc_id=None):
    if mdc_id:
        row = con.execute(
            "SELECT s.id FROM speakers s JOIN utterances u ON u.speaker_id=s.id "
            "WHERE u.mdc_id=? AND s.callsign IS NOT NULL ORDER BY s.id ASC LIMIT 1",
            (mdc_id,)
        ).fetchone()
        if row:
            return row[0]

    if callsign:
        row = con.execute(
            "SELECT id FROM speakers WHERE callsign=? LIMIT 1", (callsign,)
        ).fetchone()
        if row:
            return row[0]

    if embedding is not None:
        speakers = con.execute(
            "SELECT id, callsign, embedding, threshold FROM speakers"
        ).fetchall()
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
        if best_score >= threshold:
            return best_id

    if embedding is None:
        return None
    label = f"SPEAKER_{con.execute('SELECT COUNT(*) FROM speakers').fetchone()[0]:02d}"
    now   = datetime.utcnow().isoformat()
    cur   = con.execute(
        "INSERT INTO speakers (label, callsign, embedding, first_seen, last_seen) VALUES (?,?,?,?,?)",
        (label, callsign, embedding.tobytes(), now, now)
    )
    con.commit()
    return cur.lastrowid


def main():
    if len(sys.argv) < 2:
        print("Usage: inode-sync.py <result.json>")
        sys.exit(1)

    with open(sys.argv[1]) as f:
        r = json.load(f)

    gsm_path   = r["gsm_path"]
    transcript = r["transcript"]
    confidence = r["confidence"]
    mdc_id     = r.get("mdc_id")
    callsign   = r.get("callsign")

    emb_hex   = r.get("embedding")
    embedding = np.frombuffer(bytes.fromhex(emb_hex), dtype=np.float32) if emb_hex else None

    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row

    speaker_id = find_or_create_speaker(con, embedding, callsign, mdc_id)

    if speaker_id and embedding is not None:
        con.execute(
            "UPDATE speakers SET embedding=?, last_seen=? WHERE id=?",
            (embedding.tobytes(), datetime.utcnow().isoformat(), speaker_id)
        )

    gsm_base = os.path.basename(gsm_path)
    con.execute(
        """UPDATE utterances
           SET speaker_id=?, transcript=?, confidence=?, mdc_id=?,
               status='done', embedding=?
           WHERE gsm_path LIKE ?""",
        (speaker_id, transcript, confidence, mdc_id,
         embedding.tobytes() if embedding is not None else None,
         f"%{gsm_base}")
    )
    con.commit()

    row  = con.execute("SELECT label, callsign FROM speakers WHERE id=?", (speaker_id,)).fetchone() if speaker_id else None
    name = (row["callsign"] or row["label"]) if row else "unknown"
    print(f"Synced: [{name}] (MDC:{mdc_id}) {transcript or '(no transcript)'}")
    con.close()


if __name__ == "__main__":
    main()
