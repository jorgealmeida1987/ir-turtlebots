#!/usr/bin/env bash
# Passos com sudo num robô novo (como no robot1). Correr NO ROBÔ, por cabo, de forma interativa:
#   bash:       ssh -t ubuntu@192.168.185.3 "bash /tmp/tb4_agent/root-setup.sh '$(date -u +%Y-%m-%dT%H:%M:%SZ)'"
#   PowerShell: $t = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
#               ssh -t ubuntu@192.168.185.3 "bash /tmp/tb4_agent/root-setup.sh '$t'"
# 1) acerta a hora (o Pi não tem RTC); 2) deixa o ubuntu usar `sudo -n nmcli`;
# 3) SSH: password só pelo cabo (192.168.185.0/24), chaves no resto (túnel do relay);
# 4) corre o eduroam-setup.sh (pede identidade e password da eduroam); 5) instala o fake-hwclock.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"

if [ -n "${1:-}" ]; then
  sudo date -u -s "$1" >/dev/null           # falha (e para o script) se a hora vier mal formatada
  echo "Hora acertada: $(date -u)"
fi
if [ "$(date +%Y)" -lt 2026 ]; then
  echo "!! Relógio em $(date -u): passa a hora UTC como 1.º argumento (sem ela o TLS da eduroam falha)." >&2
  exit 1
fi

TMP=$(mktemp)
echo "ubuntu ALL=(root) NOPASSWD: /usr/bin/nmcli" >"$TMP"
sudo visudo -cf "$TMP" >/dev/null
sudo install -m 440 -o root -g root "$TMP" /etc/sudoers.d/90-nmcli
rm -f "$TMP"
echo "sudoers: /etc/sudoers.d/90-nmcli"

sudo tee /etc/ssh/sshd_config.d/00-password-only-cable.conf >/dev/null <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no

Match Address 192.168.185.0/24
    PasswordAuthentication yes
    KbdInteractiveAuthentication yes
EOF
sudo sshd -t && sudo systemctl reload ssh
echo "sshd: password só por cabo"

bash "$DIR/eduroam-setup.sh"

# Sem RTC, depois de um reboot o relógio voltaria à data da imagem e o TLS da eduroam falharia.
# fake-hwclock guarda a hora no disco (de hora a hora e ao desligar) e repõe-na no arranque.
sudo apt-get install -y fake-hwclock && sudo fake-hwclock save && echo "fake-hwclock: $(cat /etc/fake-hwclock.data)"
