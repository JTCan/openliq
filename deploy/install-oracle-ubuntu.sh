#!/usr/bin/env bash
# Install OPENLIQ on an Ubuntu 24.04 Oracle Cloud Always Free ARM64 or AMD64 VM.
# Run as root: sudo bash deploy/install-oracle-ubuntu.sh [hostname]
set -Eeuo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0 [hostname]" >&2
  exit 1
fi

if ! grep -qi 'ubuntu' /etc/os-release; then
  echo "This installer supports Ubuntu images. Use Ubuntu 24.04 LTS on an Always Free A1 or E2.1.Micro VM." >&2
  exit 1
fi

ARCH="$(dpkg --print-architecture)"
if [[ "$ARCH" != "arm64" && "$ARCH" != "amd64" ]]; then
  echo "Expected ARM64 (Ampere A1) or AMD64 (E2.1.Micro). Detected: $ARCH." >&2
  exit 1
fi

DOMAIN="${1:-}"
if [[ -z "$DOMAIN" ]]; then
  PUBLIC_IP="$(curl -4fsSL --max-time 15 https://api.ipify.org)"
  DOMAIN="${PUBLIC_IP}.nip.io"
fi
if [[ ! "$DOMAIN" =~ ^[A-Za-z0-9.-]+$ ]]; then
  echo "Invalid hostname: $DOMAIN" >&2
  exit 1
fi

APP_DIR="/opt/openliq"
APP_USER="openliq"
DATA_DIR="/var/lib/openliq"
REPO_URL="https://github.com/JTCan/openliq.git"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl git gnupg python3 python3-venv python3-pip ufw

if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home "$DATA_DIR" --create-home --shell /usr/sbin/nologin "$APP_USER"
fi
install -d -o "$APP_USER" -g "$APP_USER" "$APP_DIR" "$DATA_DIR"

if [[ -d "$APP_DIR/.git" ]]; then
  git -C "$APP_DIR" pull --ff-only origin main
else
  rmdir "$APP_DIR" 2>/dev/null || true
  git clone --depth 1 "$REPO_URL" "$APP_DIR"
fi

chown -R "$APP_USER:$APP_USER" "$APP_DIR" "$DATA_DIR"
cd "$APP_DIR/liquidation-live-feed"
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

install -m 0644 "$APP_DIR/deploy/openliq.service" /etc/systemd/system/openliq.service
systemctl daemon-reload
systemctl enable --now openliq

# Install Caddy from its official stable APT repository for automatic HTTPS.
apt-get install -y debian-keyring debian-archive-keyring apt-transport-https
install -d -m 0755 /etc/apt/keyrings
rm -f /etc/apt/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor -o /etc/apt/keyrings/caddy-stable-archive-keyring.gpg
chmod 0644 /etc/apt/keyrings/caddy-stable-archive-keyring.gpg
echo "deb [signed-by=/etc/apt/keyrings/caddy-stable-archive-keyring.gpg] https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version main" > /etc/apt/sources.list.d/caddy-stable.list
apt-get update
apt-get install -y caddy

cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8765
}
CADDY

# The app is reachable only through Caddy; do not expose port 8765 publicly.
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

systemctl enable caddy
systemctl restart caddy

echo
echo "OPENLIQ deployment commands completed."
echo "Site: https://$DOMAIN"
echo "App service: systemctl status openliq --no-pager"
echo "Caddy service: systemctl status caddy --no-pager"
echo "Health: curl -fsS http://127.0.0.1:8765/api/health"
echo
echo "IMPORTANT: Also allow inbound TCP 22, 80 and 443 in the OCI VCN Security List/NSG."
echo "Do not open TCP 8765 to the public internet."
