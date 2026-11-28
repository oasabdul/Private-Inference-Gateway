FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PAI_CONFIG_FILE=/etc/pai/gateway.yaml \
    PAI_SERVICE_NAME=private-inference-gateway

WORKDIR /app

COPY pyproject.toml README.md VERSION LICENSE ./
COPY src ./src
COPY examples ./examples

RUN pip install --no-cache-dir '.[redis]' \
    && groupadd --system --gid 10001 gateway \
    && useradd --system --uid 10001 --gid gateway --no-create-home gateway \
    && chown -R gateway:gateway /app

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).getcode() == 200 else 1)"]

ENTRYPOINT ["inference-gateway"]
CMD ["serve", "--config", "/etc/pai/gateway.yaml"]