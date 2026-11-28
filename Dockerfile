# Safe Cells — server version.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Bishkek \
    SAFE_CELLS_DATA_DIR=/data \
    SAFE_CELLS_CONFIG_DIR=/config \
    SAFE_CELLS_PORT=8080

# Rental dates and statuses use the local calendar day, so the container must
# run in the bank's time zone rather than UTC.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt

COPY app ./app
COPY data ./data

RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin safecells \
    && mkdir -p /data /config \
    && chown safecells:safecells /data /config
USER safecells

EXPOSE 8080
VOLUME ["/data", "/config"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=8)"

ENTRYPOINT ["python", "-m", "app.server"]
CMD ["serve"]
