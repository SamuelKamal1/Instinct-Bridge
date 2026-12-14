# Instinct bridge over Telegram, in a small non-root container.
#
# Build:  docker build -t instinct-bridge:1.5.0 .
# Run:    docker run --rm -p 127.0.0.1:8787:8787 --env-file .env \
#           -v instinct-bridge-data:/data instinct-bridge:1.5.0
#
# The session file lives in /data. That volume is your Telegram login: keep it, and never
# commit it or copy it into an image.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BRIDGE_HOST=0.0.0.0 \
    BRIDGE_PORT=8787 \
    TELEGRAM_SESSION=/data/instinct_bridge

# A fixed, unprivileged user. Nothing in the image is written as root afterwards.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin bridge

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir -r requirements.txt

COPY bridge.py ./

RUN mkdir -p /data && chown -R bridge:bridge /data /app

USER bridge

# The session file (instinct_bridge.session) is written here. Mount a volume on it.
VOLUME ["/data"]

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3)"

ENTRYPOINT ["python", "bridge.py", "--serve"]
