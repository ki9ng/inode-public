# ORACLE-SETUP.md — Spec for oracle-setup.sh

This document defines exactly what `oracle-setup.sh` should do.
It is intended to be handed to a separate context window to implement the script.

---

## Purpose

`oracle-setup.sh` is an optional sidequest script called by `install.sh --oracle`.
It configures an Oracle Cloud ARM instance as the inference offload server for iNode.
All heavy ML work (Whisper + PyAnnote) runs on Oracle Free Tier ARM, keeping the
OptiPlex free for the Flask server, NFS, and other services.

---

## How It Is Invoked

```bash
# Via install.sh:
./install.sh --oracle

# Standalone:
./oracle-setup.sh
```

When called from `install.sh`, the following environment variables are already exported:
- `INODE_USER` — local username
- `ORACLE_HOST` — `ubuntu@<ip>` 
- `ORACLE_KEY` — path to SSH private key (may not exist yet if new key)
- `CONF_DEST` — path to `/etc/inode/inode.conf` (already written)

---

## What the Script Must Do

### Phase 1 — SSH key setup (local)

1. Check if `$ORACLE_KEY` exists. If not, generate it:
   ```bash
   ssh-keygen -t ed25519 -f "$ORACLE_KEY" -N ""
   ```
2. Display the public key and prompt the user to add it to their Oracle instance:
   - Print the public key clearly
   - Print a direct link: `https://cloud.oracle.com/compute/instances`
   - Wait for the user to press Enter to continue
3. Test SSH connectivity:
   ```bash
   ssh -i "$ORACLE_KEY" -o ConnectTimeout=10 -o BatchMode=yes "$ORACLE_HOST" "echo ok"
   ```
   Retry up to 3 times with a 5-second pause. If all fail, print clear instructions and exit gracefully (not fatally — user can re-run).

### Phase 2 — Oracle instance setup (remote, via SSH)

All commands run over SSH using `ssh -i "$ORACLE_KEY" "$ORACLE_HOST"`.

4. Set timezone to UTC:
   ```bash
   sudo timedatectl set-timezone UTC
   ```

5. Install system dependencies:
   ```bash
   sudo apt-get update -qq
   sudo apt-get install -y python3-venv python3-pip ffmpeg sox libsox-fmt-all sqlite3 gcc make
   ```

6. Create backlog directory:
   ```bash
   mkdir -p ~/backlog
   ```

7. Create Python virtual environment at `~/tf-env`:
   ```bash
   python3 -m venv ~/tf-env
   ~/tf-env/bin/pip install --quiet --upgrade pip
   ~/tf-env/bin/pip install --quiet openai-whisper pyannote.audio numpy
   ```
   Note: This takes several minutes. Print progress messages.

8. Initialise SQLite DB at `~/allstar.db` (same schema as OptiPlex):
   ```sql
   CREATE TABLE IF NOT EXISTS speakers (
       id INTEGER PRIMARY KEY AUTOINCREMENT,
       label TEXT, callsign TEXT, embedding BLOB,
       first_seen TEXT, last_seen TEXT, threshold REAL
   );
   CREATE TABLE IF NOT EXISTS utterances (
       id INTEGER PRIMARY KEY AUTOINCREMENT,
       speaker_id INTEGER, transcript TEXT, timestamp TEXT,
       gsm_path TEXT, confidence REAL, mdc_id TEXT,
       status TEXT DEFAULT 'done', embedding BLOB, whisper_model TEXT
   );
   CREATE TABLE IF NOT EXISTS speaker_embeddings (
       id INTEGER PRIMARY KEY AUTOINCREMENT,
       speaker_id INTEGER NOT NULL, utterance_id INTEGER,
       embedding BLOB NOT NULL, confidence REAL, created_at TEXT
   );
   CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
   CREATE UNIQUE INDEX IF NOT EXISTS idx_utterances_gsm ON utterances(gsm_path);
   ```

9. Upload `inode-infer.py` and `inode_config.py` to Oracle `~/`:
   ```bash
   scp -i "$ORACLE_KEY" "$SCRIPT_DIR/inode-infer.py" "$ORACLE_HOST:~/inode-infer.py"
   scp -i "$ORACLE_KEY" "$SCRIPT_DIR/inode_config.py" "$ORACLE_HOST:~/inode_config.py"
   ```

10. Write a minimal `inode.conf` on Oracle at `~/.config/inode/inode.conf`:
    ```ini
    HF_TOKEN=<from local inode.conf>
    DB_PATH=/home/ubuntu/allstar.db
    MDC_DECODER=/usr/local/bin/mdc_decoder
    WHISPER_MODEL=medium.en
    THRESHOLD_KNOWN=0.70
    THRESHOLD_UNKNOWN=0.85
    MAX_CONFIRMED=10
    GSM_DIR=/home/ubuntu/backlog
    ```
    The HF_TOKEN should be read from the local `/etc/inode/inode.conf`.

11. Build and install `mdc_decoder` on Oracle:
    ```bash
    git clone https://github.com/pabutusa/mdc-decoder.git /tmp/mdc-decoder
    make -C /tmp/mdc-decoder
    sudo cp /tmp/mdc-decoder/mdc_decoder /usr/local/bin/mdc_decoder
    sudo chmod +x /usr/local/bin/mdc_decoder
    rm -rf /tmp/mdc-decoder
    ```

12. Pre-download the PyAnnote model (this is the slow step — ~2GB):
    ```bash
    ~/tf-env/bin/python3 -c "
    from pyannote.audio import Model
    Model.from_pretrained('pyannote/wespeaker-voxceleb-resnet34-LM', use_auth_token='<HF_TOKEN>')
    print('Model ready.')
    "
    ```
    Print a clear message that this will take several minutes.

### Phase 3 — Verify

13. Run a smoke test on Oracle:
    ```bash
    ssh -i "$ORACLE_KEY" "$ORACLE_HOST" "
        source ~/tf-env/bin/activate
        python3 -c 'import whisper, pyannote.audio; print(\"imports ok\")'
    "
    ```

14. Update local `/etc/inode/inode.conf` with the Oracle values if not already set
    (only if ORACLE_HOST and ORACLE_KEY were collected during this run and weren't already in conf).

15. Print a final summary:
    - Oracle host
    - SSH key path
    - Model status
    - How to test: `ssh -i $ORACLE_KEY $ORACLE_HOST "ls ~/backlog/"`
    - Note that allstar-infer.service will now automatically offload to Oracle

---

## Error Handling Requirements

- Every SSH/SCP step must check exit code and print a clear failure message
- Script must never leave the user confused — every failure should say what to check
- Script should be **idempotent** — safe to run again if it fails partway through
- Long-running steps (pip install, model download) must print a "this will take a few minutes" message before starting
- The script should NOT use `set -e` blindly — handle failures per-step so one failure doesn't silently abort later unrelated steps

---

## Style Requirements

- Use the same colour helper functions as `install.sh`:
  ```bash
  RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
  info()    { echo -e "${CYAN}[Oracle]${NC} $*"; }
  success() { echo -e "${GREEN}[  OK  ]${NC} $*"; }
  warn()    { echo -e "${YELLOW}[ WARN ]${NC} $*"; }
  error()   { echo -e "${RED}[ERROR ]${NC} $*" >&2; }
  ```
- Progress messages at every step — the user should never stare at a blank terminal
- Use `set -uo pipefail` (not `set -e`) so individual failures are caught but handled gracefully

---

## Files Produced

After `oracle-setup.sh` runs successfully:

| Location | Description |
|----------|-------------|
| `~/.ssh/oracle_arm` (local) | SSH key for Oracle access |
| `ubuntu@<oracle>:~/tf-env` | Python venv with whisper + pyannote |
| `ubuntu@<oracle>:~/allstar.db` | SQLite DB (same schema as OptiPlex) |
| `ubuntu@<oracle>:~/backlog/` | Drop zone for incoming GSM files |
| `ubuntu@<oracle>:~/inode-infer.py` | Inference script |
| `ubuntu@<oracle>:~/inode_config.py` | Config loader |
| `ubuntu@<oracle>:~/.config/inode/inode.conf` | Oracle-side config |
| `ubuntu@<oracle>:/usr/local/bin/mdc_decoder` | MDC decoder binary |

---

## Testing the Setup

After the script completes, the operator can verify Oracle is working by:

```bash
# Copy a test GSM to Oracle backlog
scp -i ~/.ssh/oracle_arm /path/to/test.gsm ubuntu@<oracle>:~/backlog/

# Run inference manually
ssh -i ~/.ssh/oracle_arm ubuntu@<oracle> \
  ". ~/tf-env/bin/activate && python3 ~/inode-infer.py ~/backlog/test.gsm"

# Check DB for result
ssh -i ~/.ssh/oracle_arm ubuntu@<oracle> \
  "sqlite3 ~/allstar.db 'SELECT transcript FROM utterances ORDER BY id DESC LIMIT 1;'"
```
