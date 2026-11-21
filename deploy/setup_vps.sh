#!/usr/bin/env bash
# =============================================================================
# QwickCall Hostinger VPS (KVM 4) Auto-Setup Script
# Compatible with Ubuntu 22.04 LTS / Ubuntu 24.04 LTS / Debian 12
# =============================================================================

set -e

echo "🚀 Starting Hostinger VPS KVM 4 setup for QwickCall..."

# 1. Update OS packages
echo "📦 Updating system packages..."
sudo apt-get update && sudo apt-get upgrade -y
sudo apt-get install -y curl wget git ufw htop net-tools ca-certificates gnupg lsb-release nginx certbot python3-certbot-nginx

# 2. Configure UFW Firewall
echo "🛡️ Configuring firewall rules..."
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp    # SSH
sudo ufw allow 80/tcp    # HTTP (Let's Encrypt / Certbot)
sudo ufw allow 443/tcp   # HTTPS (Web app, API, WebSockets)
# RTP port range for WebRTC audio streams (if needed for direct WebRTC media)
sudo ufw allow 10000:20000/udp
sudo ufw --force enable
sudo ufw status

# 3. Install Docker and Docker Compose plugin (official Docker repo)
echo "🐳 Installing Docker Engine & Docker Compose plugin..."
if ! command -v docker &> /dev/null; then
    sudo install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    sudo chmod a+r /etc/apt/keyrings/docker.gpg

    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
      $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
      sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

    sudo apt-get update
    sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    sudo systemctl enable docker
    sudo systemctl start docker
    echo "✅ Docker installed successfully."
else
    echo "✅ Docker is already installed."
fi

# Allow non-root user to run docker (if not root)
if [ "$USER" != "root" ]; then
    sudo usermod -aG docker "$USER"
fi

echo "=========================================================="
echo "🎉 VPS Base Setup Completed!"
echo "Next steps:"
echo "1. Clone or copy your QwickCall repo to /opt/qwickcall"
echo "2. Copy .env.example to .env and fill in production secrets"
echo "3. Run: docker compose up -d --build"
echo "4. Initialize Database: docker compose exec app python -m app.db.init_db"
echo "5. Configure Nginx and run Certbot for your domain"
echo "=========================================================="
