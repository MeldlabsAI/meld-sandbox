FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive PLAYWRIGHT_BROWSERS_PATH=/opt/meld-desktop/browsers
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates curl procps iproute2 xvfb x11vnc openbox xterm xdotool novnc scrot
RUN python3 -m venv /opt/meld-desktop/venv && /opt/meld-desktop/venv/bin/pip install --no-cache-dir playwright==1.55.0 && /opt/meld-desktop/venv/bin/python -m playwright install --with-deps chromium
RUN printf '{"playwright":"1.55.0","desktop":1}\n' > /opt/meld-desktop/ready.json && rm -rf /var/lib/apt/lists/* /root/.cache/pip
