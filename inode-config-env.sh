#!/bin/bash
# inode-config-env.sh — sources inode.conf and exports shell-friendly variables.
# All iNode shell scripts source this file instead of hardcoding paths.

_find_conf() {
    for p in \
        "${INODE_CONF:-}" \
        "/etc/inode/inode.conf" \
        "${HOME}/.config/inode/inode.conf" \
        "$(dirname "$0")/inode.conf"
    do
        [ -n "$p" ] && [ -f "$p" ] && echo "$p" && return
    done
}

INODE_CONF_PATH=$(_find_conf)
if [ -z "$INODE_CONF_PATH" ]; then
    echo "ERROR: inode.conf not found. Run install.sh or set INODE_CONF." >&2
    exit 1
fi

# Parse key=value lines, skip comments and blanks
while IFS='=' read -r key val; do
    key="${key%%#*}"     # strip inline comments
    key="${key// /}"     # strip spaces
    val="${val%%#*}"
    val="${val## }"; val="${val%% }"
    [ -z "$key" ] && continue
    export "$key=$val"
done < <(grep -v '^\s*#' "$INODE_CONF_PATH" | grep '=')

# Convenience aliases used by shell scripts
RAW="$GSM_DIR"
DB="$DB_PATH"
