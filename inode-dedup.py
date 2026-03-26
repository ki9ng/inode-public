#!/usr/bin/env python3
"""
inode-dedup.py — SPEAKER_?? dedup/merge
Pass 1: match SPEAKER_?? against labeled speakers — reassign if above threshold
Pass 2: cluster SPEAKER_?? against each other — merge duplicates, keep highest utt_count
Recovery: python3 inode-dedup.py --rollback
"""
import sqlite3, sys, warnings, shutil
warnings.filterwarnings("ignore")
import numpy as np
from datetime import datetime
from collections import defaultdict
from inode_config import load as load_cfg

cfg               = load_cfg(require_keys=["DB_PATH"])
DB_PATH           = cfg["DB_PATH"]
BACKUP            = DB_PATH + ".pre-dedup"
THRESHOLD_KNOWN   = cfg["THRESHOLD_KNOWN"]
THRESHOLD_UNKNOWN = cfg["THRESHOLD_UNKNOWN"]


def cosine(a, b):
    n = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.dot(a, b) / n) if n > 0 else 0.0

def load_embedding(blob):
    return np.frombuffer(blob, dtype=np.float32) if blob else None

def best_confirmed_score(con, spk_id, embedding):
    confirmed = con.execute(
        "SELECT embedding FROM speaker_embeddings WHERE speaker_id=?", (spk_id,)
    ).fetchall()
    if confirmed:
        return max(cosine(embedding, load_embedding(r[0])) for r in confirmed)
    return None


if "--rollback" in sys.argv:
    print(f"Restoring from {BACKUP}...")
    shutil.copy2(BACKUP, DB_PATH)
    print("Done.")
    sys.exit(0)

print(f"Backing up DB to {BACKUP}...")
shutil.copy2(DB_PATH, BACKUP)
print("Backup done.")

con = sqlite3.connect(DB_PATH)

labeled  = con.execute("SELECT id, callsign, embedding, threshold FROM speakers WHERE callsign IS NOT NULL").fetchall()
unknowns = con.execute("SELECT id, label, embedding FROM speakers WHERE callsign IS NULL AND embedding IS NOT NULL").fetchall()
print(f"Labeled speakers: {len(labeled)}  |  SPEAKER_?? with embeddings: {len(unknowns)}")

# ── Pass 1: match SPEAKER_?? → labeled ───────────────────────────────────────
print("\n── Pass 1: match SPEAKER_?? → labeled speakers ──")
reassigned = {}
for spk_id, label, emb_blob in unknowns:
    emb = load_embedding(emb_blob)
    best_id, best_score = None, -1
    for lab_id, callsign, lab_blob, lab_threshold in labeled:
        score = best_confirmed_score(con, lab_id, emb)
        if score is None:
            lab_emb = load_embedding(lab_blob)
            score = cosine(emb, lab_emb) if lab_emb is not None else -1
        if score > best_score:
            best_score, best_id = score, lab_id
    if best_score >= THRESHOLD_KNOWN and best_id is not None:
        row = con.execute("SELECT callsign FROM speakers WHERE id=?", (best_id,)).fetchone()
        print(f"  {label} (id={spk_id}) → {row[0]} (id={best_id}) score={best_score:.3f}")
        reassigned[spk_id] = best_id

for old_id, new_id in reassigned.items():
    con.execute("UPDATE utterances SET speaker_id=? WHERE speaker_id=?", (new_id, old_id))
    con.execute("UPDATE speaker_embeddings SET speaker_id=? WHERE speaker_id=?", (new_id, old_id))
    con.execute("DELETE FROM speakers WHERE id=?", (old_id,))
con.commit()
print(f"Pass 1: {len(reassigned)} merged into labeled speakers")

unknowns = con.execute("SELECT id, label, embedding FROM speakers WHERE callsign IS NULL AND embedding IS NOT NULL").fetchall()
print(f"Remaining SPEAKER_??: {len(unknowns)}")

# ── Pass 2: cluster SPEAKER_?? against each other ────────────────────────────
print("\n── Pass 2: cluster SPEAKER_?? duplicates ──")
ids    = [r[0] for r in unknowns]
labels = [r[1] for r in unknowns]
embs   = [load_embedding(r[2]) for r in unknowns]

parent = {i: i for i in range(len(ids))}
def find(x):
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x
def union(x, y):
    parent[find(x)] = find(y)

for i in range(len(ids)):
    for j in range(i+1, len(ids)):
        if embs[i] is not None and embs[j] is not None:
            if cosine(embs[i], embs[j]) >= THRESHOLD_UNKNOWN:
                union(i, j)

clusters = defaultdict(list)
for i in range(len(ids)):
    clusters[find(i)].append(i)

merged_clusters = 0
for root, members in clusters.items():
    if len(members) < 2:
        continue
    merged_clusters += 1
    utt_counts = [
        con.execute("SELECT COUNT(*) FROM utterances WHERE speaker_id=?", (ids[m],)).fetchone()[0]
        for m in members
    ]
    survivor_idx = members[max(range(len(members)), key=lambda x: utt_counts[x])]
    survivor_id  = ids[survivor_idx]
    losers       = [ids[m] for m in members if ids[m] != survivor_id]
    lnames       = [labels[m] for m in members if ids[m] != survivor_id]
    print(f"  Cluster: {labels[survivor_idx]} (id={survivor_id}) absorbs {lnames}")
    for loser_id in losers:
        con.execute("UPDATE utterances SET speaker_id=? WHERE speaker_id=?", (survivor_id, loser_id))
        con.execute("UPDATE speaker_embeddings SET speaker_id=? WHERE speaker_id=?", (survivor_id, loser_id))
        con.execute("DELETE FROM speakers WHERE id=?", (loser_id,))
con.commit()
print(f"Pass 2: {merged_clusters} clusters merged")

final_speakers  = con.execute("SELECT COUNT(*) FROM speakers").fetchone()[0]
final_labeled   = con.execute("SELECT COUNT(*) FROM speakers WHERE callsign IS NOT NULL").fetchone()[0]
final_unknown   = con.execute("SELECT COUNT(*) FROM speakers WHERE callsign IS NULL").fetchone()[0]
matched_labeled = con.execute("SELECT COUNT(*) FROM utterances u JOIN speakers s ON s.id=u.speaker_id WHERE s.callsign IS NOT NULL").fetchone()[0]

print(f"""
── Final state ──
  Total speakers:         {final_speakers}
  Labeled speakers:       {final_labeled}
  Remaining SPEAKER_??:   {final_unknown}
  Utterances → callsign:  {matched_labeled}

Backup at: {BACKUP}
Rollback:  python3 inode-dedup.py --rollback
""")
con.close()
