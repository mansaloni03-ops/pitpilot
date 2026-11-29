#!/bin/bash
# PitPilot - installazione automatica su Oracle Cloud (Ubuntu 24.04).
# Incolla questo script nel campo "Cloud-init script" quando crei il server.
# CAMBIA SOLO LA RIGA QUI SOTTO: scegli il tuo PIN (almeno 6 cifre o lettere).
PIN="cambiami123"
GRILL_ID="__GRILL_ID__"

REPO_URL="__REPO_URL__"
set -euxo pipefail
exec > /var/log/pitpilot-install.log 2>&1

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3-venv python3-pip git caddy curl iptables-persistent

# Le immagini Oracle bloccano tutto tranne SSH: apriamo il web (80, 443).
iptables -I INPUT 1 -m state --state NEW -p tcp --dport 80 -j ACCEPT
iptables -I INPUT 1 -m state --state NEW -p tcp --dport 443 -j ACCEPT
netfilter-persistent save

useradd -r -m -d /var/lib/pitpilot pitpilot || true
git clone "$REPO_URL" /opt/pitpilot
python3 -m venv /opt/pitpilot/.venv
/opt/pitpilot/.venv/bin/pip install /opt/pitpilot

cat > /etc/pitpilot.env <<ENV
PITPILOT_TOKEN=$PIN
GRILL_TRANSPORT=wss
GRILL_MODEL=PB1150G/GW
GRILL_ID=$GRILL_ID
PITPILOT_DATA=/var/lib/pitpilot
POLL_SECONDS=10
ENV
chmod 600 /etc/pitpilot.env

sed -e 's#--host 127.0.0.1#--host 127.0.0.1 --proxy-headers#' /opt/pitpilot/pitpilot.service > /etc/systemd/system/pitpilot.service
systemctl daemon-reload
systemctl enable --now pitpilot

# HTTPS gratuito e automatico: indirizzo <ip-con-trattini>.sslip.io
IP=$(curl -s https://api.ipify.org)
DOMAIN="$(echo "$IP" | tr . -).sslip.io"
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
    reverse_proxy 127.0.0.1:8000
}
CADDY
systemctl restart caddy

# Aggiornamento automatico ogni notte alle 4 (solo se non c'e' una cottura in corso).
cat > /usr/local/bin/pitpilot-update <<'UPD'
#!/bin/bash
cd /opt/pitpilot || exit 0
if grep -q '"status": "\(running\|waiting_confirm\)"' /var/lib/pitpilot/run.json 2>/dev/null; then exit 0; fi
git fetch -q && [ "$(git rev-parse HEAD)" != "$(git rev-parse @{u})" ] || exit 0
git pull -q && .venv/bin/pip install -q . && systemctl restart pitpilot
UPD
chmod +x /usr/local/bin/pitpilot-update
echo "0 4 * * * root /usr/local/bin/pitpilot-update" > /etc/cron.d/pitpilot-update

echo "PitPilot pronto su https://$DOMAIN" > /etc/motd
