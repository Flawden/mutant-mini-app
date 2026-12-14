#!/usr/bin/env bash
# Deploy the MUTANT API to the lab server. Run from this directory:
#   bash deploy.sh
# Optional: DOMAIN=... EMAIL=... PORT=... bash deploy.sh
set -euo pipefail

DOMAIN="${DOMAIN:-mutant-api.2-26-67-21.sslip.io}"
EMAIL="${EMAIL:-}"
PORT="${PORT:-18086}"
APP_DIR=/opt/mutant-api
DATA_DIR=/var/lib/mutant-api
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

if ! id mutant >/dev/null 2>&1; then
  sudo useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin mutant
fi

sudo install -d -o mutant -g mutant -m 0750 "$APP_DIR" "$DATA_DIR"
sudo install -o mutant -g mutant -m 0644 "$SRC_DIR/app.py" "$APP_DIR/app.py"
sudo install -o mutant -g mutant -m 0644 "$SRC_DIR/stats.py" "$APP_DIR/stats.py"
sudo install -o mutant -g mutant -m 0644 "$SRC_DIR/bot_setup.py" "$APP_DIR/bot_setup.py"
sudo install -o mutant -g mutant -m 0644 "$SRC_DIR/notify.py" "$APP_DIR/notify.py"
if [ -f "$SRC_DIR/../avatar-512.jpg" ]; then
  sudo install -o mutant -g mutant -m 0644 "$SRC_DIR/../avatar-512.jpg" "$APP_DIR/avatar.jpg"
fi
sudo install -o root -g root -m 0644 "$SRC_DIR/mutant-api.service" /etc/systemd/system/mutant-api.service
sudo install -o root -g root -m 0644 "$SRC_DIR/mutant-daily.service" /etc/systemd/system/mutant-daily.service
sudo install -o root -g root -m 0644 "$SRC_DIR/mutant-daily.timer" /etc/systemd/system/mutant-daily.timer

# Keep the certbot-modified vhost on later deploys. Remove it manually to regenerate.
if [ ! -f /etc/nginx/sites-available/mutant-api ]; then
  sudo mkdir -p /var/www/mutant-api-acme
  sed -e "s/__DOMAIN__/$DOMAIN/g" -e "s/__PORT__/$PORT/g" \
    "$SRC_DIR/nginx-mutant-api.conf" | sudo tee /etc/nginx/sites-available/mutant-api >/dev/null
  sudo chmod 0644 /etc/nginx/sites-available/mutant-api
  sudo ln -sf /etc/nginx/sites-available/mutant-api /etc/nginx/sites-enabled/mutant-api
fi

sudo nginx -t
sudo systemctl daemon-reload
sudo systemctl enable mutant-api >/dev/null
sudo systemctl restart mutant-api
sudo systemctl enable --now mutant-daily.timer >/dev/null
sleep 1
curl -fsS "http://127.0.0.1:$PORT/api/health"
echo
sudo -u mutant python3 "$APP_DIR/notify.py" --dry-run || true
sudo systemctl reload nginx

if [ ! -d "/etc/letsencrypt/live/$DOMAIN" ]; then
  if [ -z "$EMAIL" ]; then
    echo "No certificate yet. Rerun with EMAIL=you@example.com to issue one." >&2
    exit 1
  fi
  sudo certbot --nginx --non-interactive --agree-tos -m "$EMAIL" -d "$DOMAIN" --redirect
fi

echo "API: https://$DOMAIN/api/health"
curl -fsS "https://$DOMAIN/api/health" && echo
