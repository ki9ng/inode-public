# iNode — Installation Guide

Full setup from scratch. Three machines are involved:

| Machine | Role |
|---------|------|
| **AllStar Pi** | ASL3 node — archives GSM audio, NFS server |
| **Processing server** | Runs Flask, inotifywait loop, SQLite DB, NFS client |
| **Oracle ARM** *(optional)* | Runs Whisper + PyAnnote inference offload |

---

## Option A — Automated Install (recommended)

After completing Part 1 (AllStar Pi) and Part 2.1–2.4 (NFS mount), run on the processing server:

```bash
git clone https://github.com/ki9ng/inode.git
cd inode
./install.sh
```

The script handles dependencies, mdc_decoder build, Python venv, config prompts, DB init, and systemd services. To also set up Oracle ARM at the same time:

```bash
./install.sh --oracle
```

Skip to **Part 5 — Verify** after the script completes.

---

## Option B — Manual Install

---

## Part 1 — AllStar Pi Setup

### 1.1 — MDC1200 decoding

MDC1200 requires `deemphasis = no` in the SimpleUSB config for the radio node stanza. Edit `/etc/asterisk/simpleusb.conf`:

```ini
[your_radio_stanza]
deemphasis = no
```

Add `mdclog` to the radio node stanza in `/etc/asterisk/rpt.conf`:

```ini
[RADIO_NODE](node-main)
mdclog = /home/ALLSTAR_USER/allstar-logs/mdc1200.log
```

A **full Asterisk restart** is required — `rpt restart` is not sufficient:

```bash
sudo systemctl restart asterisk
```

### 1.2 — Create directories

```bash
mkdir -p /home/ALLSTAR_USER/allstar-audio/raw
mkdir -p /home/ALLSTAR_USER/allstar-logs
sudo chown -R ALLSTAR_USER:ALLSTAR_USER /home/ALLSTAR_USER/allstar-audio /home/ALLSTAR_USER/allstar-logs
chmod -R 777 /home/ALLSTAR_USER/allstar-audio/raw
chmod 777 /home/ALLSTAR_USER/allstar-logs
```

### 1.3 — Configure Asterisk audio archiving

Edit `/etc/asterisk/rpt.conf`, find the primary node stanza `[ALLSTAR_NODE]` and add:

```ini
archivedir = /home/ALLSTAR_USER/allstar-audio/raw
```

Restart Asterisk and verify GSM files appear after a transmission:

```bash
sudo systemctl restart asterisk
ls /home/ALLSTAR_USER/allstar-audio/raw/ALLSTAR_NODE/
```

### 1.4 — NFS exports

```bash
sudo apt install -y nfs-kernel-server

echo '/home/ALLSTAR_USER/allstar-audio/raw  PROCESSING_IP(rw,sync,no_subtree_check,all_squash,anonuid=1000,anongid=1000)' | sudo tee -a /etc/exports
echo '/home/ALLSTAR_USER/allstar-logs       PROCESSING_IP(rw,sync,no_subtree_check,all_squash,anonuid=1000,anongid=1000)' | sudo tee -a /etc/exports

sudo exportfs -ra
sudo systemctl enable --now nfs-kernel-server
```

> Verify `anonuid=1000,anongid=1000` matches your processing server user's UID/GID: `id YOUR_USER`

### 1.5 — Set timezone to UTC

```bash
sudo timedatectl set-timezone UTC
```

---

## Part 2 — Processing Server Setup

### 2.1 — Set timezone to UTC

```bash
sudo timedatectl set-timezone UTC
```

### 2.2 — System dependencies

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip ffmpeg sox libsox-fmt-all \
                    inotify-tools sqlite3 nfs-common gcc make git
```

### 2.3 — mdc_decoder binary

```bash
git clone https://github.com/pabutusa/mdc-decoder.git /tmp/mdc-decoder
make -C /tmp/mdc-decoder
sudo cp /tmp/mdc-decoder/mdc_decoder /usr/local/bin/mdc_decoder
sudo chmod +x /usr/local/bin/mdc_decoder
rm -rf /tmp/mdc-decoder
```

### 2.4 — Mount NFS shares from Pi

```bash
mkdir -p /home/USER/allstar-audio/raw
mkdir -p /home/USER/allstar-logs

sudo mount -t nfs -o vers=3 ALLSTAR_IP:/home/ALLSTAR_USER/allstar-audio/raw /home/USER/allstar-audio/raw
sudo mount -t nfs -o vers=3 ALLSTAR_IP:/home/ALLSTAR_USER/allstar-logs /home/USER/allstar-logs

ls /home/USER/allstar-audio/raw/
```

Add to `/etc/fstab` for persistence:

```
ALLSTAR_IP:/home/ALLSTAR_USER/allstar-audio/raw  /home/USER/allstar-audio/raw  nfs  vers=3,defaults,_netdev,auto  0  0
ALLSTAR_IP:/home/ALLSTAR_USER/allstar-logs        /home/USER/allstar-logs        nfs  vers=3,defaults,_netdev,auto  0  0
```

### 2.5 — Python virtual environment

```bash
python3 -m venv /home/USER/allstar-env
source /home/USER/allstar-env/bin/activate
pip install openai-whisper pyannote.audio flask numpy
```

### 2.6 — HuggingFace model access

1. Create a free account at [huggingface.co](https://huggingface.co)
2. Accept the license at [pyannote/wespeaker-voxceleb-resnet34-LM](https://huggingface.co/pyannote/wespeaker-voxceleb-resnet34-LM)
3. Generate an access token at huggingface.co/settings/tokens

### 2.7 — Configuration file

```bash
sudo mkdir -p /etc/inode
sudo cp inode.conf /etc/inode/inode.conf
sudo nano /etc/inode/inode.conf
```

Fill in all values. Minimum required:

```ini
INODE_USER=your_username
VENV_PATH=/home/your_username/allstar-env
APP_DIR=/home/your_username
DB_PATH=/home/your_username/allstar.db
ASL_HOST=192.168.x.x
ASL_USER=your_allstar_username
ASL_NODE=your_node_number
GSM_DIR=/home/your_username/allstar-audio/raw/your_node_number
HF_TOKEN=hf_...
```

Set permissions so only the iNode user can read the token:

```bash
sudo chown root:YOUR_USER /etc/inode/inode.conf
sudo chmod 640 /etc/inode/inode.conf
```

### 2.8 — Initialise the database

```bash
sqlite3 /home/USER/allstar.db "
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
CREATE INDEX IF NOT EXISTS idx_se_speaker ON speaker_embeddings(speaker_id);
"
```

### 2.9 — Deploy application files

```bash
# Clone or copy iNode files to your APP_DIR (e.g. /home/USER/)
cp inode-infer.py inode-flask.py inode-chat.html inode_config.py /home/USER/
cp inode-config-env.sh allstar-infer.sh inode-sync.py /home/USER/
cp inode-reembed.py inode-dedup.py inode-backlog.sh inode-oracle-pull.py allstar-convert.sh /home/USER/
chmod +x /home/USER/allstar-infer.sh /home/USER/inode-backlog.sh /home/USER/allstar-convert.sh /home/USER/inode-config-env.sh
mkdir -p /home/USER/static
```

---

## Part 3 — Oracle ARM Setup (optional)

Run the automated sidequest:

```bash
./install.sh --oracle
```

Or follow `ORACLE-SETUP.md` for the manual steps. If you skip this, inference runs locally on the processing server.

---

## Part 4 — systemd Services

### 4.1 — Inference service

```bash
sudo tee /etc/systemd/system/allstar-infer.service << EOF
[Unit]
Description=AllStar Inference — iNode
After=network.target

[Service]
User=YOUR_USER
ExecStart=/home/YOUR_USER/allstar-infer.sh
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
```

Optional thread-count override (recommended for shared machines):

```bash
sudo mkdir -p /etc/systemd/system/allstar-infer.service.d
sudo tee /etc/systemd/system/allstar-infer.service.d/override.conf << EOF
[Service]
Environment="OMP_NUM_THREADS=4"
Environment="MKL_NUM_THREADS=4"
Restart=always
EOF
```

### 4.2 — Web service

```bash
sudo tee /etc/systemd/system/inode-web.service << EOF
[Unit]
Description=iNode — AllStar Chat Web Interface
After=network.target

[Service]
User=YOUR_USER
WorkingDirectory=/home/YOUR_USER
ExecStart=/home/YOUR_USER/allstar-env/bin/python3 /home/YOUR_USER/inode-flask.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
```

### 4.3 — Enable and start

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now allstar-infer.service inode-web.service
sudo systemctl status allstar-infer.service inode-web.service
```

### 4.4 — Sudoers for playback (optional)

The retransmit feature requires passwordless sudo for the Asterisk CLI on the AllStar Pi. On the Pi:

```bash
echo 'ALLSTAR_USER ALL=(ALL) NOPASSWD: /usr/sbin/asterisk' | sudo tee /etc/sudoers.d/inode-playback
```

---

## Part 5 — Verify

```bash
# Inference is watching
sudo journalctl -u allstar-infer.service -f

# Web API is responding
curl http://localhost:5000/api/utterances

# DB looks good
sqlite3 /home/USER/allstar.db ".tables"

# NFS is mounted
ls /home/USER/allstar-audio/raw/YOUR_NODE/
```

Open `http://YOUR_SERVER_IP:5000` in a browser. Trigger a transmission on your node — a "Transcribing..." bubble should appear within seconds. The completed transcript follows in 30–90 seconds depending on the Whisper model and whether Oracle inference is used.

---

## Troubleshooting

**No GSM files in the audio directory**
- Check `archivedir` is set in the correct `[ALLSTAR_NODE]` stanza in `rpt.conf`
- Verify NFS: `sudo exportfs -v` on the Pi, `mount | grep nfs` on the processing server

**Utterances stuck at "Transcribing..."**
- Check logs: `sudo journalctl -u allstar-infer.service -n 50`
- Reset stale stubs: `sqlite3 $DB_PATH "UPDATE utterances SET status='transcribing' WHERE status='processing';"`
- Run backlog manually: `./inode-backlog.sh`

**MDC not decoding**
- `deemphasis = no` in `simpleusb.conf` for the radio node — full Asterisk restart required
- Verify `mdclog` is in the correct node stanza
- Test binary: `echo | mdc_decoder /dev/stdin` (should print usage)

**Permission denied on NFS**
- Check `anonuid`/`anongid` in `/etc/exports` match processing server user UID/GID: `id YOUR_USER`

**Web interface shows Reconnecting**
- `sudo systemctl status inode-web.service`
- `sudo journalctl -u inode-web.service -n 50`
