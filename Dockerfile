# Multi-stage production image for the YooKassa Programmable MCP Gateway
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

RUN pip install --upgrade pip && \
    pip install \
      "fastmcp>=3,<4" \
      "fastapi>=0.165,<1" \
      "httpx>=0.28,<1" \
      "jsonschema>=4.23,<5" \
      "openai>=2,<3" \
      "pydantic>=2.11,<3" \
      "pydantic-monty>=0.0.23,<0.0.24" \
      "pyyaml>=6,<7" \
      "referencing>=0.35,<1" \
      "uvicorn>=0.34,<1"


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app" \
    DATA_DIR="/data" \
    CUSTOM_ACTIONS_DIR="/data/custom_actions"

WORKDIR /app

RUN groupadd --gid 10001 appgroup && \
    useradd --uid 10001 --gid appgroup --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /data/custom_actions && \
    chown -R appuser:appgroup /data /app

COPY --from=builder /opt/venv /opt/venv
COPY gateway ./gateway
COPY mock_api ./mock_api
COPY agent ./agent
COPY skills ./skills
COPY specs ./specs

RUN chown -R appuser:appgroup /app

USER appuser
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=4 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3)" || exit 1

CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
