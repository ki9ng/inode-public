#!/usr/bin/env python3
"""
inode-reembed.py — Re-runs PyAnnote on every utterance missing an embedding.
Never touches transcript/status/timestamp/confidence/mdc_id.
Only writes: utterances.embedding, utterances.speaker_id (match-only, no new speakers).
Idempotent — safe to interrupt and resume.
Usage: nice -n 19 python3 inode-reembed.py
Progress: tail -f /tmp/reembed-progress.log
"""
import sys, os, subprocess, sqlite3, tempfile, time, warnings
warnings.filterwarnings("ignore")
import numpy as np
from datetime import datetime
from pyannote.audio import Model, Inference
from inode_config import load as load_cfg

cfg      = load_cfg(require_keys=["HF_TOKEN", "DB_PATH"])
HF_TOKEN = cfg["HF_TOKEN"]
DB_PATH  = cfg["DB_PATH"]
LOG_PATH = "/tmp/reembed-progress.log"

THRESHOLD_KNOWN   = cfg["THRESHOLD_KNOWN"]
THRESHOLD_UNKNOWN = cfg["THRESHOLD_UNKNOWN"]


def log(msg):
    line = f"{datetime.utcnow().strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")


def cosine(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def find_speaker(con, embedding):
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
    return best_id if best_score >= threshold else None


open(LOG_PATH, "w").close()
log("Loading PyAnnote model...")
model_p   = Model.from_pretrained("pyannote/wespeaker-voxceleb-resnet34-LM", use_auth_token=HF_TOKEN)
inference = Inference(model_p, window="whole")
log("Model loaded.")

con   = sqlite3.connect(DB_PATH)
rows  = con.execute(
    "SELECT id, gsm_path FROM utterances "
    "WHERE embedding IS NULL AND status='done' "
    "AND transcript IS NOT NULL AND transcript != '' "
    "ORDER BY id ASC"
).fetchall()

total = len(rows)
log(f"{total} utterances to process")

done = errors = matched = 0
t0   = time.time()

for i, (utt_id, gsm_path) in enumerate(rows, 1):
    if not gsm_path or not os.path.exists(gsm_path):
        errors += 1
        log(f"[{i}/{total}] MISSING: {gsm_path}")
        continue

    tmp_wav = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp_wav.close()
    try:
        subprocess.run(
            ["sox", "-t", "gsm", "-r", "8000", "-c", "1", gsm_path,
             "-t", "wav", "-r", "16000", "-e", "signed", "-b", "16", tmp_wav.name],
            check=True, capture_output=True
        )
        embedding = inference(tmp_wav.name)
        emb_arr   = np.array(embedding, dtype=np.float32) if not isinstance(embedding, np.ndarray) else embedding.astype(np.float32)

        speaker_id = find_speaker(con, emb_arr)
        con.execute(
            "UPDATE utterances SET embedding=?, speaker_id=COALESCE(?,speaker_id) WHERE id=?",
            (emb_arr.tobytes(), speaker_id, utt_id)
        )
        if speaker_id:
            con.execute(
                "UPDATE speakers SET embedding=?, last_seen=? WHERE id=?",
                (emb_arr.tobytes(), datetime.utcnow().isoformat(), speaker_id)
            )
            matched += 1
        con.commit()
        done += 1

        elapsed = time.time() - t0
        rate    = elapsed / i
        eta     = int(rate * (total - i))
        log(f"[{i}/{total}] id={utt_id} speaker={'id:'+str(speaker_id) if speaker_id else 'unmatched'} ETA:{eta//60}m{eta%60}s")

    except Exception as e:
        errors += 1
        log(f"[{i}/{total}] ERROR id={utt_id}: {e}")
    finally:
        try:
            os.unlink(tmp_wav.name)
        except Exception:
            pass

con.close()
log(f"Finished — processed:{done}  matched:{matched}  errors:{errors}")
