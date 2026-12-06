#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "=== Деплой программируемого MCP-шлюза ЮKassa ==="

if ! command -v docker >/dev/null 2>&1; then
  echo "[!] Docker не установлен на сервере."
  echo "Установите Docker и Compose плагин официальным скриптом на VPS:"
  echo "  curl -fsSL https://get.docker.com | sh"
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "[!] Плагин 'docker compose' не найден."
  echo "Установите docker-compose-plugin и повторите запуск."
  exit 1
fi

gen_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c "import secrets; print(secrets.token_hex(24))"
  else
    head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

if [[ -f .env ]]; then
  echo "[i] Найден существующий .env."
  read -r -p "Перезаписать конфигурацию .env? [y/N]: " OVERWRITE
  OVERWRITE="${OVERWRITE:-N}"
else
  OVERWRITE="y"
fi

MODE="${DEPLOY_MODE:-}"

if [[ "$OVERWRITE" =~ ^[YyДд]$ ]]; then
  echo
  echo "Выберите режим стенда:"
  echo "  1) ЮKassa API (песочница или боевой shopId + specs/yookassa.yaml)"
  echo "  2) Демо-стенд (локальный mock_api с динамическими маршрутами)"
  read -r -p "Режим [1]: " MODE
  MODE="${MODE:-1}"

  read -r -p "Ваш домен за Nginx (например, mcp.myshop.ru) [mcp.example.com]: " GATEWAY_DOMAIN
  GATEWAY_DOMAIN="${GATEWAY_DOMAIN:-mcp.example.com}"

  read -r -p "Локальный порт на 127.0.0.1 для проксирования от Nginx [8000]: " GATEWAY_PORT
  GATEWAY_PORT="${GATEWAY_PORT:-8000}"

  if [[ "$MODE" == "1" ]]; then
    read -r -p "ЮKassa shopId (REST_BASIC_AUTH_USER): " SHOP_ID
    read -r -s -p "Секретный ключ ЮKassa (REST_BASIC_AUTH_PASSWORD): " SHOP_SECRET
    echo
    read -r -p "Официальный MCP ЮKassa URL [опционально, например https://mcp.yookassa.ru]: " UP_URL
    UP_TOKEN=""
    if [[ -n "$UP_URL" ]]; then
      read -r -s -p "Bearer-токен официального MCP ЮKassa: " UP_TOKEN
      echo
    fi
    OPENAPI_SOURCE="specs/yookassa.yaml"
    REST_BASE_URL="https://api.yookassa.ru/v3"
    WEBHOOK_ALLOWED_CIDRS="yookassa"
  else
    SHOP_ID=""
    SHOP_SECRET=""
    UP_URL=""
    UP_TOKEN=""
    OPENAPI_SOURCE="http://mock_api:8001/openapi.json"
    REST_BASE_URL="http://mock_api:8001"
    WEBHOOK_ALLOWED_CIDRS=""
  fi

  read -r -p "Включить HITL-подтверждение рискованных операций человеком? [Y/n]: " HITL_IN
  HITL_IN="${HITL_IN:-Y}"
  if [[ "$HITL_IN" =~ ^[NnНн]$ ]]; then
    REQUIRE_APPROVAL="false"
  else
    REQUIRE_APPROVAL="true"
  fi

  ADMIN_API_KEY="adm_$(gen_secret)"
  WEBHOOK_SECRET="whsec_$(gen_secret)"

  umask 077
  cat > .env <<EOF
# Сгенерировано deploy/deploy.sh
GATEWAY_DOMAIN=${GATEWAY_DOMAIN}
GATEWAY_PORT=${GATEWAY_PORT}

OPENAPI_SOURCE=${OPENAPI_SOURCE}
REST_BASE_URL=${REST_BASE_URL}
OPENAPI_POLL_INTERVAL=5
HTTP_TIMEOUT_SECS=10

DATA_DIR=/data
CUSTOM_ACTIONS_DIR=/data/custom_actions

REST_BASIC_AUTH_USER=${SHOP_ID}
REST_BASIC_AUTH_PASSWORD=${SHOP_SECRET}
REST_BEARER_TOKEN=

UPSTREAM_MCP_URL=${UP_URL}
UPSTREAM_MCP_TOKEN=${UP_TOKEN}
UPSTREAM_MCP_PREFIX=

REQUIRE_APPROVAL=${REQUIRE_APPROVAL}
APPROVAL_AMOUNT_THRESHOLD=10000

ADMIN_API_KEY=${ADMIN_API_KEY}
WEBHOOK_SECRET=${WEBHOOK_SECRET}
WEBHOOK_ALLOWED_CIDRS=${WEBHOOK_ALLOWED_CIDRS}
TRUST_PROXY_HEADERS=true
RATE_LIMIT_RPM=120
DEDUP_WINDOW_SECS=30
MAX_RESPONSE_BYTES=262144
MONTY_MAX_PROCESSES=2
AGENT_TOKENS=
EOF
  chmod 600 .env
  echo "[✓] Файл .env создан (права 600)."
else
  if grep -q "OPENAPI_SOURCE=http://mock_api:8001" .env; then
    MODE="2"
  else
    MODE="1"
  fi
  GATEWAY_DOMAIN="$(grep -E '^GATEWAY_DOMAIN=' .env | cut -d= -f2- || echo 'mcp.example.com')"
  GATEWAY_PORT="$(grep -E '^GATEWAY_PORT=' .env | cut -d= -f2- || echo '8000')"
  ADMIN_API_KEY="$(grep -E '^ADMIN_API_KEY=' .env | cut -d= -f2- || true)"
  WEBHOOK_SECRET="$(grep -E '^WEBHOOK_SECRET=' .env | cut -d= -f2- || true)"
fi

COMPOSE_ARGS=()
if [[ "$MODE" == "2" ]]; then
  COMPOSE_ARGS+=(--profile demo)
fi

echo
echo "[*] Сборка и запуск контейнеров проекта..."
docker compose "${COMPOSE_ARGS[@]}" up -d --build --remove-orphans

echo "[*] Ожидание готовности /ready..."
for i in $(seq 1 40); do
  if docker compose exec -T gateway python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=2)" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

echo
echo "====================================================="
echo " Контейнер шлюза запущен!"
echo "====================================================="
echo " Локальный бинд:           127.0.0.1:${GATEWAY_PORT} (и порт 8000 в Docker-сети)"
echo " Веб-дашборд (/ui):        https://${GATEWAY_DOMAIN}/ui"
echo " MCP Endpoint (/mcp):      https://${GATEWAY_DOMAIN}/mcp"
echo " Скачать SKILL.md:         https://${GATEWAY_DOMAIN}/skill"
echo " Вебхук ЮKassa:            https://${GATEWAY_DOMAIN}/webhooks/yookassa?secret=<WEBHOOK_SECRET>"
echo " Маскируйте query-параметр secret в логах прокси."
echo " ADMIN_API_KEY (для /ui):  ${ADMIN_API_KEY}"
echo "====================================================="
echo "Дальше в отдельном Nginx-контейнере:"
echo "  1) Подключите конфиг deploy/nginx-yookassa-mcp.conf (заменив mcp.example.com на ${GATEWAY_DOMAIN})"
echo "  2) Если Nginx в bridge-сети Docker: docker network connect <nginx_net> yookassa-mcp-gateway"
echo "Логи:   docker compose logs -f gateway"
echo "Статус: docker compose ps"
