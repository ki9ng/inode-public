#!/usr/bin/env python3
import sys, os, subprocess, sqlite3, tempfile, numpy as np
from datetime import datetime
from pyannote.audio import Model, Inference
import whisper
from inode_config import load as load_cfg

cfg           = load_cfg(require_keys=["HF_TOKEN", "DB_PATH", "GSM_DIR"])
HF_TOKEN      = cfg["HF_TOKEN"]
DB_PATH       = cfg["DB_PATH"]
MDC_DECODER   = cfg["MDC_DECODER"]
THRESHOLD_KNOWN   = cfg["THRESHOLD_KNOWN"]
THRESHOLD_UNKNOWN = cfg["THRESHOLD_UNKNOWN"]
MAX_CONFIRMED     = cfg["MAX_CONFIRMED"]

# ── DB ───────────────────────────────────────────────────────────────────────

def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS speakers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        label TEXT,
        callsign TEXT,
        embedding BLOB,
        first_seen TEXT,
        last_seen TEXT,
        threshold REAL
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS utterances (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        speaker_id INTEGER,
        transcript TEXT,
        timestamp TEXT,
        gsm_path TEXT,
        confidence REAL,
        mdc_id TEXT,
        status TEXT DEFAULT 'done',
        embedding BLOB
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS speaker_embeddings (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        speaker_id   INTEGER NOT NULL,
        utterance_id INTEGER,
        embedding    BLOB NOT NULL,
        confidence   REAL,
        created_at   TEXT
    )""")
    con.execute("""CREATE INDEX IF NOT EXISTS idx_se_speaker
        ON speaker_embeddings(speaker_id)""")
    for sql in [
        "ALTER TABLE speakers ADD COLUMN threshold REAL",
        "ALTER TABLE utterances ADD COLUMN embedding BLOB",
        "ALTER TABLE utterances ADD COLUMN whisper_model TEXT",
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)",
    ]:
        try:
            con.execute(sql)
        except sqlite3.OperationalError:
            pass
    con.commit()
    return con

# ── Speaker matching ─────────────────────────────────────────────────────────

def cosine(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))

def get_or_create_speaker(con, embedding, create=True):
    speakers = con.execute(
        "SELECT id, label, callsign, embedding, threshold FROM speakers"
    ).fetchall()

    best_id, best_score, best_is_known, best_threshold = None, -1, False, None

    for spk in speakers:
        spk_id, label, callsign, centroid_blob, spk_threshold = spk
        confirmed = con.execute(
            "SELECT embedding FROM speaker_embeddings WHERE speaker_id=?",
            (spk_id,)
        ).fetchall()

        if confirmed:
            score = max(
                cosine(embedding, np.frombuffer(r[0], dtype=np.float32))
                for r in confirmed
            )
        elif centroid_blob:
            score = cosine(embedding, np.frombuffer(centroid_blob, dtype=np.float32))
        else:
            continue

        if score > best_score:
            best_score     = score
            best_id        = spk_id
            best_is_known  = bool(callsign)
            best_threshold = spk_threshold

    if best_threshold is not None:
        threshold = best_threshold
    else:
        threshold = THRESHOLD_KNOWN if best_is_known else THRESHOLD_UNKNOWN

    if best_score >= threshold:
        con.execute(
            "UPDATE speakers SET last_seen=? WHERE id=?",
            (datetime.utcnow().isoformat(), best_id)
        )
        return best_id

    if not create:
        return None

    label = f"SPEAKER_{con.execute('SELECT COUNT(*) FROM speakers').fetchone()[0]:02d}"
    now   = datetime.utcnow().isoformat()
    cur   = con.execute(
        "INSERT INTO speakers (label, callsign, embedding, first_seen, last_seen) VALUES (?,?,?,?,?)",
        (label, None, embedding.astype(np.float32).tobytes(), now, now)
    )
    con.commit()
    return cur.lastrowid

# ── MDC audio decode ─────────────────────────────────────────────────────────

def decode_mdc_from_audio(raw_path):
    try:
        result = subprocess.run(
            [MDC_DECODER, raw_path],
            capture_output=True, text=True, timeout=10
        )
        seen = set()
        ids  = []
        for line in result.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) == 4:
                uid = parts[3]
                if uid not in seen:
                    seen.add(uid)
                    ids.append(uid)
        return ids[0] if ids else None
    except FileNotFoundError:
        print(f"WARNING: mdc_decoder not found at {MDC_DECODER} — skipping MDC decode")
        return None
    except Exception as e:
        print(f"WARNING: MDC decode failed: {e}")
        return None

# ── Main ─────────────────────────────────────────────────────────────────────

gsm_path = sys.argv[1]
print(f"Processing: {gsm_path}")

tmp_wav = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
tmp_wav.close()
tmp_raw = tempfile.NamedTemporaryFile(suffix=".raw", delete=False)
tmp_raw.close()

subprocess.run(
    ["sox", "-t", "gsm", "-r", "8000", "-c", "1", gsm_path,
     "-t", "wav", "-r", "16000", "-e", "signed", "-b", "16", tmp_wav.name],
    check=True
)
subprocess.run(
    ["sox", "-t", "gsm", "-r", "8000", "-c", "1", gsm_path,
     "-t", "raw", "-r", "16000", "-e", "signed", "-b", "16", tmp_raw.name],
    check=True
)

try:
    con = init_db()

    known_callsigns = [
        r[0] for r in con.execute(
            "SELECT DISTINCT callsign FROM speakers WHERE callsign IS NOT NULL"
        ).fetchall()
    ]
    initial_prompt = (
        "Ham radio AllStar node amateur radio transmission. "
        + ("Known callsigns: " + " ".join(known_callsigns) + ". " if known_callsigns else "")
        + "Common words: over roger copy 73 QSL repeater node frequency radio."
    )

    mdc_id = decode_mdc_from_audio(tmp_raw.name)

    mdc_speaker_id = None
    if mdc_id:
        mdc_row = con.execute(
            "SELECT s.id FROM speakers s"
            " JOIN utterances u ON u.speaker_id = s.id"
            " WHERE u.mdc_id = ? AND s.callsign IS NOT NULL"
            " ORDER BY s.id ASC LIMIT 1",
            (mdc_id,)
        ).fetchone()
        if mdc_row:
            mdc_speaker_id = mdc_row[0]
            con.execute("UPDATE speakers SET last_seen=? WHERE id=?",
                        (datetime.utcnow().isoformat(), mdc_speaker_id))
            con.commit()

    model_p   = Model.from_pretrained("pyannote/wespeaker-voxceleb-resnet34-LM", use_auth_token=HF_TOKEN)
    inference = Inference(model_p, window="whole")
    embedding = inference(tmp_wav.name)

    speaker_id = mdc_speaker_id or get_or_create_speaker(con, embedding, create=False)

    gsm_base  = os.path.basename(gsm_path).replace(".gsm", "")
    timestamp = datetime.strptime(gsm_base, "%Y%m%d%H%M%S").isoformat()

    stub_name = "unknown"
    if speaker_id:
        row = con.execute("SELECT label, callsign FROM speakers WHERE id=?", (speaker_id,)).fetchone()
        stub_name = row[1] or row[0]

    con.execute(
        "INSERT OR IGNORE INTO utterances (speaker_id, transcript, timestamp, gsm_path, confidence, mdc_id, status) VALUES (?,?,?,?,?,?,?)",
        (speaker_id, None, timestamp, gsm_path, None, mdc_id, "transcribing")
    )
    con.commit()
    stub_id = con.execute(
        "SELECT id FROM utterances WHERE gsm_path=?", (gsm_path,)
    ).fetchone()[0]
    if speaker_id:
        con.execute("UPDATE utterances SET speaker_id=? WHERE id=?", (speaker_id, stub_id))
        con.commit()
    print(f"[{stub_name}] stub inserted (id={stub_id}), MDC:{mdc_id}, running Whisper…")

    model_setting = con.execute("SELECT value FROM settings WHERE key='whisper_model'").fetchone()
    whisper_model_name = model_setting[0] if model_setting else cfg["WHISPER_MODEL"]
    model_w = whisper.load_model(whisper_model_name)
    result  = model_w.transcribe(tmp_wav.name, initial_prompt=initial_prompt)
    transcript = result["text"].strip()

    hallucination_tells = ["common words", "frequency radio transmission", "roger copy 73 qsl"]
    if any(tell in transcript.lower() for tell in hallucination_tells):
        print("Hallucinated transcript detected, storing as no-speech")
        transcript = ""

    confidence = float(np.mean([s["avg_logprob"] for s in result["segments"]])) if result["segments"] else 0.0

    if transcript:
        if mdc_speaker_id:
            speaker_id = mdc_speaker_id
            con.execute(
                "UPDATE speakers SET embedding=?, last_seen=? WHERE id=?",
                (embedding.astype(np.float32).tobytes(), datetime.utcnow().isoformat(), mdc_speaker_id)
            )
            con.commit()
        else:
            speaker_id = get_or_create_speaker(con, embedding, create=True)
        row  = con.execute("SELECT label, callsign FROM speakers WHERE id=?", (speaker_id,)).fetchone()
        name = row[1] or row[0]
    else:
        speaker_id = mdc_speaker_id
        name = "no-speech"

    emb_blob = embedding.astype(np.float32).tobytes() if transcript else None
    con.execute(
        "UPDATE utterances SET speaker_id=?, transcript=?, confidence=?, mdc_id=?, status='done', embedding=?, whisper_model=? WHERE id=?",
        (speaker_id, transcript, confidence, mdc_id, emb_blob, whisper_model_name, stub_id)
    )
    con.commit()
    print(f"[{name}] (MDC:{mdc_id}) {transcript or '(no transcript)'}")

finally:
    os.unlink(tmp_wav.name)
    try:
        os.unlink(tmp_raw.name)
    except Exception:
        pass
