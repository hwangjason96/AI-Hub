#!/bin/sh
# Install or update the hub as a user service. No sudo needed.
set -eu
backend=$(cd "$(dirname "$0")/.." && pwd)
data="$HOME/.local/share/ai-hub"

[ "$backend" = "$HOME/AI-Hub/backend" ] || { echo "Expected the repo at ~/AI-Hub" >&2; exit 1; }
[ -d "$backend/.venv" ] || python3 -m venv "$backend/.venv"
"$backend/.venv/bin/pip" install -q -r "$backend/requirements.txt"

mkdir -p "$data" "$HOME/.config/systemd/user"
chmod 700 "$data"
if [ ! -f "$data/config.env" ]; then
    host=$(tailscale status --json | python3 -c \
        'import json, sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
    printf 'AI_HUB_HOST=%s\nAI_HUB_PORT=8787\n' "$host" > "$data/config.env"
fi

cp "$backend/deploy/ai-hub.service" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable ai-hub
systemctl --user restart ai-hub
