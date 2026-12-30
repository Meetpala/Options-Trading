#!/bin/bash
# ==============================================================================
# APEX-3 Production Cloud Deployment & Hardening Script (Ubuntu / Debian LTS)
# Configures IST NTP sync, UFW inbound/outbound rules, systemd/Docker & health
# ==============================================================================
set -e

echo "=================================================================="
echo "    APEX-3 PRODUCTION CLOUD DEPLOYMENT & SECURITY HARDENING       "
echo "=================================================================="

APP_USER="${SUDO_USER:-$USER}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"
if [[ ! -s .env ]]; then
    echo "Missing .env with broker and operator settings" >&2
    exit 1
fi
if systemctl is-active --quiet apex-options.service; then
    echo "A systemd engine is already running. Reconcile it before deploying Docker." >&2
    exit 1
fi

# 1. Configure system timezone to Asia/Kolkata & enforce NTP synchronization
echo "[1/6] Configuring system timezone to Asia/Kolkata (IST) & NTP sync..."
sudo timedatectl set-timezone Asia/Kolkata
sudo timedatectl set-ntp true || true

# 2. Install Docker & Docker Compose if not already installed
if ! command -v docker &> /dev/null; then
    echo "[2/6] Installing Docker Engine..."
    sudo apt-get update
    sudo apt-get install -y ca-certificates curl gnupg lsb-release ufw

    sudo install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    sudo chmod a+r /etc/apt/keyrings/docker.gpg

    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
      $(lsb_release -cs) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

    sudo apt-get update
    sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    sudo systemctl enable docker
    sudo systemctl start docker
    sudo usermod -aG docker "$APP_USER"
    echo "Docker installed successfully."
else
    echo "[2/6] Docker is already installed."
fi

# 3. Configure Firewall (SSH 22 + HTTP 80 + HTTPS 443 + Dashboard 5000 + outbound)
echo "[3/6] Configuring UFW firewall rules (SSH 22 + HTTPS 443 + HTTP 80 + Port 5000)..."
if command -v ufw &> /dev/null; then
    sudo ufw default deny incoming || true
    sudo ufw default allow outgoing || true
    sudo ufw allow 22/tcp comment 'SSH access' || true
    sudo ufw allow 80/tcp comment 'Let s Encrypt HTTP ACME challenge' || true
    sudo ufw allow 443/tcp comment 'APEX-3 Caddy HTTPS OAuth & Dashboard' || true
    sudo ufw allow out 443/tcp comment 'Broker HTTPS/WSS & Telegram API' || true
    sudo ufw allow out 53/udp comment 'DNS' || true
    sudo ufw allow out 53/tcp comment 'DNS TCP' || true
    sudo ufw allow out 123/udp comment 'NTP clock sync' || true
    echo "y" | sudo ufw enable || true
fi

# 4. Install parameterized systemd unit file (for bare-venv systemd mode)
echo "[4/6] Installing parameterized systemd unit (/etc/systemd/system/apex-options.service)..."
if [ -f "$APP_DIR/apex3.service" ]; then
    sed -e "s|__APEX3_USER__|$APP_USER|g" \
        -e "s|__APEX3_WORKDIR__|$APP_DIR|g" \
        "$APP_DIR/apex3.service" | sudo tee /etc/systemd/system/apex-options.service > /dev/null
    sudo systemctl daemon-reload
fi

# 5. Create database and log directories with container write permissions
echo "[5/6] Preparing persistent data volumes..."
mkdir -p "$APP_DIR/logs"
touch "$APP_DIR/apex3_journal.db" "$APP_DIR/info.log" "$APP_DIR/.env"
chmod 600 "$APP_DIR/apex3_journal.db" "$APP_DIR/info.log" "$APP_DIR/.env"
chmod 700 "$APP_DIR/logs"
export APEX_UID="$(id -u "$APP_USER")"
export APEX_GID="$(id -g "$APP_USER")"
sudo chown "$APEX_UID:$APEX_GID" .env apex3_journal.db info.log logs

# 6. Build and launch APEX-3 container
echo "[6/6] Building and launching APEX-3 Docker container..."
sudo docker network inspect apex-net >/dev/null 2>&1 || sudo docker network create apex-net
if [[ -n "$(sudo docker compose ps -q apex3)" ]]; then
    echo "Existing engine detected. Verify positions before replacing it." >&2
    exit 1
fi
sudo env APEX_UID="$APEX_UID" APEX_GID="$APEX_GID" APEX3_MODE=paper docker compose up --build --wait --wait-timeout 120 -d
curl -fsS --max-time 5 http://127.0.0.1:5001/ping >/dev/null

PUBLIC_IP=$(curl -s https://api.ipify.org || hostname -I | awk '{print $1}')
DASH_IP=$(echo "$PUBLIC_IP" | tr '.' '-')
HTTPS_DOMAIN="opt.${DASH_IP}.sslip.io"

echo ""
echo "=================================================================="
echo "  PAPER engine answered locally. External HTTPS requires the separate proxy.  "
echo "=================================================================="
echo "  Cloud Public IP   : $PUBLIC_IP"
echo "  Proposed domain   : https://$HTTPS_DOMAIN"
if curl -fsS --max-time 8 "https://$HTTPS_DOMAIN/ping" >/dev/null; then
    echo "  External ping succeeded. Verify dashboard identity and broker sessions separately."
else
    echo "  External ping failed. Check DNS, TLS and the proxy on apex-net." >&2
    exit 1
fi
echo "  Kite 1-Click Login: https://$HTTPS_DOMAIN/login/kite"
echo "  Health Check      : https://$HTTPS_DOMAIN/health"
echo ""
echo "  Next Step (Zerodha Kite App Console - developers.kite.trade):"
echo "  Set your Kite App Redirect URL to:"
echo "    https://$HTTPS_DOMAIN/auth/callback"
echo "=================================================================="
