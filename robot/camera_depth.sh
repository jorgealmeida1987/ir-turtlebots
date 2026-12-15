#!/usr/bin/env bash
# OAK-D com profundidade (oakd_depth.yaml) em vez da câmara do bringup, sem sudo.
# Instalação (como ubuntu): copiar camera_depth.sh e oakd_depth.yaml para ~/tb4_agent/ e
#   (crontab -l; echo "@reboot $HOME/tb4_agent/camera_depth.sh") | crontab -
# O bringup (turtlebot4.service, ficheiros de root) lança sempre a sua câmara (só RGB) e volta a lançá-la
# se reiniciar; este ciclo termina essa e mantém a nossa viva. O turtlebot4_node continua a parar a câmara
# na base e a ligá-la fora dela (serviços oakd/stop_camera e start_camera; o nó tem o mesmo nome).
# Reiniciar a câmara (p. ex. depois de mudar o yaml): pkill -TERM -f "[p]arams_file:=.*oakd_depth" (volta em
# ~10 s; SIGINT não serve: processos lançados com & num script ignoram-no).
# Voltar à câmara original: tirar a linha do crontab e reiniciar o robô.
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/camera_depth.log"
exec 9>"$DIR/.camera.lock"
flock -n 9 || exit 0                               # já há uma instância a correr
exec >>"$LOG" 2>&1
source /etc/turtlebot4/setup.bash >/dev/null 2>&1
OURS=""
while true; do
    [ "$(stat -c %s "$LOG")" -gt 5000000 ] && : >"$LOG"
    for p in $(pgrep -f "__node:=oakd_container"); do
        [ -n "$OURS" ] && [ "$(ps -o ppid= -p "$p" | tr -d ' ')" = "$OURS" ] && continue
        echo "$(date) a terminar a câmara do bringup ($p)"
        kill -INT "$p"; sleep 5; kill -0 "$p" 2>/dev/null && kill -KILL "$p"
    done
    if [ -z "$OURS" ] || ! kill -0 "$OURS" 2>/dev/null; then
        echo "$(date) a lançar a câmara com profundidade"
        ros2 launch turtlebot4_bringup oakd.launch.py namespace:="$ROBOT_NAMESPACE" \
            params_file:="$DIR/oakd_depth.yaml" &
        OURS=$!
    fi
    sleep 10
done
