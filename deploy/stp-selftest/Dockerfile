FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
WORKDIR /opt/stp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/stp
RUN apt-get update && apt-get install -y --no-install-recommends adb=1:34.0.5-12 procps \
    && adb version | grep -Fx 'Version 34.0.5-debian' && rm -rf /var/lib/apt/lists/*
COPY backend/requirements.lock agent-extra.txt ./
RUN python -m pip install --no-cache-dir --require-hashes -r requirements.lock \
    && python -m venv --system-site-packages /opt/agent \
    && /opt/agent/bin/python -m pip install --no-cache-dir --ignore-installed --no-deps --require-hashes -r agent-extra.txt \
    && /opt/agent/bin/python -m pip check
COPY . .
RUN chmod 0755 /opt/stp && /opt/agent/bin/python -c 'import websocket, socketio, backend.agent.agent_application' \
    && python -m tools.stp_selftest --help >/dev/null
USER 10001:10001
