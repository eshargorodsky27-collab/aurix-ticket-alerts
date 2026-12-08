# Aurix server

One always-on Linux server runs every feed. Cloudflare keeps handling Discord buttons
(#settings, /price, /stock). GitHub Actions only runs as a backup if the server stops
checking in for 20 minutes, and #bot-logs gets a message when that happens.

## Install (once)
1. Create an Ubuntu 24.04 server (Hetzner CX33, Ashburn VA).
2. SSH in as root and run:
   `curl -fsSL https://raw.githubusercontent.com/eshargorodsky27-collab/aurix-ticket-alerts/main/server/setup.sh | bash`
3. `nano /opt/aurix/.env` and paste the same secrets that are in GitHub Secrets.
4. `systemctl restart aurix`

## Day to day
- Live log: `journalctl -u aurix -f`
- One feed's log: `tail -f /opt/aurix/logs/localflips.log`
- Status from anywhere: https://aurix-stock.ethan-b55.workers.dev/schedule
- Change Marketplace speed: edit `LOCALFLIPS_EVERY_MIN` in `/opt/aurix/.env`, then `systemctl restart aurix`
- Code updates pull from GitHub automatically every 10 minutes. State is never overwritten.
- State backups: `/opt/aurix/backups` (daily, 14 kept)
