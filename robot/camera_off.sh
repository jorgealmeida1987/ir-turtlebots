#!/usr/bin/env bash
# Desliga a câmara OAK-D depois do arranque (gasta bateria e ~1 core do Pi; o curso não a usa).
# O bringup (turtlebot4.service, ficheiros de root) lança-a sempre 30 s depois do resto, por isso
# isto corre como ubuntu, sem sudo:  (crontab -l; echo "@reboot $HOME/tb4_agent/camera_off.sh") | crontab -
# 1) stop_camera: a OAK-D volta ao estado "unbooted" (baixo consumo);
# 2) termina o oakd_container, que mesmo parado fica a 100 % de CPU (o launch não o relança).
# Voltar a ter câmara: tirar a linha do crontab e reiniciar o robô (ou `sudo systemctl restart turtlebot4`).
LOG="$HOME/tb4_agent/camera_off.log"
exec >>"$LOG" 2>&1
source /etc/turtlebot4/setup.bash >/dev/null 2>&1
NS="${ROBOT_NAMESPACE:-/robot1}"

for _ in $(seq 1 60); do                      # até ~10 min à espera do container da câmara
    PID=$(pgrep -f "__node:=oakd_container" | head -1)
    [ -n "$PID" ] && break
    sleep 10
done
if [ -z "$PID" ]; then echo "$(date) oakd_container não apareceu"; exit 0; fi

sleep 20                                      # deixar o driver acabar de arrancar o dispositivo
timeout 30 ros2 service call "$NS/oakd/stop_camera" std_srvs/srv/Trigger >/dev/null 2>&1 \
    && echo "$(date) stop_camera ok" || echo "$(date) stop_camera falhou"
kill -INT "$PID"; sleep 5; kill -0 "$PID" 2>/dev/null && kill -KILL "$PID"
echo "$(date) oakd_container ($PID) terminado"
