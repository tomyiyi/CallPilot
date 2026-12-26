FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

RUN pip install --no-cache-dir "aiohttp>=3.10,<4" "websockets>=14.0,<16" \
    && useradd -m -u 10001 appuser

COPY --chown=appuser:appuser engine/twilio_bridge.py /app/engine/twilio_bridge.py
COPY --chown=appuser:appuser engine/demo.html /app/engine/demo.html
COPY --chown=appuser:appuser engine/logo_128.png /app/engine/logo_128.png
COPY --chown=appuser:appuser engine/orb_512.png /app/engine/orb_512.png

USER appuser
EXPOSE 8080

CMD ["sh", "-c", "exec python3 /app/engine/twilio_bridge.py --host 0.0.0.0 --port ${PORT:-8080} --public-url ${PUBLIC_URL:-http://127.0.0.1:${PORT:-8080}}"]
