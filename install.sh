#!/bin/bash
# iNode Install Script
# Installs iNode on a processing server (Ubuntu 22.04+ / Debian 12+).
# Run as the user who will own the iNode services (not root).
#
# Usage:
#   ./install.sh              — full interactive install
#   ./install.sh --oracle     — also run Oracle ARM setup sidequest
#   ./install.sh --help       — show this help

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF_DEST="/etc/inode/inode.conf"
SERVICE_INFER="/etc/systemd/system/allstar-infer.service"
SERVICE_WEB="/etc/systemd/system/inode-web.service"
OVERRIDE_DIR="/etc/systemd/system/allstar-infer.service.d"

# ── Colours ──────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
info()    { echo -e "${CYAN}[iNode]${NC} $*"; }
success() { echo -e "${GREEN}[  OK  ]${NC} $*"; }
warn()    { echo -e "${YELLOW}[ WARN ]${NC} $*"; }
error()   { echo -e "${RED}[ERROR ]${NC} $*" >&2; }
die()     { error "$*"; exit 1; }

# ── Help ─────────────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--help" ]]; then
    cat <<EOF
iNode Install Script

Usage:
  ./install.sh              Full interactive install
  ./install.sh --oracle     Also run Oracle ARM setup sidequest
  ./install.sh --help       Show this help

What this script does:
  1. Installs system dependencies (apt)
  2. Builds and installs mdc_decoder binary
  3. Creates Python virtual environment and installs packages
  4. Prompts for all config values and writes /etc/inode/inode.conf
  5. Initialises the SQLite database
  6. Installs and enables systemd services
  7. (Optional) Runs oracle-setup.sh for Oracle ARM inference offload

EOF
    exit 0
fi

RUN_ORACLE=0
[[ "${1:-}" == "--oracle" ]] && RUN_ORACLE=1

# ── Root check ────────────────────────────────────────────────────────────────
INODE_USER="${USER}"
[[ "$EUID" -eq 0 ]] && die "Do not run as root. Run as the user who will own iNode services."

info "iNode installer — running as user: $INODE_USER"
echo ""

# ── Step 1: System dependencies ──────────────────────────────────────────────
info "Step 1/7 — Installing system dependencies..."
sudo apt-get update -qq
sudo apt-get install -y \
    python3-venv python3-pip \
    ffmpeg sox libsox-fmt-all \
    inotify-tools sqlite3 \
    nfs-common \
    gcc make git \
    2>&1 | grep -E "^(Get|Inst|Err|W:)" || true
success "System dependencies installed."

# ── Step 2: mdc_decoder binary ────────────────────────────────────────────────
info "Step 2/7 — Building mdc_decoder..."
if [ -x /usr/local/bin/mdc_decoder ]; then
    success "mdc_decoder already installed at /usr/local/bin/mdc_decoder — skipping."
else
    TMP_MDC=$(mktemp -d)
    git clone --quiet https://github.com/pabutusa/mdc-decoder.git "$TMP_MDC"
    make -C "$TMP_MDC" --quiet
    sudo cp "$TMP_MDC/mdc_decoder" /usr/local/bin/mdc_decoder
    sudo chmod +x /usr/local/bin/mdc_decoder
    rm -rf "$TMP_MDC"
    success "mdc_decoder installed to /usr/local/bin/mdc_decoder"
fi

# ── Step 3: Python virtual environment ───────────────────────────────────────
VENV_DEFAULT="/home/${INODE_USER}/allstar-env"
info "Step 3/7 — Python virtual environment..."
echo -n "  Venv path [${VENV_DEFAULT}]: "
read -r VENV_INPUT
VENV_PATH="${VENV_INPUT:-$VENV_DEFAULT}"

if [ -d "$VENV_PATH" ]; then
    warn "Venv already exists at $VENV_PATH — skipping creation."
else
    python3 -m venv "$VENV_PATH"
    success "Venv created at $VENV_PATH"
fi

info "  Installing Python packages (this may take a few minutes)..."
"$VENV_PATH/bin/pip" install --quiet --upgrade pip
"$VENV_PATH/bin/pip" install --quiet openai-whisper pyannote.audio flask numpy
success "Python packages installed."

# ── Step 4: Config ────────────────────────────────────────────────────────────
info "Step 4/7 — Configuration..."
echo ""
echo "  Fill in your iNode configuration."
echo "  Press Enter to accept the default shown in [brackets]."
echo ""

APP_DIR_DEFAULT="/home/${INODE_USER}"
DB_DEFAULT="/home/${INODE_USER}/allstar.db"
GSM_DEFAULT="/home/${INODE_USER}/allstar-audio/raw"
STATIC_DEFAULT="/home/${INODE_USER}/static"
PAUSE_DEFAULT="/home/${INODE_USER}/infer.pause"

prompt() {
    local label="$1" default="$2" varname="$3"
    echo -n "  $label [${default}]: "
    read -r input
    eval "$varname=\"${input:-$default}\""
}

prompt "App directory (where iNode files live)" "$APP_DIR_DEFAULT" APP_DIR
prompt "Database path"                           "$DB_DEFAULT"      DB_PATH
prompt "AllStar Pi IP"                           ""                 ASL_HOST
prompt "AllStar Pi SSH username"                 "$INODE_USER"      ASL_USER
prompt "AllStar node number"                     ""                 ASL_NODE
prompt "GSM audio directory (NFS mount point or local path)" "${GSM_DEFAULT}/${ASL_NODE}" GSM_DIR
prompt "HuggingFace token (https://huggingface.co/settings/tokens)" "" HF_TOKEN
prompt "Whisper model (tiny.en / small / medium.en)" "medium.en"    WHISPER_MODEL
prompt "Flask port"                              "5000"             FLASK_PORT
prompt "Static assets directory"                "$STATIC_DEFAULT"  STATIC_DIR

echo ""
echo -n "  Oracle ARM host (user@ip — leave blank to run inference locally): "
read -r ORACLE_HOST
ORACLE_KEY=""
if [ -n "$ORACLE_HOST" ]; then
    prompt "Oracle SSH key path" "/home/${INODE_USER}/.ssh/oracle_arm" ORACLE_KEY
fi

echo ""

# Validate required fields
[ -z "$ASL_HOST" ]   && die "AllStar Pi IP is required."
[ -z "$ASL_NODE" ]   && die "AllStar node number is required."
[ -z "$HF_TOKEN" ]   && die "HuggingFace token is required."

# Write config file
sudo mkdir -p /etc/inode
sudo tee "$CONF_DEST" > /dev/null <<EOF
# iNode Configuration — generated by install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)

INODE_USER=${INODE_USER}
VENV_PATH=${VENV_PATH}
APP_DIR=${APP_DIR}

DB_PATH=${DB_PATH}

ASL_HOST=${ASL_HOST}
ASL_USER=${ASL_USER}
ASL_NODE=${ASL_NODE}
GSM_DIR=${GSM_DIR}

HF_TOKEN=${HF_TOKEN}
WHISPER_MODEL=${WHISPER_MODEL}
MDC_DECODER=/usr/local/bin/mdc_decoder
THRESHOLD_KNOWN=0.70
THRESHOLD_UNKNOWN=0.85
MAX_CONFIRMED=10

ORACLE_HOST=${ORACLE_HOST}
ORACLE_KEY=${ORACLE_KEY}

FLASK_PORT=${FLASK_PORT}
PAUSE_FLAG=${PAUSE_DEFAULT}
STATIC_DIR=${STATIC_DIR}
EOF
sudo chmod 640 "$CONF_DEST"
sudo chown root:"$INODE_USER" "$CONF_DEST"
success "Config written to $CONF_DEST"

# ── Step 5: Directories and database ─────────────────────────────────────────
info "Step 5/7 — Directories and database..."

mkdir -p "$(dirname "$DB_PATH")"
mkdir -p "$GSM_DIR"
mkdir -p "$STATIC_DIR"
mkdir -p "$(dirname "$DB_PATH")/allstar-logs"

sqlite3 "$DB_PATH" "
CREATE TABLE IF NOT EXISTS speakers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    label      TEXT,
    callsign   TEXT,
    embedding  BLOB,
    first_seen TEXT,
    last_seen  TEXT,
    threshold  REAL
);
CREATE TABLE IF NOT EXISTS utterances (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    speaker_id    INTEGER,
    transcript    TEXT,
    timestamp     TEXT,
    gsm_path      TEXT,
    confidence    REAL,
    mdc_id        TEXT,
    status        TEXT DEFAULT 'done',
    embedding     BLOB,
    whisper_model TEXT
);
CREATE TABLE IF NOT EXISTS speaker_embeddings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    speaker_id   INTEGER NOT NULL,
    utterance_id INTEGER,
    embedding    BLOB NOT NULL,
    confidence   REAL,
    created_at   TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS idx_utterances_gsm ON utterances(gsm_path);
CREATE INDEX IF NOT EXISTS idx_se_speaker ON speaker_embeddings(speaker_id);
"
# Set default Whisper model in DB
sqlite3 "$DB_PATH" "INSERT OR REPLACE INTO settings VALUES ('whisper_model','${WHISPER_MODEL}');"

success "Database initialised at $DB_PATH"

# ── Step 6: Copy application files ───────────────────────────────────────────
info "Step 6/7 — Deploying application files to $APP_DIR..."

FILES=(
    inode-infer.py
    inode-flask.py
    inode-chat.html
    inode_config.py
    inode-config-env.sh
    inode-sync.py
    inode-reembed.py
    inode-dedup.py
    inode-backlog.sh
    inode-oracle-pull.py
    allstar-infer.sh
    allstar-convert.sh
)

for f in "${FILES[@]}"; do
    src="$SCRIPT_DIR/$f"
    if [ -f "$src" ]; then
        cp "$src" "$APP_DIR/$f"
        [[ "$f" == *.sh ]] && chmod +x "$APP_DIR/$f"
    else
        warn "Source file not found, skipping: $src"
    fi
done
success "Application files deployed."

# ── Step 7: systemd services ──────────────────────────────────────────────────
info "Step 7/7 — Installing systemd services..."

sudo tee "$SERVICE_INFER" > /dev/null <<EOF
[Unit]
Description=AllStar Inference — iNode
After=network.target

[Service]
User=${INODE_USER}
ExecStart=${APP_DIR}/allstar-infer.sh
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo tee "$SERVICE_WEB" > /dev/null <<EOF
[Unit]
Description=iNode — AllStar Chat Web Interface
After=network.target

[Service]
User=${INODE_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${VENV_PATH}/bin/python3 ${APP_DIR}/inode-flask.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Thread-count override for inference service
sudo mkdir -p "$OVERRIDE_DIR"
sudo tee "${OVERRIDE_DIR}/override.conf" > /dev/null <<EOF
[Service]
Environment="OMP_NUM_THREADS=4"
Environment="MKL_NUM_THREADS=4"
Restart=always
EOF

sudo systemctl daemon-reload
sudo systemctl enable allstar-infer.service inode-web.service
sudo systemctl start  allstar-infer.service inode-web.service

success "Services installed and started."

# ── HuggingFace model pre-download ───────────────────────────────────────────
echo ""
info "Pre-downloading PyAnnote model from HuggingFace (may take a minute)..."
"$VENV_PATH/bin/python3" - <<PYEOF
import os
os.environ["INODE_CONF"] = "$CONF_DEST"
from pyannote.audio import Model
try:
    Model.from_pretrained("pyannote/wespeaker-voxceleb-resnet34-LM", use_auth_token="$HF_TOKEN")
    print("Model downloaded successfully.")
except Exception as e:
    print(f"WARNING: Model pre-download failed: {e}")
    print("The model will download on first inference run.")
PYEOF

# ── Oracle sidequest ──────────────────────────────────────────────────────────
if [ "$RUN_ORACLE" -eq 1 ]; then
    echo ""
    info "── Oracle ARM Setup Sidequest ──────────────────────────────────────"
    ORACLE_SCRIPT="$SCRIPT_DIR/oracle-setup.sh"
    if [ -f "$ORACLE_SCRIPT" ]; then
        bash "$ORACLE_SCRIPT"
    else
        warn "oracle-setup.sh not found at $ORACLE_SCRIPT"
        warn "See ORACLE-SETUP.md for manual Oracle setup instructions."
    fi
fi

# ── Summary ───────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${GREEN}  iNode install complete!${NC}"
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo ""
echo "  Config:      $CONF_DEST"
echo "  Database:    $DB_PATH"
echo "  App files:   $APP_DIR"
echo "  Web UI:      http://$(hostname -I | awk '{print $1}'):${FLASK_PORT}"
echo ""
echo "  Service status:"
sudo systemctl status allstar-infer.service inode-web.service --no-pager -l | grep -E "(Active|●)" || true
echo ""
echo "  Next steps:"
echo "  1. Confirm Asterisk archivedir is set on your AllStar Pi (see INSTALL.md)"
echo "  2. Confirm NFS mount is working: ls $GSM_DIR"
echo "  3. Trigger a transmission and watch: sudo journalctl -u allstar-infer.service -f"
if [ -z "$ORACLE_HOST" ]; then
    echo "  4. To add Oracle ARM inference offload later, run: ./install.sh --oracle"
fi
echo ""
