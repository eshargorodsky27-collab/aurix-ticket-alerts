#!/usr/bin/env bash
# Aurix server setup. Run once on a fresh Ubuntu 24.04 server as root:
#   curl -fsSL https://raw.githubusercontent.com/eshargorodsky27-collab/aurix-ticket-alerts/main/server/setup.sh | bash
set -euo pipefail
BASE=/opt/aurix
REPO=https://github.com/eshargorodsky27-collab/aurix-ticket-alerts.git

apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git python3 python3-venv unattended-upgrades ufw >/dev/null

id aurix >/dev/null 2>&1 || useradd --system --home "$BASE" --shell /usr/sbin/nologin aurix
mkdir -p "$BASE"/{run,logs,backups}
[ -d "$BASE/code/.git" ] || git clone -q "$REPO" "$BASE/code"

# first run: copy existing state from the repo so nothing is posted twice
for f in "$BASE"/code/*.json; do n=$(basename "$f"); [ -f "$BASE/run/$n" ] || cp "$f" "$BASE/run/$n"; done

if [ ! -f "$BASE/.env" ]; then
  cp "$BASE/code/server/env.example" "$BASE/.env"
  echo ">>> Fill in $BASE/.env  (nano $BASE/.env), then: systemctl restart aurix"
fi
chmod 600 "$BASE/.env"
chown -R aurix:aurix "$BASE"

cp "$BASE/code/server/aurix.service" /etc/systemd/system/aurix.service
systemctl daemon-reload
systemctl enable aurix >/dev/null

# firewall: SSH only, nothing listens publicly
ufw allow OpenSSH >/dev/null && ufw --force enable >/dev/null
systemctl enable --now unattended-upgrades >/dev/null

echo "Aurix installed. After filling in .env:  systemctl restart aurix  &&  journalctl -u aurix -f"
