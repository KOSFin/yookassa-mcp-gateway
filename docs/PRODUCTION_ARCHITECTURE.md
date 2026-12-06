# Продакшен-архитектура и деплой на VPS

Документ описывает производственную архитектуру программируемого MCP-шлюза ЮKassa, модель угроз, механизмы защиты от ошибок/петель LLM-агентов и пошаговый деплой на VPS.

---

## 1. Топология в продакшене

```mermaid
flowchart TB
    Internet["ИИ-клиенты (Claude / Cursor / Агенты)"]
    YK_WH["Вебхуки ЮKassa (185.71.76.0/27, ...)"]
    Admin["Администратор / Продавец (веб-кабинет /)"]

    subgraph VPS["Отдельный внешний прокси + наш Compose-проект"]
        Nginx["Ваш отдельный Docker-контейнер Nginx (HTTPS 443 + SSL + proxy_buffering off)"]
        subgraph GW["Наш Docker Compose: только контейнер gateway (non-root, read-only rootfs)"]
            MW["ProductionMiddleware (X-Request-Id, Rate Limit, Security Headers)"]
            Auth["AgentRegistry (Bearer RBAC) + AdminKey + WebhookCIDR/Secret"]
            MCP["FastMCP: search / execute / save_action + gateway://skill"]
            Monty["Pydantic Monty Sandbox (изоляция без сети/ФС)"]
            Engine["Plan Engine + Dry-Run Analyzer + ApprovalPolicy (HITL)"]
            Resil["ToolRegistry (DuplicateGuard + Safe GET Retries + Truncation + Auth Injection)"]
            DB[("Volume /data: SQLite WAL gateway.db + custom_actions/*.json")]
        end
        Mock["mock_api (опциональный профиль demo)"]
    end

    YK_API["YooKassa REST API (https://api.yookassa.ru/v3)"]
    YK_MCP["Официальный MCP ЮKassa (UPSTREAM_MCP_URL)"]

    Internet -- "HTTPS :443 /mcp (Bearer yk_mcp_...)" --> Nginx
    YK_WH -- "HTTPS :443 /webhooks/yookassa?secret=..." --> Nginx
    Admin -- "HTTPS :443 / (X-Admin-Key)" --> Nginx

    Nginx -- "yookassa-mcp-gateway:8000 (или 127.0.0.1:8000)" --> MW --> Auth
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
| **1. Транспорт и внешний Nginx** | Ваш отдельный Nginx ([deploy/nginx-yookassa-mcp.conf](../deploy/nginx-yookassa-mcp.conf)) | Наш `docker-compose.yml` не содержит веб-сервера и биндит `gateway` только на `127.0.0.1:8000` (и во внутреннюю сеть Docker). Отдельный Nginx принимает HTTPS на 443 с вашим SSL-сертификатом и проксирует `/mcp` с `proxy_buffering off;` (чтобы MCP Streamable HTTP / SSE не зависали). |
| **2. Изоляция контейнера** | [Dockerfile](../Dockerfile), [docker-compose.yml](../docker-compose.yml) | Non-root пользователь `appuser` (`uid 10001`), `read_only: true` корень, `cap_drop: ALL`, `no-new-privileges:true`, запись разрешена только в volume `/data` и `tmpfs` `/tmp`. |
| **3. Разделение кредов** | `GatewayConfig`, `ToolRegistry`, `gateway/scopes.py` | Креды ЮKassa (`REST_BASIC_AUTH_USER/PASSWORD`) и `UPSTREAM_MCP_TOKEN` живут только на сервере и заблокированы в `BLOCKED_HEADERS` (LLM их никогда не видит). Внешние агенты получают отдельные Bearer-токены (`yk_mcp_...`), в SQLite хранится **только SHA-256 хэш токена**, а не сам токен. |
| **4. Права и деньги (RBAC + HITL + Dry-Run)** | `ROLES`, `ApprovalPolicy`, `dry_run_plan` | Роль `analyst` ограничена `GET`/`HEAD`/`OPTIONS` и read-only инструментами Official MCP, `support` ограничен до 50 000 коп. и без выплат/удалений/вебхуков. `REQUIRE_APPROVAL=true` ставит возвраты, удаления, выплаты и крупные суммы на ручное подтверждение (в т.ч. при триггерах от вебхуков). `execute(dry_run=True)` показывает сводку последствий до изменения данных. |
| **5. Вебхуки ЮKassa** | `verify_webhook_request` ([gateway/security.py](../gateway/security.py)) | Двойная проверка на `POST /webhooks/yookassa`: совпадение секрета (`WEBHOOK_SECRET` в заголовке `X-Webhook-Secret` или `?secret=...` через `hmac.compare_digest`) **и** проверка IP отправителя по официальному пресету подсетей ЮKassa (`WEBHOOK_ALLOWED_CIDRS=yookassa`). |
| **6. Админка и DoS-защита** | `verify_admin_request`, `SlidingWindowRateLimiter` | Все управляющие эндпоинты (`/policy`, `/approvals`, `/agents`, `/packs/*/install`, `/webhooks/rules`, `/reload`, `/api/actions`) закрыты `ADMIN_API_KEY`. Без ключа доступны `/health`, `/ready`, `/skill`, `/auth/status` и HTML-оболочка кабинета `/`. В `DEMO_MODE` публичны также `/api/dashboard` (без административных полей), `/api/search`, `/api/demo/run` и `/api/execute` в пределах фактической роли (`analyst`) — для предпросмотра `dry_run` (см. [API_REFERENCE.md](API_REFERENCE.md)). В кабинет встроено модальное окно «Ключ админа». Rate-limiter в скользящем окне 60 с защищает `/mcp`, `/api/*` и `/webhooks/yookassa` (`429` + `Retry-After`). |
| **7. Непредсказуемость LLM** | `format_rest_error`, `DuplicateGuard`, safe GET retries, truncation | Ошибки `4xx/5xx` и ошибки JSON Schema превращаются в конкретные инструкции для LLM (какой параметр поправить, через какой `search` уточнить схему, когда не повторять запрос). `DuplicateGuard` (`DEDUP_WINDOW_SECS=30`) блокирует случайные повторные `POST/PUT/PATCH/DELETE` с тем же телом, если не передан явный `Idempotence-Key`. Безопасные `GET`/`HEAD` автоматически делают до 2 ретраев при `502/503/504`/сетевых сбоях, а ответы > `MAX_RESPONSE_BYTES` усекаются с подсказкой использовать фильтры/лимит. |
| **8. Устойчивость OpenAPI** | `gateway/compiler.py`, `CatalogManager` | Один битый эндпоинт в спецификации на сотни ручек изолируется в `skipped` вместо падения всего каталога; поддерживаются `nullable: true` с `$ref`, `+json`-типы, санация/дедупликация `operationId`, `ETag`/`SHA-256` и atomic swap при параллельных запросах. |
| **9. Состояние и бэкапы** | `GatewayStorage` ([gateway/storage.py](../gateway/storage.py)) | При задании `DATA_DIR=/data` все выпущенные ключи агентов, HITL-очередь, политика, счётчики метрик, журнал аудита и срабатываний вебхуков сохраняются в SQLite с режимом WAL, а кастомные действия и правила вебхуков — атомарно в `/data/custom_actions/`. При старте кастомные действия загружаются в топологическом порядке (многопроходная загрузка вложенных цепочек). |

---

## 3. Деплой на VPS + подключение к отдельному Docker Nginx

В [docker-compose.yml](../docker-compose.yml) поднимается **только наш проект** (`gateway` + том `/data`, опционально `mock_api` в профиле `demo`).

1. **Запустите наш проект в 1 команду:**
   ```bash
   git clone https://github.com/KOSFin/yookassa-mcp-gateway.git yookassa && cd yookassa
   ./deploy/deploy.sh
   ```
   Скрипт спросит режим (`1` — ЮKassa или `2` — демо с `mock_api`), домен, локальный порт `GATEWAY_PORT` (`8000` на `127.0.0.1`), `shopId`/ключ и HITL, сам сгенерирует `ADMIN_API_KEY` + `WEBHOOK_SECRET` в `.env` (права `600`) и поднимет контейнер.

2. **Подключите ваш отдельный Docker-контейнер Nginx (HTTPS 443):**
   - Скопируйте [deploy/nginx-yookassa-mcp.conf](../deploy/nginx-yookassa-mcp.conf) в конфиги вашего Nginx и подставьте свой домен и пути к SSL-сертификату.
   - **Если Nginx в Docker bridge-сети:** подключите наш контейнер к сети вашего Nginx:
     ```bash
     docker network connect <имя_сети_nginx> yookassa-mcp-gateway
     docker exec <контейнер_nginx> nginx -t && docker exec <контейнер_nginx> nginx -s reload
     ```
     *(в `upstream` уже прописан `server yookassa-mcp-gateway:8000;`)*.
   - **Если Nginx в `network_mode: host` (или на самом хосте):** в блоке `upstream` конфига раскомментируйте `server 127.0.0.1:8000;` и закомментируйте `yookassa-mcp-gateway:8000`.

---

## 4. Переключение с демо-API на тестовый магазин ЮKassa

Публичный стенд уже работает с live REST API v3 (`/health` → `base_url=https://api.yookassa.ru/v3`). Чтобы перевести свой инстанс с демо-API (`mock_api`) на тестовый магазин ЮKassa (`shopId` и секретный ключ тестового магазина):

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
4. **Замаскируйте `?secret=` в логах прокси:** query-параметр попадает в access-логи Nginx / Cloudflare. Для `location /webhooks/` используйте формат лога без `$args` (например, `$uri` вместо `$request`) или правило редактирования поля в Cloudflare; при утечке смените `WEBHOOK_SECRET`.

---

## 5. Резервное копирование и обновление

```bash
# Сделать бэкап тома /data (gateway.db + custom_actions + _webhook_rules.json)
docker run --rm -v yookassa_gateway_data:/data -v "$PWD":/backup alpine \
  tar czf /backup/yookassa-gateway-backup-$(date +%F).tar.gz -C /data .

# Обновить код и пересобрать контейнер с сохранением данных
git pull && docker compose up -d --build
```
