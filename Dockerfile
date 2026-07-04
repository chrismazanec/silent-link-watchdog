FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/data/silentlink.db \
    PORT=8080 \
    SILENTLINK_SKIP_DOTENV=1

WORKDIR /app

COPY requirements.txt .
# psycopg is baked into the image so DATABASE_URL works out of the box; it is
# only imported when DATABASE_URL is set, so SQLite deployments are unaffected.
RUN pip install --no-cache-dir -r requirements.txt \
        "psycopg[binary]>=3.1" "psycopg_pool>=3.1"

COPY app ./app

# Balance history + config live here; mount a PVC at /data in k8s.
# Only /data is writable by the runtime user — /app stays root-owned so the
# app can never modify its own code or drop a .env next to it.
RUN mkdir -p /data && useradd -u 10001 -r app && chown -R app /data
USER app

EXPOSE 8080
# /healthz is unauthenticated and cheap — use it as the container healthcheck.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"

CMD ["python", "-m", "app"]
