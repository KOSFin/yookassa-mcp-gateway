# Продакшен-архитектура и деплой на VPS

Документ описывает производственную архитектуру программируемого MCP-шлюза ЮKassa, модель угроз, механизмы защиты от ошибок/петель LLM-агентов и пошаговый деплой на VPS.

---

## 1. Топология в продакшене

```mermaid
flowchart TB
    Internet["ИИ-клиенты (Claude / Cursor / Агенты)"]
    YK_WH["Вебхуки ЮKassa (185.71.76.0/27, ...)"]
    Admin["Администратор / Продавец (/ui)"]

    subgraph VPS["Docker Compose на VPS"]
        Caddy["Caddy 2 (Auto TLS + Security Headers + flush_interval -1)"]
        subgraph GW["Контейнер gateway (non-root, read-only rootfs)"]
            MW["ProductionMiddleware (X-Request-Id, Rate Limit, Security Headers)"]
            Auth["AgentRegistry (Bearer RBAC) + AdminKey + WebhookCIDR/Secret"]
            MCP["FastMCP: search / execute / save_action + gateway://skill"]
            Monty["Pydantic Monty Sandbox (изоляция без сети/ФС)"]
            Engine["Plan Engine + Dry-Run Analyzer + ApprovalPolicy (HITL)"]
            Resil["ToolRegistry (DuplicateGuard + Safe GET Retries + Truncation + Auth Injection)"]
            DB[("SQLite WAL /data/gateway.db + custom_actions/*.json")]
        end
        Mock["mock_api (опциональный профиль demo)"]
    end

    YK_API["YooKassa REST API (https://api.yookassa.ru/v3)"]
    YK_MCP["Официальный MCP ЮKassa (UPSTREAM_MCP_URL)"]

    Internet -- "HTTPS /mcp (Bearer yk_mcp_...)" --> Caddy
    YK_WH -- "HTTPS /webhooks/yookassa?secret=..." --> Caddy
    Admin -- "HTTPS /ui (X-Admin-Key)" --> Caddy

    Caddy --> MW --> Auth
    Auth --> MCP
    MCP --> Monty
    MCP --> Engine --> Resil
    Auth -. "SHA-256 token_hash" .-> DB
    Engine -. "HITL / Audit / Webhook logs" .-> DB

    Resil -- "HTTP Basic Auth + Auto Idempotence-Key" --> YK_API
    Resil -. "или внутренний стенд" .-> Mock
    MCP -- "UpstreamMCPBridge" --> YK_MCP
```

---

## 2. Безопасность и надёжность (покрытие прод-требований и критериев хакатона)

| Уровень | Механизм | Что защищает и как работает |
| --- | --- | --- |
| **1. Транспорт и прокси** | Caddy 2 ([deploy/Caddyfile](../deploy/Caddyfile)) | Автоматический HTTPS (Let's Encrypt) при указании домена, заголовки HSTS / `nosniff` / `DENY`, и `flush_interval -1` чтобы не буферизовать потоковый MCP Streamable HTTP. |
| **2. Изоляция контейнера** | [Dockerfile](../Dockerfile), [docker-compose.yml](../docker-compose.yml) | Non-root пользователь `appuser` (`uid 10001`), `read_only: true` корень, `cap_drop: ALL`, `no-new-privileges:true`, запись разрешена только в volume `/data` и `tmpfs` `/tmp`. |
| **3. Разделение кредов** | `GatewayConfig`, `ToolRegistry`, `gateway/scopes.py` | Креды ЮKassa (`REST_BASIC_AUTH_USER/PASSWORD`) и `UPSTREAM_MCP_TOKEN` живут только на сервере и заблокированы в `BLOCKED_HEADERS` (LLM их никогда не видит). Внешние агенты получают отдельные Bearer-токены (`yk_mcp_...`), в SQLite хранится **только SHA-256 хэш токена**, а не сам токен. |
| **4. Права и деньги (RBAC + HITL + Dry-Run)** | `ROLES`, `ApprovalPolicy`, `dry_run_plan` | Роль `analyst` ограничена `GET`, `support` ограничен до 50 000 коп. и без выплат/удалений/вебхуков. `REQUIRE_APPROVAL=true` ставит возвраты, удаления, выплаты и крупные суммы на ручное подтверждение (в т.ч. при триггерах от вебхуков). `execute(dry_run=True)` показывает сводку последствий до изменения данных. |
| **5. Вебхуки ЮKassa** | `verify_webhook_request` ([gateway/security.py](../gateway/security.py)) | Двойная проверка на `POST /webhooks/yookassa`: совпадение секрета (`WEBHOOK_SECRET` в заголовке `X-Webhook-Secret` или `?secret=...` через `hmac.compare_digest`) **и** проверка IP отправителя по официальному пресету подсетей ЮKassa (`WEBHOOK_ALLOWED_CIDRS=yookassa`). |
| **6. Админка и DoS-защита** | `verify_admin_request`, `SlidingWindowRateLimiter` | Все управляющие эндпоинты (`/policy`, `/approvals`, `/agents`, `/packs/*/install`, `/webhooks/rules`, `/reload`, `/api/*`) закрыты `ADMIN_API_KEY`; `/health`, `/ready`, `/skill`, `/ui` (HTML-оболочка) остаются доступны без ключа. В `/ui` встроено модальное окно «Ключ админа». Rate-limiter в скользящем окне 60 с защищает `/mcp`, `/api/*` и `/webhooks/yookassa` (`429` + `Retry-After`). |
| **7. Непредсказуемость LLM** | `format_rest_error`, `DuplicateGuard`, safe GET retries, truncation | Ошибки `4xx/5xx` и ошибки JSON Schema превращаются в конкретные инструкции для LLM (какой параметр поправить, через какой `search` уточнить схему, когда не повторять запрос). `DuplicateGuard` (`DEDUP_WINDOW_SECS=30`) блокирует случайные повторные `POST/PUT/PATCH/DELETE` с тем же телом, если не передан явный `Idempotence-Key`. Безопасные `GET`/`HEAD` автоматически делают до 2 ретраев при `502/503/504`/сетевых сбоях, а ответы > `MAX_RESPONSE_BYTES` усекаются с подсказкой использовать фильтры/лимит. |
| **8. Устойчивость OpenAPI** | `gateway/compiler.py`, `CatalogManager` | Один битый эндпоинт в спецификации на сотни ручек изолируется в `skipped` вместо падения всего каталога; поддерживаются `nullable: true` с `$ref`, `+json`-типы, санация/дедупликация `operationId`, `ETag`/`SHA-256` и atomic swap при параллельных запросах. |
| **9. Состояние и бэкапы** | `GatewayStorage` ([gateway/storage.py](../gateway/storage.py)) | При задании `DATA_DIR=/data` все выпущенные ключи агентов, HITL-очередь, политика, счётчики метрик, журнал аудита и срабатываний вебхуков сохраняются в SQLite с режимом WAL, а кастомные действия и правила вебхуков — атомарно в `/data/custom_actions/`. При старте кастомные действия загружаются в топологическом порядке (многопроходная загрузка вложенных цепочек). |

---

## 3. Деплой на VPS в 1 команду

На сервере (Ubuntu/Debian VPS с открытыми портами `80` и `443`) достаточно Docker + Compose plugin:

```bash
git clone <URL_РЕПОЗИТОРИЯ> yookassa && cd yookassa
./deploy/deploy.sh
```

Скрипт [deploy/deploy.sh](../deploy/deploy.sh):
1. Проверит наличие Docker и `docker compose`.
2. Интерактивно спросит режим (`1` — ЮKassa песочница/прод или `2` — демо-стенд с `mock_api`), домен (для авто-TLS через Caddy) или `:80`, `shopId` + секретный ключ и настройки HITL.
3. Сам сгенерирует криптостойкие `ADMIN_API_KEY` и `WEBHOOK_SECRET` и сохранит `.env` с правами `600`.
4. Соберёт образ, поднимет контейнеры, дождётся зелёного статуса `/ready` и выведет готовые ссылки на `/ui`, `/mcp`, `/skill`, `/webhooks/yookassa?secret=...` и ключ администратора.

---

## 4. Переключение с демо на песочницу ЮKassa

Как только появятся тестовые реквизиты магазина (`shopId` и секретный ключ тестового магазина):

1. В `.env` на сервере задайте:
   ```dotenv
   OPENAPI_SOURCE=specs/yookassa.yaml
   REST_BASE_URL=https://api.yookassa.ru/v3
   REST_BASIC_AUTH_USER=<ваш_shopId>
   REST_BASIC_AUTH_PASSWORD=<ваш_секретный_ключ>
   WEBHOOK_ALLOWED_CIDRS=yookassa
   REQUIRE_APPROVAL=true
   ```
2. Примените конфигурацию без потери базы `/data`:
   ```bash
   docker compose up -d --remove-orphans
   ```
3. Проверьте готовность: `https://<ваш-домен>/ready` (`openapi_tools: 36`). В личном кабинете ЮKassa укажите URL вебхуков: `https://<ваш-домен>/webhooks/yookassa?secret=<WEBHOOK_SECRET>`.

---

## 5. Резервное копирование и обновление

```bash
# Сделать бэкап тома /data (gateway.db + custom_actions + _webhook_rules.json)
docker run --rm -v yookassa_gateway_data:/data -v "$PWD":/backup alpine \
  tar czf /backup/yookassa-gateway-backup-$(date +%F).tar.gz -C /data .

# Обновить код и пересобрать контейнер с сохранением данных
git pull && docker compose up -d --build
```
