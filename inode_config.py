#!/usr/bin/env python3
"""
inode_config.py — shared config loader for all iNode Python scripts.

Reads inode.conf from the first location found:
  1. Path in INODE_CONF environment variable
  2. /etc/inode/inode.conf
  3. ~/.config/inode/inode.conf
  4. <directory of this file>/inode.conf

All scripts import this module and access values via cfg["KEY"].
"""
import os
import sys

_SEARCH_PATHS = [
    os.environ.get("INODE_CONF", ""),
    "/etc/inode/inode.conf",
    os.path.expanduser("~/.config/inode/inode.conf"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "inode.conf"),
]

_DEFAULTS = {
    "WHISPER_MODEL":      "medium.en",
    "MDC_DECODER":        "/usr/local/bin/mdc_decoder",
    "THRESHOLD_KNOWN":    "0.70",
    "THRESHOLD_UNKNOWN":  "0.85",
    "MAX_CONFIRMED":      "10",
    "FLASK_PORT":         "5000",
    "ORACLE_HOST":        "",
    "ORACLE_KEY":         os.path.expanduser("~/.ssh/oracle_arm"),
    "PAUSE_FLAG":         os.path.expanduser("~/infer.pause"),
    "STATIC_DIR":         os.path.expanduser("~/static"),
}


def load(require_keys=None):
    """Load and return config as a dict. Raises SystemExit if required keys are missing."""
    cfg = dict(_DEFAULTS)

    conf_path = None
    for p in _SEARCH_PATHS:
        if p and os.path.isfile(p):
            conf_path = p
            break

    if conf_path is None:
        print("ERROR: inode.conf not found. Run the install script or set INODE_CONF.", file=sys.stderr)
        sys.exit(1)

    with open(conf_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            cfg[key.strip()] = val.strip()

    # Type coercions
    cfg["FLASK_PORT"]        = int(cfg["FLASK_PORT"])
    cfg["THRESHOLD_KNOWN"]   = float(cfg["THRESHOLD_KNOWN"])
    cfg["THRESHOLD_UNKNOWN"] = float(cfg["THRESHOLD_UNKNOWN"])
    cfg["MAX_CONFIRMED"]     = int(cfg["MAX_CONFIRMED"])

    # Validate required keys
    missing = []
    for key in (require_keys or []):
        if not cfg.get(key):
            missing.append(key)
    if missing:
        print(f"ERROR: inode.conf is missing required values: {', '.join(missing)}", file=sys.stderr)
        print(f"       Config loaded from: {conf_path}", file=sys.stderr)
        sys.exit(1)

    return cfg
