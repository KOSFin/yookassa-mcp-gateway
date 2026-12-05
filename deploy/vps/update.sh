#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
docker network inspect yookassa_frontend >/dev/null 2>&1 || docker network create yookassa_frontend
docker compose -f docker-compose.ghcr.yml pull
docker compose -f docker-compose.ghcr.yml up -d
docker image prune -f >/dev/null 2>&1 || true
docker ps --filter "name=yookassa-mcp-gateway" --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"
