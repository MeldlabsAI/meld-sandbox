#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
if [[ ${1:-start} == install ]]; then
  apt-get update
  apt-get install -y --no-install-recommends xvfb x11vnc openbox xterm xdotool novnc scrot
  exit
fi
export DISPLAY=:99
mkdir -p /root/personal/desktop-logs
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp -ac > /root/personal/desktop-logs/xvfb.log 2>&1 &
for attempt in {1..50}; do
  [[ -S /tmp/.X11-unix/X99 ]] && break
  sleep 0.1
done
openbox > /root/personal/desktop-logs/openbox.log 2>&1 &
xterm -title 'Agent Terminal' -geometry 90x10+20+680 > /root/personal/desktop-logs/xterm.log 2>&1 &
# Loopback only: access goes through the signed, revocable preview TCP bridge.
x11vnc -display :99 -rfbport 5900 -localhost -nopw -shared -forever -xkb -noxdamage \
  > /root/personal/desktop-logs/vnc.log 2>&1 &
python3 -m http.server 6080 --bind 127.0.0.1 --directory /usr/share/novnc \
  > /root/personal/desktop-logs/novnc.log 2>&1 &
wait
