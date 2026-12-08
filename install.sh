#!/usr/bin/env bash
# Install / update CDR Pattern Reader on Ubuntu. Run as root from the folder holding the app files:
#   sudo bash install.sh            (HTTPS via certbot; set NO_TLS=1 to skip)
# Env: DOMAIN (default cdr.aipod.works), PORT (8010), APP_DIR (/opt/cdr-reader), CERTBOT_EMAIL (optional)
set -euo pipefail

DOMAIN="${DOMAIN:-cdr.aipod.works}"
PORT="${PORT:-8010}"
APP_DIR="${APP_DIR:-/opt/cdr-reader}"
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SITE="/etc/nginx/sites-available/cdr-reader"

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }

echo "== apt packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q libcdr-tools python3-venv python3-pip nginx fonts-noto-cjk

echo "== app files -> $APP_DIR"
install -d -m 755 "$APP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  install -m 644 "$SRC_DIR"/{index.html,server.py,cdr_extract.py,cdr_svgparse.py} "$APP_DIR"/
  [ -f "$SRC_DIR/README.md" ] && install -m 644 "$SRC_DIR/README.md" "$APP_DIR"/
fi

echo "== python venv"
[ -x "$APP_DIR/venv/bin/python" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q svgpathtools shapely numpy pillow

echo "== systemd unit cdr-reader"
cat > /etc/systemd/system/cdr-reader.service <<EOF
[Unit]
Description=CDR Pattern Reader
After=network.target

[Service]
User=www-data
Group=www-data
WorkingDirectory=$APP_DIR
Environment=PORT=$PORT
Environment=PYTHONUNBUFFERED=1
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/server.py
Restart=always
RestartSec=3
MemoryMax=2G
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable cdr-reader >/dev/null
systemctl restart cdr-reader

echo "== nginx site $DOMAIN"
if [ ! -f "$SITE" ]; then
  cat > "$SITE" <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN;

    client_max_body_size 200m;

    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_request_buffering off;
        proxy_read_timeout 900s;
        proxy_send_timeout 900s;
    }
}
EOF
else
  echo "   $SITE exists, leaving it as is (certbot may have edited it)"
fi
ln -sf "$SITE" /etc/nginx/sites-enabled/cdr-reader
nginx -t
systemctl reload nginx

if [ "${NO_TLS:-0}" != 1 ]; then
  echo "== HTTPS (certbot)"
  command -v certbot >/dev/null || apt-get install -y -q certbot python3-certbot-nginx
  dpkg -s python3-certbot-nginx >/dev/null 2>&1 || apt-get install -y -q python3-certbot-nginx
  if [ -n "${CERTBOT_EMAIL:-}" ]; then EMAIL_ARG=(-m "$CERTBOT_EMAIL"); else EMAIL_ARG=(--register-unsafely-without-email); fi
  certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --redirect "${EMAIL_ARG[@]}"
fi

echo "== health"
sleep 2
curl -fsS "http://127.0.0.1:$PORT/api/health"; echo
