#!/usr/bin/env bash
# Runs MausamCover on a small Debian box (tested: x86 thin client, 2 GB RAM, 8 GB eMMC) as a systemd *user*
# service, published with Tailscale Funnel. Run as the app user from the repo root:  ./deploy/install.sh
# One sudo step: `loginctl enable-linger` so the service keeps running with nobody logged in and starts on boot.
set -euo pipefail
cd "$(dirname "$0")/.."
command -v uv >/dev/null || { curl -LsSf https://astral.sh/uv/install.sh | sh; export PATH="$HOME/.local/bin:$PATH"; }
UV_CACHE_DIR=/tmp/uvcache uv sync --no-dev --python-preference only-managed && rm -rf /tmp/uvcache   # small disk
mkdir -p ~/.config/systemd/user
install -m 644 deploy/mausamcover.service ~/.config/systemd/user/mausamcover.service
systemctl --user daemon-reload
systemctl --user enable --now mausamcover
loginctl show-user "$USER" -p Linger | grep -q yes || sudo loginctl enable-linger "$USER"
# Public HTTPS at https://<machine>.<tailnet>.ts.net -> 127.0.0.1:8080 (needs Funnel allowed for the tailnet).
tailscale funnel --bg 8080 2>/dev/null || sudo tailscale funnel --bg 8080
tailscale funnel status
echo "Set PUBLIC_BASE_URL in .env to the URL above, then: systemctl --user restart mausamcover"
