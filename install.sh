#!/usr/bin/env bash
# Install / update CDR Pattern Reader on Ubuntu. Run as root from the folder holding the app files:
#   sudo bash install.sh            (HTTPS included; set NO_TLS=1 to skip)
# Env: DOMAIN (default cdr.aipod.works), PORT (8010), APP_DIR (/opt/cdr-reader), CERT_EMAIL (optional)
#
# Web server: if aaPanel's nginx (/www/server/nginx) is present, a vhost is written to
# /www/server/panel/vhost/nginx/$DOMAIN.conf and the certificate comes from acme.sh (webroot).
# Otherwise the apt nginx is used with a site in /etc/nginx/sites-available and certbot --nginx.
# Only this app's own site file is ever written; other sites are not touched.
set -euo pipefail

DOMAIN="${DOMAIN:-cdr.aipod.works}"
PORT="${PORT:-8010}"
APP_DIR="${APP_DIR:-/opt/cdr-reader}"
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
AAPANEL_NGINX=/www/server/nginx/sbin/nginx

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
if [ -x "$AAPANEL_NGINX" ]; then WEB=aapanel; else WEB=apt; fi
echo "== web server: $WEB"

echo "== apt packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
PKGS=(libcdr-tools python3-venv python3-pip fonts-noto-cjk)
[ "$WEB" = apt ] && PKGS+=(nginx)
apt-get install -y -q "${PKGS[@]}"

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

# proxy block shared by both layouts
PROXY_LOCATION="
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
    }"

if [ "$WEB" = aapanel ]; then
  VHOST="/www/server/panel/vhost/nginx/$DOMAIN.conf"
  CERT_DIR="/www/server/panel/vhost/cert/$DOMAIN"
  WEBROOT="/www/wwwroot/$DOMAIN"
  ACME="$HOME/.acme.sh/acme.sh"
  reload_nginx() { "$AAPANEL_NGINX" -t -c /www/server/nginx/conf/nginx.conf && "$AAPANEL_NGINX" -s reload -c /www/server/nginx/conf/nginx.conf; }
  install -d -m 755 "$WEBROOT/.well-known/acme-challenge"
  [ -f "$VHOST" ] && cp -p "$VHOST" "$VHOST.bak.$(date +%s)"

  write_vhost() {  # $1 = with_tls (0/1)
    {
      echo "server {"
      echo "    listen 80;"
      if [ "$1" = 1 ]; then
        echo "    listen 443 ssl;"
        echo "    http2 on;"
        echo "    ssl_certificate     $CERT_DIR/fullchain.pem;"
        echo "    ssl_certificate_key $CERT_DIR/privkey.pem;"
        echo "    ssl_protocols TLSv1.2 TLSv1.3;"
        echo "    ssl_session_cache shared:SSL:10m;"
        echo "    ssl_session_timeout 1d;"
      fi
      echo "    server_name $DOMAIN;"
      echo "    location ^~ /.well-known/acme-challenge/ { root $WEBROOT; }"
      [ "$1" = 1 ] && echo '    if ($scheme = http) { return 301 https://$host$request_uri; }'
      echo "$PROXY_LOCATION"
      echo "    access_log /www/wwwlogs/$DOMAIN.log;"
      echo "    error_log  /www/wwwlogs/$DOMAIN.error.log;"
      echo "}"
    } > "$VHOST"
  }

  echo "== aaPanel vhost $VHOST (HTTP)"
  if [ -s "$CERT_DIR/fullchain.pem" ]; then write_vhost 1; else write_vhost 0; fi
  reload_nginx

  if [ "${NO_TLS:-0}" != 1 ] && [ ! -s "$CERT_DIR/fullchain.pem" ]; then
    echo "== HTTPS (acme.sh webroot)"
    [ -x "$ACME" ] || { echo "acme.sh not found at $ACME" >&2; exit 1; }
    EMAIL_ARG=(); [ -n "${CERT_EMAIL:-}" ] && EMAIL_ARG=(--accountemail "$CERT_EMAIL")
    "$ACME" --issue -d "$DOMAIN" -w "$WEBROOT" --server letsencrypt "${EMAIL_ARG[@]}" || [ $? = 2 ]  # 2 = already valid
    install -d -m 755 "$CERT_DIR"
    "$ACME" --install-cert -d "$DOMAIN" \
      --fullchain-file "$CERT_DIR/fullchain.pem" --key-file "$CERT_DIR/privkey.pem" \
      --reloadcmd "$AAPANEL_NGINX -s reload -c /www/server/nginx/conf/nginx.conf"
    write_vhost 1
    reload_nginx
  fi
else
  SITE="/etc/nginx/sites-available/cdr-reader"
  echo "== nginx site $SITE"
  if [ ! -f "$SITE" ]; then
    printf 'server {\n    listen 80;\n    listen [::]:80;\n    server_name %s;\n%s\n}\n' "$DOMAIN" "$PROXY_LOCATION" > "$SITE"
  else
    echo "   $SITE exists, leaving it as is (certbot may have edited it)"
  fi
  ln -sf "$SITE" /etc/nginx/sites-enabled/cdr-reader
  nginx -t
  systemctl reload nginx
  if [ "${NO_TLS:-0}" != 1 ]; then
    echo "== HTTPS (certbot)"
    command -v certbot >/dev/null || apt-get install -y -q certbot
    dpkg -s python3-certbot-nginx >/dev/null 2>&1 || apt-get install -y -q python3-certbot-nginx
    if [ -n "${CERT_EMAIL:-}" ]; then EMAIL_ARG=(-m "$CERT_EMAIL"); else EMAIL_ARG=(--register-unsafely-without-email); fi
    certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --redirect "${EMAIL_ARG[@]}"
  fi
fi

echo "== health"
sleep 2
curl -fsS "http://127.0.0.1:$PORT/api/health"; echo
