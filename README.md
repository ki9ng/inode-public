# iNode

SMS-style AllStar chat with live speech-to-text, speaker identification, and MDC1200 decoding.

Transmissions on your AllStar node are transcribed automatically and appear as chat bubbles in a web interface — labeled by callsign once identified. MDC1200 PTT IDs are decoded directly from audio and used to identify speakers without voice matching.

---

## Quick Install

```bash
git clone https://github.com/ki9ng/inode.git
cd inode
cp inode.conf /etc/inode/inode.conf   # then edit with your values
./install.sh
```

To also set up Oracle ARM inference offload:

```bash
./install.sh --oracle
```

See [INSTALL.md](INSTALL.md) for the full step-by-step guide including AllStar Pi and NFS setup.

---

## How It Works

1. Asterisk archives every transmission as a GSM file via `archivedir` in `rpt.conf`
2. `allstar-infer.sh` watches the archive directory with `inotifywait`
3. Each GSM is uploaded to an Oracle ARM server for inference (falls back to local if unavailable)
4. `inode-infer.py` runs on the inference host:
   - Converts GSM → WAV (Whisper) and GSM → raw PCM (MDC decoder)
   - Decodes MDC1200 unit IDs directly from the raw audio
   - Extracts a speaker voice embedding via PyAnnote
   - Transcribes speech with OpenAI Whisper
   - Matches the embedding against known speakers; creates a new speaker if no match
   - MDC identification takes priority over voice matching when a unit ID is present
5. Results sync back to the local SQLite DB via `inode-sync.py`
6. `inode-flask.py` serves the chat UI and REST API on port 5000
7. The frontend polls for new utterances and updates in real time — no page reload needed

---

## Architecture

```
AllStar Pi (ASL3)
  └── Asterisk archivedir → /path/to/allstar-audio/raw/<node>/*.gsm
        │
        └── NFS mount → Processing server (OptiPlex)
              │
              ├── allstar-infer.sh  (inotifywait loop)
              │     ├── SCP GSM → Oracle ARM server
              │     ├── SSH: run inode-infer.py on Oracle
              │     ├── SSH: pull result JSON back
              │     ├── inode-sync.py  (write result to local DB)
              │     └── fallback: run inode-infer.py locally
              │
              ├── inode-flask.py  (Flask, port 5000)
              └── allstar.db  (SQLite)
```

Oracle ARM is optional. Without it, inference runs on the processing server directly.

---

## Requirements

### AllStar Pi
- ASL3 with a radio interface (SimpleUSB or equivalent)
- `deemphasis = no` in `simpleusb.conf` for MDC1200 decoding
- NFS server for audio and log sharing

### Processing Server
- Ubuntu 22.04+ or Debian 12+, x86_64 or aarch64
- 4GB RAM minimum, 8GB+ recommended for local inference
- Python 3.10+
- `sox`, `ffmpeg`, `inotify-tools`, `sqlite3`, `nfs-common`
- Python packages: `openai-whisper`, `pyannote.audio`, `flask`, `numpy`
- [mdc_decoder](https://github.com/pabutusa/mdc-decoder) binary at `/usr/local/bin/mdc_decoder`

### Oracle ARM (optional inference offload)
- Oracle Cloud Free Tier ARM instance (Ubuntu 22.04)
- 16GB RAM recommended (Whisper medium.en + PyAnnote)
- SSH key access from processing server
- See `ORACLE-SETUP.md` or run `./install.sh --oracle`

### HuggingFace
- Free account at [huggingface.co](https://huggingface.co)
- Accept the license for [pyannote/wespeaker-voxceleb-resnet34-LM](https://huggingface.co/pyannote/wespeaker-voxceleb-resnet34-LM)
- Generate an access token at huggingface.co/settings/tokens

---

## Configuration

All configuration lives in a single file. The install script writes it for you, or you can copy and edit manually:

```bash
sudo mkdir -p /etc/inode
sudo cp inode.conf /etc/inode/inode.conf
sudo nano /etc/inode/inode.conf
```

Key settings:

```ini
ASL_HOST=192.168.1.x        # AllStar Pi LAN IP
ASL_NODE=604010              # Your node number
GSM_DIR=/path/to/audio/raw/<node>
HF_TOKEN=hf_...              # HuggingFace token
ORACLE_HOST=ubuntu@x.x.x.x  # Leave blank for local-only inference
WHISPER_MODEL=medium.en      # tiny.en | small | medium.en
```

Config is searched in order:
1. `$INODE_CONF` environment variable
2. `/etc/inode/inode.conf`
3. `~/.config/inode/inode.conf`
4. `./inode.conf` (same directory as the scripts)

---

## Files

| File | Purpose |
|------|---------|
| `install.sh` | Interactive installer |
| `inode.conf` | Configuration template |
| `inode_config.py` | Python config loader (imported by all `.py` scripts) |
| `inode-config-env.sh` | Bash config loader (sourced by all `.sh` scripts) |
| `inode-infer.py` | Core inference — MDC decode, PyAnnote, Whisper, speaker matching |
| `inode-flask.py` | Flask backend — REST API, audio serving, search, settings |
| `inode-chat.html` | Chat UI — SMS-style bubbles, speaker labeling, audio playback, search |
| `allstar-infer.sh` | inotifywait watcher — Oracle offload, local fallback, startup sweep |
| `inode-sync.py` | Syncs inference results from Oracle back to local DB |
| `inode-reembed.py` | Re-runs PyAnnote on existing utterances to rebuild missing embeddings |
| `inode-dedup.py` | Speaker deduplication and merge utility |
| `inode-backlog.sh` | Processes a backlog of stuck/unprocessed GSM files |
| `inode-oracle-pull.py` | Pulls embeddings from Oracle DB over SSH |
| `allstar-convert.sh` | Batch GSM → WAV conversion |
| `ORACLE-SETUP.md` | Spec / instructions for Oracle ARM setup |

---

## Speaker Identification

### Voice matching
PyAnnote extracts a 256-dimensional embedding per transmission. New transmissions are compared against stored embeddings using cosine similarity:

- **THRESHOLD_KNOWN (0.70)** — for labeled speakers. Lower = stickier once identified.
- **THRESHOLD_UNKNOWN (0.85)** — for unlabeled speakers. Higher = stricter to avoid false merges.

Once labeled, up to 10 high-confidence embeddings are stored per speaker for multi-vector matching. A per-speaker threshold is auto-tuned from embedding variance.

### MDC1200 identification
When a radio transmits an MDC1200 PTT ID, it is decoded from raw PCM and takes priority over voice matching. Labeling any utterance with an MDC ID automatically propagates the callsign to all utterances sharing that ID — past and future.

### Speaker labeling
Click any bubble in the UI and enter a callsign to label a speaker. This:
- Updates all existing bubbles for that speaker instantly
- Stores confirmed embeddings for better future matching
- Auto-tunes the speaker's similarity threshold
- Merges any duplicate speaker rows sharing the same callsign

---

## API

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | Chat UI |
| `GET` | `/api/utterances` | List utterances (`?after=`, `?before=` for pagination) |
| `GET` | `/api/utterances/transcribing` | In-progress transcriptions |
| `GET` | `/api/utterances/batch?ids=1,2,3` | Fetch specific utterances |
| `GET` | `/api/speakers` | List all speakers |
| `POST` | `/api/speakers/<id>/label` | Label a speaker `{"callsign":"W9XYZ"}` |
| `POST` | `/api/utterances/<id>/label` | Label via utterance |
| `GET` | `/api/audio/<filename>` | Serve GSM as WAV |
| `POST` | `/api/playback/<filename>` | Retransmit audio to connected nodes |
| `GET` | `/api/search` | Search transcripts, callsigns, MDC IDs, date range |
| `GET` | `/api/stats` | CPU utilization |
| `GET/POST` | `/api/pause` | Pause/resume inference |
| `GET/POST` | `/api/settings/<key>` | Get/set runtime settings (e.g. `whisper_model`) |

---

## Tuning

### Whisper model
Change via the UI settings panel or API:
```bash
curl -X POST http://localhost:5000/api/settings/whisper_model \
     -H "Content-Type: application/json" \
     -d '{"value":"tiny.en"}'
```

| Model | Speed | RAM | Notes |
|-------|-------|-----|-------|
| `tiny.en` | Fastest | ~400MB | Recommended — excellent on voice |
| `small` | Moderate | ~1GB | Better accuracy |
| `medium.en` | Slow | ~3GB | Best accuracy |

### Similarity thresholds
Edit `THRESHOLD_KNOWN` and `THRESHOLD_UNKNOWN` in `inode.conf`. Per-speaker thresholds are auto-tuned after labeling and override the global values.

---

## Troubleshooting

**No utterances appearing**
- Check NFS mount is working: `ls $GSM_DIR`
- Check `archivedir` is set in the correct node stanza in `/etc/asterisk/rpt.conf`
- Check inference service: `sudo journalctl -u allstar-infer.service -f`

**Utterances stuck at "Transcribing..."**
- Oracle SSH may be failing — check service logs
- Reset stale stubs: `sqlite3 $DB_PATH "UPDATE utterances SET status='transcribing' WHERE status='processing';"`

**MDC not decoding**
- Confirm `deemphasis = no` in `simpleusb.conf` for the radio node stanza
- Full Asterisk restart required: `sudo systemctl restart asterisk`
- Confirm `mdclog` is in the correct node stanza (the one with `rxchannel = SimpleUSB/...`)

**Duplicate speakers for the same person**
- Label both with the same callsign — the system merges them automatically

---

## Notes

- Timestamps are stored in UTC. The UI converts to local time in the browser.
- GSM files are the permanent archive and are never deleted by iNode.
- Speaker embeddings are 256-dimensional float32 vectors stored as BLOBs in SQLite.
- Inference can be paused via the UI without stopping the service — queued files are processed on resume.
