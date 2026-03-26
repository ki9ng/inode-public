#!/usr/bin/env python3
"""
iNode — Flask Backend
Serves the chat UI and REST API.
Deploy: source $VENV_PATH/bin/activate && python3 inode-flask.py
"""
import os
import glob
import sqlite3
import subprocess
import numpy as np
from flask import Flask, request, jsonify, render_template_string, g, Response, abort, after_this_request
from datetime import datetime
from inode_config import load as load_cfg

cfg           = load_cfg(require_keys=["DB_PATH", "GSM_DIR", "ASL_HOST", "ASL_USER", "ASL_NODE"])
DB_PATH       = cfg["DB_PATH"]
GSM_DIR       = cfg["GSM_DIR"]
ASL_HOST      = cfg["ASL_HOST"]
ASL_USER      = cfg["ASL_USER"]
ASL_NODE      = cfg["ASL_NODE"]
PAUSE_FLAG    = cfg["PAUSE_FLAG"]
STATIC_DIR    = cfg["STATIC_DIR"]
FLASK_PORT    = cfg["FLASK_PORT"]
MAX_CONFIRMED = cfg["MAX_CONFIRMED"]
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inode-chat.html")

app = Flask(__name__, static_folder=STATIC_DIR)


# ── DB helpers ──────────────────────────────────────────────────────────────

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db:
        db.close()

def cosine(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


# ── Routes ──────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    with open(TEMPLATE_PATH, "r") as f:
        html = f.read()
    return render_template_string(html)


@app.route("/api/utterances")
def get_utterances():
    db     = get_db()
    after  = request.args.get("after",  type=int)
    before = request.args.get("before", type=int)

    BASE = """
        SELECT u.id, u.transcript, u.timestamp, u.confidence, u.gsm_path, u.mdc_id,
               u.status, u.whisper_model, s.id AS speaker_id, s.label, s.callsign
        FROM utterances u
        LEFT JOIN speakers s ON u.speaker_id = s.id
    """

    if after is not None:
        rows = db.execute(BASE + "WHERE u.id > ? ORDER BY u.timestamp ASC", (after,)).fetchall()
    elif before is not None:
        rows = db.execute(BASE + "WHERE u.id < ? ORDER BY u.timestamp DESC LIMIT 50", (before,)).fetchall()
        rows = list(reversed(rows))
    else:
        rows = db.execute(BASE + "ORDER BY u.timestamp DESC LIMIT 50").fetchall()
        rows = list(reversed(rows))

    return jsonify([{
        "id":            r["id"],
        "transcript":    r["transcript"],
        "timestamp":     r["timestamp"],
        "confidence":    r["confidence"],
        "gsm_path":      r["gsm_path"],
        "speaker_id":    r["speaker_id"],
        "label":         r["label"],
        "callsign":      r["callsign"],
        "mdc_id":        r["mdc_id"]        if "mdc_id"        in r.keys() else None,
        "status":        r["status"]        if "status"        in r.keys() else "done",
        "whisper_model": r["whisper_model"] if "whisper_model" in r.keys() else None,
    } for r in rows])


@app.route("/api/speakers/<int:speaker_id>/label", methods=["POST"])
def label_speaker(speaker_id):
    data     = request.get_json(force=True) or {}
    callsign = (data.get("callsign") or "").strip().upper()
    if not callsign:
        return jsonify({"error": "callsign required"}), 400

    db  = get_db()
    now = datetime.utcnow().isoformat()

    db.execute(
        "UPDATE speakers SET callsign = ?, label = ? WHERE id = ?",
        (callsign, callsign, speaker_id),
    )

    mdc_ids = db.execute(
        "SELECT DISTINCT mdc_id FROM utterances WHERE speaker_id = ? AND mdc_id IS NOT NULL",
        (speaker_id,)
    ).fetchall()
    for (mdc_id,) in mdc_ids:
        db.execute(
            """UPDATE speakers SET callsign = ?, label = ?
               WHERE id IN (
                   SELECT DISTINCT speaker_id FROM utterances
                   WHERE mdc_id = ? AND speaker_id != ?
               )""",
            (callsign, callsign, mdc_id, speaker_id)
        )
        db.execute(
            "UPDATE utterances SET speaker_id = ? WHERE mdc_id = ?",
            (speaker_id, mdc_id)
        )
    db.commit()

    emb_rows = db.execute("""
        SELECT id, embedding, confidence FROM utterances
        WHERE speaker_id = ?
          AND embedding IS NOT NULL
          AND transcript IS NOT NULL
          AND transcript != ''
        ORDER BY confidence DESC
        LIMIT ?
    """, (speaker_id, MAX_CONFIRMED)).fetchall()

    db.execute("DELETE FROM speaker_embeddings WHERE speaker_id=?", (speaker_id,))
    for utt_id, emb_blob, conf in emb_rows:
        db.execute(
            "INSERT INTO speaker_embeddings (speaker_id, utterance_id, embedding, confidence, created_at) VALUES (?,?,?,?,?)",
            (speaker_id, utt_id, emb_blob, conf, now)
        )

    if len(emb_rows) >= 3:
        embeddings = [np.frombuffer(r[1], dtype=np.float32) for r in emb_rows]
        scores = [
            cosine(embeddings[i], embeddings[j])
            for i in range(len(embeddings))
            for j in range(i + 1, len(embeddings))
        ]
        personal_threshold = max(0.60, min(scores) - 0.05)
        db.execute(
            "UPDATE speakers SET threshold=? WHERE id=?",
            (personal_threshold, speaker_id)
        )
    db.commit()

    all_matching = db.execute(
        "SELECT id, embedding FROM speakers WHERE callsign = ? ORDER BY id ASC",
        (callsign,)
    ).fetchall()

    merged_from = []
    if len(all_matching) > 1:
        survivor_id = all_matching[0]["id"]
        ghost_ids   = [r["id"] for r in all_matching if r["id"] != survivor_id]

        embeddings = [
            np.frombuffer(r["embedding"], dtype=np.float32)
            for r in all_matching if r["embedding"]
        ]
        if embeddings:
            centroid = np.mean(embeddings, axis=0).astype(np.float32)
            db.execute(
                "UPDATE speakers SET embedding = ? WHERE id = ?",
                (centroid.tobytes(), survivor_id)
            )

        for ghost_id in ghost_ids:
            db.execute("UPDATE utterances SET speaker_id = ? WHERE speaker_id = ?", (survivor_id, ghost_id))
            db.execute("DELETE FROM speakers WHERE id = ?", (ghost_id,))
            merged_from.append(ghost_id)
        db.commit()

        if merged_from:
            ghost_confirmed = db.execute("""
                SELECT utterance_id, embedding, confidence
                FROM speaker_embeddings
                WHERE speaker_id IN ({})
                ORDER BY confidence DESC
            """.format(",".join("?" * len(merged_from))), merged_from).fetchall()

            for utt_id, emb_blob, conf in ghost_confirmed:
                db.execute(
                    "INSERT INTO speaker_embeddings (speaker_id, utterance_id, embedding, confidence, created_at) VALUES (?,?,?,?,?)",
                    (survivor_id, utt_id, emb_blob, conf, now)
                )
            db.execute("""
                DELETE FROM speaker_embeddings
                WHERE speaker_id=? AND id NOT IN (
                    SELECT id FROM speaker_embeddings WHERE speaker_id=? ORDER BY confidence DESC LIMIT ?
                )
            """, (survivor_id, survivor_id, MAX_CONFIRMED))
            for ghost_id in merged_from:
                db.execute("DELETE FROM speaker_embeddings WHERE speaker_id=?", (ghost_id,))
            db.commit()

        speaker_id = survivor_id

    row = db.execute(
        "SELECT id, label, callsign, first_seen, last_seen FROM speakers WHERE id = ?",
        (speaker_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "speaker not found"}), 404

    return jsonify({"speaker": dict(row), "merged_from": merged_from})


@app.route("/api/utterances/<int:utterance_id>/label", methods=["POST"])
def label_utterance(utterance_id):
    data     = request.get_json(force=True) or {}
    callsign = (data.get("callsign") or "").strip().upper()
    if not callsign:
        return jsonify({"error": "callsign required"}), 400

    db  = get_db()
    now = datetime.utcnow().isoformat()

    utt = db.execute(
        "SELECT id, speaker_id, embedding, confidence, timestamp FROM utterances WHERE id = ?",
        (utterance_id,)
    ).fetchone()
    if not utt:
        return jsonify({"error": "utterance not found"}), 404

    if utt["speaker_id"]:
        return label_speaker(utt["speaker_id"])

    existing = db.execute(
        "SELECT id FROM speakers WHERE callsign = ? ORDER BY id ASC LIMIT 1",
        (callsign,)
    ).fetchone()

    if existing:
        speaker_id = existing["id"]
    else:
        ts = utt["timestamp"] or now
        db.execute(
            "INSERT INTO speakers (callsign, label, first_seen, last_seen) VALUES (?,?,?,?)",
            (callsign, callsign, ts, ts)
        )
        db.commit()
        speaker_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]

    db.execute("UPDATE utterances SET speaker_id = ? WHERE id = ?", (speaker_id, utterance_id))
    db.commit()
    return label_speaker(speaker_id)


@app.route("/api/speakers")
def list_speakers():
    db   = get_db()
    rows = db.execute(
        "SELECT id, label, callsign, first_seen, last_seen FROM speakers ORDER BY id"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/speakers/<int:speaker_id>/embeddings")
def speaker_embeddings(speaker_id):
    db = get_db()
    rows = db.execute("""
        SELECT se.id, se.utterance_id, se.confidence, se.created_at,
               u.timestamp, u.transcript
        FROM speaker_embeddings se
        LEFT JOIN utterances u ON se.utterance_id = u.id
        WHERE se.speaker_id = ?
        ORDER BY se.confidence DESC
    """, (speaker_id,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/queue")
def queue_count():
    db = get_db()
    transcribing = db.execute(
        "SELECT COUNT(*) FROM utterances WHERE status IN ('transcribing','processing')"
    ).fetchone()[0]
    return jsonify({"queued": transcribing, "total_gsm": transcribing})


@app.route("/api/audio/<path:filename>")
def serve_audio(filename):
    filename = os.path.basename(filename)
    if not filename.endswith(".gsm"):
        abort(400)
    gsm_path = os.path.join(GSM_DIR, filename)
    if not os.path.isfile(gsm_path):
        abort(404)

    import tempfile
    from flask import send_file

    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp.close()
    try:
        subprocess.run(
            ["sox", "-t", "gsm", "-r", "8000", "-c", "1", gsm_path,
             "-t", "wav", "-r", "16000", "-e", "signed", "-b", "16", tmp.name],
            check=True, stderr=subprocess.DEVNULL
        )
        file_size = os.path.getsize(tmp.name)

        @after_this_request
        def cleanup(response):
            try: os.unlink(tmp.name)
            except: pass
            return response

        response = send_file(tmp.name, mimetype="audio/wav", as_attachment=False)
        response.headers["Content-Length"] = file_size
        response.headers["Accept-Ranges"]  = "bytes"
        return response
    except Exception:
        try: os.unlink(tmp.name)
        except: pass
        abort(500)


@app.route("/api/stats")
def stats():
    import time

    def read_stat():
        with open("/proc/stat") as f:
            parts = f.readline().split()
        idle  = int(parts[4]) + int(parts[5])
        total = sum(int(x) for x in parts[1:])
        return idle, total

    idle1, total1 = read_stat()
    time.sleep(0.5)
    idle2, total2 = read_stat()
    delta_total = total2 - total1
    delta_idle  = idle2  - idle1
    pct = 0.0 if delta_total == 0 else max(0.0, min(100.0, round((1 - delta_idle / delta_total) * 100, 1)))
    return jsonify({"cpu_pct": pct})


@app.route("/api/utterances/transcribing")
def get_transcribing():
    db = get_db()
    rows = db.execute("""
        SELECT u.id, u.transcript, u.timestamp, u.confidence, u.gsm_path,
               u.mdc_id, u.status, s.id AS speaker_id, s.label, s.callsign
        FROM utterances u
        LEFT JOIN speakers s ON u.speaker_id = s.id
        WHERE u.status IN ('transcribing', 'processing')
    """).fetchall()
    return jsonify([{
        "id":         r["id"],
        "transcript": r["transcript"],
        "timestamp":  r["timestamp"],
        "confidence": r["confidence"],
        "gsm_path":   r["gsm_path"],
        "speaker_id": r["speaker_id"],
        "label":      r["label"],
        "callsign":   r["callsign"],
        "mdc_id":     r["mdc_id"] if "mdc_id" in r.keys() else None,
        "status":     r["status"],
    } for r in rows])


@app.route("/api/playback/<path:filename>", methods=["POST"])
def node_playback(filename):
    filename = os.path.basename(filename).replace(".gsm", "")
    gsm_path = os.path.join(GSM_DIR, filename)
    if not os.path.isfile(gsm_path + ".gsm"):
        abort(404)
    try:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             f"{ASL_USER}@{ASL_HOST}",
             f"sudo -n /usr/sbin/asterisk -rx 'rpt playback {ASL_NODE} {gsm_path}'"],
            check=True, stderr=subprocess.DEVNULL
        )
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/utterances/batch")
def batch_utterances():
    ids_param = request.args.get("ids", "")
    if not ids_param:
        return jsonify([])
    ids = [int(i) for i in ids_param.split(",") if i.strip().isdigit()]
    if not ids:
        return jsonify([])
    db = get_db()
    placeholders = ",".join("?" * len(ids))
    rows = db.execute(f"""
        SELECT u.id, u.transcript, u.timestamp, u.confidence, u.gsm_path,
               u.mdc_id, u.status, s.id AS speaker_id, s.label, s.callsign
        FROM utterances u
        LEFT JOIN speakers s ON u.speaker_id = s.id
        WHERE u.id IN ({placeholders})
    """, ids).fetchall()
    return jsonify([{
        "id":         r["id"],
        "transcript": r["transcript"],
        "timestamp":  r["timestamp"],
        "confidence": r["confidence"],
        "gsm_path":   r["gsm_path"],
        "speaker_id": r["speaker_id"],
        "label":      r["label"],
        "callsign":   r["callsign"],
        "mdc_id":     r["mdc_id"] if "mdc_id" in r.keys() else None,
        "status":     r["status"],
    } for r in rows])


@app.route("/api/search")
def search_utterances():
    q       = request.args.get("q",       "").strip()
    speaker = request.args.get("speaker", "").strip()
    mdc     = request.args.get("mdc",     "").strip()
    from_dt = request.args.get("from",    "").strip()
    to_dt   = request.args.get("to",      "").strip()

    try:
        limit = min(int(request.args.get("limit", 50)), 200)
    except ValueError:
        limit = 50

    if not any([q, speaker, mdc, from_dt, to_dt]):
        return jsonify({"error": "At least one search parameter is required"}), 400

    sql = """
        SELECT u.id, u.transcript, u.timestamp, u.confidence, u.gsm_path,
               u.mdc_id, u.status, s.id AS speaker_id, s.label, s.callsign
        FROM utterances u
        LEFT JOIN speakers s ON u.speaker_id = s.id
        WHERE u.status = 'done'
    """
    params = []
    if q:
        sql += " AND u.transcript LIKE ?"; params.append(f"%{q}%")
    if speaker:
        sql += " AND (s.callsign LIKE ? OR s.label LIKE ?)"; params.extend([f"%{speaker}%", f"%{speaker}%"])
    if mdc:
        sql += " AND u.mdc_id LIKE ?"; params.append(f"%{mdc}%")
    if from_dt:
        sql += " AND u.timestamp >= ?"; params.append(from_dt)
    if to_dt:
        to_bound = to_dt if "T" in to_dt else to_dt + "T23:59:59"
        sql += " AND u.timestamp <= ?"; params.append(to_bound)

    sql += " ORDER BY u.timestamp DESC LIMIT ?"; params.append(limit)
    db   = get_db()
    rows = db.execute(sql, params).fetchall()

    return jsonify({
        "results": [{
            "id":         r["id"],
            "transcript": r["transcript"],
            "timestamp":  r["timestamp"],
            "confidence": r["confidence"],
            "gsm_path":   r["gsm_path"],
            "mdc_id":     r["mdc_id"],
            "status":     r["status"],
            "speaker_id": r["speaker_id"],
            "label":      r["label"],
            "callsign":   r["callsign"],
        } for r in rows],
        "count":  len(rows),
        "query":  {"q": q, "speaker": speaker, "mdc": mdc, "from": from_dt, "to": to_dt},
    })


@app.route("/api/pause", methods=["GET"])
def get_pause():
    return jsonify({"paused": os.path.exists(PAUSE_FLAG)})

@app.route("/api/pause", methods=["POST"])
def set_pause():
    data   = request.get_json(force=True) or {}
    paused = bool(data.get("paused"))
    if paused:
        open(PAUSE_FLAG, "w").close()
    else:
        try:
            os.remove(PAUSE_FLAG)
        except FileNotFoundError:
            pass
    return jsonify({"paused": paused})


@app.route("/api/settings", methods=["GET"])
def get_settings():
    db = get_db()
    rows = db.execute("SELECT key, value FROM settings").fetchall()
    return jsonify({r["key"]: r["value"] for r in rows})

@app.route("/api/settings/<key>", methods=["POST"])
def set_setting(key):
    allowed = {"whisper_model"}
    if key not in allowed:
        return jsonify({"error": "unknown setting"}), 400
    data  = request.get_json(force=True) or {}
    value = (data.get("value") or "").strip()
    if not value:
        return jsonify({"error": "value required"}), 400
    if key == "whisper_model" and value not in ("tiny.en", "small", "medium.en"):
        return jsonify({"error": "invalid model"}), 400
    db = get_db()
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)", (key, value))
    db.commit()
    return jsonify({"key": key, "value": value})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=FLASK_PORT, debug=False)
