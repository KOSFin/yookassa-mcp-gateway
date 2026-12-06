# Справочник API и конфигурации YooGate MCP

Полный справочник MCP-инструментов, MCP-ресурсов, HTTP-эндпоинтов, переменных окружения, кодов ошибок и примеров `curl`. Все маршруты сверены с [`gateway/main.py`](../gateway/main.py), переменные окружения — с [`gateway/config.py`](../gateway/config.py) и [`docker-compose.dokploy.yml`](../docker-compose.dokploy.yml).

## Содержание

1. [MCP-интерфейс (`/mcp`)](#1-mcp-интерфейс-mcp)
2. [HTTP-эндпоинты шлюза](#2-http-эндпоинты-шлюза)
3. [Переменные окружения](#3-переменные-окружения)
4. [Коды ошибок и диагностика](#4-коды-ошибок-и-диагностика)
5. [Примеры `curl`](#5-примеры-curl)

---

## 1. MCP-интерфейс (`/mcp`)

Транспорт: **MCP Streamable HTTP** (`stateless_http=True`, `json_response=True`) по адресу `POST /mcp`.
Аутентификация: заголовок `Authorization: Bearer <AGENT_TOKEN>` (в `DEMO_MODE=true` без заголовка выдаётся роль `analyst`).

### Метаинструменты (`tools/list` — всегда 3 инструмента)

| Инструмент | Аргументы | Описание |
| --- | --- | --- |
| `search` | `query?: str`, `names?: list[str]`, `tag?: str`, `method?: str`, `include_schemas: bool = false`, `compact: bool = false`, `include_response_schema: bool = false`, `code?: str` | Гибридный поиск по каталогу (Official MCP + OpenAPI REST v3 + Custom Actions) с учётом роли агента. Режимы «фильтры» и `code` (Monty Code Mode) взаимоисключающие. Лимиты: `query ≤ 200` символов, `code ≤ 4 КиБ`, ответ `≤ 16 КиБ`. |
| `execute` | `plan: Plan`, `approval_id?: str`, `dry_run: bool = false` | Выполнение декларативного плана (`steps`, `return`, `on_error`) за 1 LLM-раунд. Поддерживает `$ref`, `$template`, `for_each`/`$item`, `when`, репетицию `dry_run` и подтверждение HITL через `approval_id`. Спецификация: [PLAN_DSL.md](PLAN_DSL.md). |
| `save_action` | `name: str`, `description: str`, `input_schema: object`, `plan: object`, `tags?: list[str]` | Сохранение переиспользуемого бизнес-сценария (кастомного действия) в пул текущего аккаунта. Требует права `can_save_actions` (роль `admin` или кастомная роль). |

### MCP-ресурсы

| URI | MIME-тип | Описание |
| --- | --- | --- |
| `gateway://skill` | `text/markdown` | Актуальная инструкция Agent Skill ([`skills/yookassa-mcp-gateway/SKILL.md`](../skills/yookassa-mcp-gateway/SKILL.md)) с правилом приоритета Official MCP, примерами 54-ФЗ, `dry_run` и HITL. |

---

## 2. HTTP-эндпоинты шлюза

Обозначения доступа:
- **Публичный** — доступен без ключей.
- **Админ (`X-Admin-Key`)** — требует заголовок `X-Admin-Key: <ADMIN_API_KEY>` или `Authorization: Bearer <ADMIN_API_KEY>` (если `ADMIN_API_KEY` задан; иначе доступен локально вне `DEMO_MODE`/`strict_auth`, либо по токену администратора основного аккаунта).
- **Админ / Аккаунт** — `X-Admin-Key` либо Bearer-токен агента с `can_save_actions=true` для своего `account_id`.
- **Вебхук** — проверка `WEBHOOK_SECRET` (`X-Webhook-Secret` или `?secret=...`) и/или `WEBHOOK_ALLOWED_CIDRS`.

### Веб-кабинет, статика и системные пробы

| Метод | Путь | Доступ | Описание |
| --- | --- | --- | --- |
| `GET` | `/` | Публичный | Главная страница веб-кабинета YooGate (`gateway/ui/index.html`). |
| `GET` | `/ui` | Публичный | Редирект `307 Temporary Redirect` на `/`. |
| `GET` | `/assets/{asset_path:path}` | Публичный | Безопасная раздача статики UI (`.css`, `.js`, `.svg`, `.png`, `.gif`, `.webp`, `.webm`, `.mp4`, `.ico`, `.woff2`) с защитой от path traversal и SVG sandbox CSP. |
| `GET` | `/skill` | Публичный | Скачиваемый `SKILL.md` (`text/markdown; charset=utf-8`). |
| `GET` | `/health` | Публичный | Liveness и статус каталога (`status`, счётчики инструментов, `spec_hash`, `reload_count`, `demo_mode`, ошибки синхронизации). |
| `GET` | `/ready` | Публичный | Readiness-проба для Docker/Dokploy (`200` при загруженном каталоге OpenAPI, иначе `503`). |
| `GET` | `/auth/status` | Публичный | Нечувствительные флаги безопасности: `admin_auth_enabled`, `strict_agent_auth`, `persistence_enabled`, `dedup_window_secs`, `rate_limit_rpm`, `webhook_secret_enabled`, `webhook_cidr_restricted`. |

### Дашборд, каталог, телеметрия и интерактивные вызовы

| Метод | Путь | Доступ | Описание |
| --- | --- | --- | --- |
| `GET` | `/api/dashboard` | Публичный / Агент / Админ | Агрегированный снимок для UI (`health`, `metrics`, `mapping_summary`, `packs`, `actions`, `policy`, `roles`, `overlay_ops`, `accounts`, `events`; поля `approvals`, `agents`, `webhooks_rules`, `webhooks_events` заполняются только при правах администратора). Поддерживает `?account_id=` / `X-Account-Id`. |
| `GET` | `/catalog` | Публичный | Краткое представление скомпилированного каталога инструментов. |
| `GET` | `/mapping` | Публичный | Подробная карта всех инструментов (Official MCP, OpenAPI, Custom) с `input_schema`, `response_schema`, `schema_bytes`, `schema_tokens`, `covered_by_official_mcp`, `is_new`, `is_overlay`. |
| `GET` | `/metrics` | Публичный | Снимок телеметрии экономии токенов и событий (`GatewayMetrics.snapshot`), с опциональным `?account_id=`. |
| `POST` | `/api/search` | Публичный в `DEMO_MODE` / Агент / Админ | HTTP-обёртка над `search` (фильтры или Monty Code Mode). |
| `POST` | `/api/execute` | Админ / в `DEMO_MODE` публичный предпросмотр и исполнение в пределах фактической роли | HTTP-обёртка над `execute(plan, approval_id, dry_run)`. В v3-песочнице при `dry_run: true` поддерживает проверку ограничений выбранной роли (`200` — разрешено, `403` — ограничения роли, `400` — неизвестная роль или неверный тип). При боевом запуске `simulate_role` игнорируется. |
| `POST` | `/api/demo/run` | Публичный в `DEMO_MODE` / Админ | 1-клик демо фиксированных сценариев (`catalog_search`, `refund_hitl_preview`, `payment_54fz_autopay`, `hybrid_batch_audit`) в автономном режиме без списаний. Аккаунт выбирается через `X-Account-Id`. |
| `POST` | `/api/actions` | Админ / Аккаунт | HTTP-обёртка над `save_action` (создание кастомного сценария). |

### Кастомные действия и бизнес-паки

| Метод | Путь | Доступ | Описание |
| --- | --- | --- | --- |
| `GET` | `/actions` | Публичный | Список сохранённых кастомных действий (фильтруется по `?account_id=`). |
| `DELETE` | `/actions/{name}` | Админ / Аккаунт | Удаление кастомного действия из памяти и `CUSTOM_ACTIONS_DIR`. |
| `GET` | `/packs` | Публичный | Список 1-клик бизнес-паков (`yookassa_hackathon_pro`, `yookassa_pro`, `yookassa_sandbox_mcp`, `shop_starter`) с флагом совместимости `compatible` и списком `missing_tools`. |
| `POST` | `/packs/{pack_id}/install` | Админ / Аккаунт (в `DEMO_MODE` публично с `preserve_existing=true`) | Установка совместимого бизнес-пака в выбранный аккаунт. |

### HITL-политика и очередь подтверждений

| Метод | Путь | Доступ | Описание |
| --- | --- | --- | --- |
| `GET` | `/policy` | Админ (в `DEMO_MODE` чтение публично) | Текущая политика HITL: `{"enabled": bool, "amount_threshold": int}`. |
| `POST` | `/policy` | Админ | Обновление `enabled` и/или `amount_threshold` (в копейках, целое `≥ 0`) с сохранением в SQLite. |
| `GET` | `/approvals` | Админ (в `DEMO_MODE` без ключа возвращает `[]`) | Список HITL-заявок и счётчик `pending_count`. |
| `POST` | `/approvals/{approval_id}/approve` | Админ | Атомарное одобрение заявки (`pending → approved`). По умолчанию (`execute: true`) сразу запускает план (`approved → executing → executed`); передайте `{"execute": false}`, чтобы только одобрить. |
| `POST` | `/approvals/{approval_id}/reject` | Админ | Отклонение заявки (`pending → rejected`). |

### Роли, токены агентов и мультиаккаунтность

| Метод | Путь | Доступ | Описание |
| --- | --- | --- | --- |
| `GET` | `/roles` | Публичный | Все встроенные (`admin`, `support`, `analyst`) и кастомные роли с подсчётом `allowed_tools_count`. |
| `POST` | `/roles` | Админ | Создание/обновление кастомной роли (`name`, `label`, `description`, `allowed_methods`, `allowed_tools`, `denied_tools`, `can_save_actions`, `max_amount_minor`). |
| `DELETE` | `/roles/{role_name}` | Админ | Удаление кастомной роли (встроенные удалить нельзя — `400`). |
| `GET` | `/agents` | Админ (в `DEMO_MODE` без ключа возвращает `[]`) | Список выпущенных агентов (только маскированный `token_preview`, без открытых токенов). |
| `POST` | `/agents` | Админ | Выпуск нового агента и его Bearer-токена (`yk_mcp_...`). Открытый `token` возвращается **один раз** (`201 Created`). |
| `DELETE` | `/agents/{agent_id}` | Админ | Отзыв токена агента (токены из `AGENT_TOKENS` удалить через API нельзя — `400`). |
| `GET` | `/accounts` | Публичный | Список аккаунтов/профилей стенда и `default_account_id`. |
| `POST` | `/accounts/login` | Публичный (усиленный rate limit) | Вход/создание изолированного демо-профиля по `nickname` и `label`. |
| `GET` | `/admin/accounts` | Админ (в `DEMO_MODE` без ключа возвращает `[]`) | Расширенный список аккаунтов со статистикой действий, агентов и экономии токенов. |
| `POST` | `/admin/accounts` | Админ | Создание или обновление метки аккаунта. |
| `DELETE` | `/admin/accounts/{account_id}` | Админ | Удаление аккаунта вместе с его действиями, агентами и метриками. |
| `POST` | `/admin/accounts/{account_id}/reset` | Админ | Сброс кастомных действий и метрик конкретного аккаунта. |

### Вебхуки ЮKassa

| Метод | Путь | Доступ | Описание |
| --- | --- | --- | --- |
| `GET` | `/webhooks/rules` | Админ (в `DEMO_MODE` без ключа возвращает `[]`) | Список правил подписки на события ЮKassa (фильтр `?account_id=`). |
| `POST` | `/webhooks/rules` | Админ | Создание правила (`event`, `action_name`, `argument_mapping`, `dry_run`, `enabled`, `account_id`). |
| `DELETE` | `/webhooks/rules/{rule_id}` | Админ | Удаление правила вебхука. |
| `GET` | `/webhooks/log` | Админ (в `DEMO_MODE` без ключа возвращает `[]`) | Журнал последних доставок/срабатываний вебхуков (до 50 записей, фильтр `?account_id=`). |
| `POST` | `/webhooks/simulate` | Админ | Безопасный симулятор входящего вебхука: все подходящие правила принудительно выполняются с `dry_run: true`, запись помечается `simulated: true`. |
| `POST` | `/webhooks/yookassa` | Вебхук (`WEBHOOK_SECRET` + `WEBHOOK_ALLOWED_CIDRS`) | Боевой приёмник HTTP-уведомлений ЮKassa (`{"type": "notification", "event": "...", "object": {...}}`). |

### OpenAPI Overlay, перезагрузка и сброс стенда

| Метод | Путь | Доступ | Описание |
| --- | --- | --- | --- |
| `GET` | `/openapi/custom` | Публичный | Список операций Dynamic OpenAPI Overlay (`_openapi_overlay.json`). |
| `POST` | `/openapi/custom` | Админ | Добавление операции поверх OpenAPI (`method`, `path`, `operation_id`, `summary`, `tag`, `query_params`, `body_fields`, `raw_operation`) с немедленной перекомпиляцией. |
| `DELETE` | `/openapi/custom/{operation_id}` | Админ | Удаление операции из Overlay и перекомпиляция каталога. |
| `POST` | `/reload` | Админ | Принудительная перезагрузка OpenAPI-спецификации и upstream Official MCP без перезапуска процесса. |
| `POST` | `/admin/reset` | Админ | Полный сброс Overlay, кастомных действий, агентов, аккаунтов, правил вебхуков, HITL-очереди и метрик к исходному состоянию. |

---

## 3. Переменные окружения

### Основные настройки шлюза (`gateway/config.py`)

| Переменная | По умолчанию (`GatewayConfig`) | В `docker-compose.dokploy.yml` | Назначение |
| --- | --- | --- | --- |
| `OPENAPI_SOURCE` | `http://127.0.0.1:8001/openapi.json` | `/app/specs/yookassa.yaml` | Путь к локальному YAML/JSON файлу или HTTP(S) URL внешней спецификации OpenAPI 3.0/3.1. |
| `REST_BASE_URL` | `http://127.0.0.1:8001` | `http://127.0.0.1:8001` | Базовый URL для исходящих REST-вызовов (для ЮKassa: `https://api.yookassa.ru/v3`). |
| `OPENAPI_POLL_INTERVAL` | `5.0` | `5.0` | Интервал фоновой проверки OpenAPI в секундах (`0` отключает фоновый опрос OpenAPI). |
| `HTTP_TIMEOUT_SECS` | `10.0` | `10.0` | Таймаут исходящих HTTP-запросов к REST API и upstream MCP (строго `> 0`). |
| `DATA_DIR` | `""` | `/data` | Директория персистентности SQLite WAL (`gateway.db`) и дефолтная база для `custom_actions`. Пустое значение = режим в памяти. |
| `CUSTOM_ACTIONS_DIR` | `<DATA_DIR>/custom_actions` или `custom_actions` | `""` (берётся `<DATA_DIR>/custom_actions`) | Каталог JSON-файлов кастомных действий, `_openapi_overlay.json` и `_webhook_rules.json`. |

### Учётные данные ЮKassa и Official MCP (только на сервере)

| Переменная | По умолчанию | В Dokploy | Назначение |
| --- | --- | --- | --- |
| `REST_BASIC_AUTH_USER` | `""` | `""` | `shopId` магазина ЮKassa для HTTP Basic Auth к `REST_BASE_URL`. |
| `REST_BASIC_AUTH_PASSWORD` | `""` | `""` | Секретный ключ (`SecretKey`) магазина ЮKassa для HTTP Basic Auth. |
| `REST_BEARER_TOKEN` | `""` | `""` | Альтернативный Bearer-токен для `REST_BASE_URL` (имеет приоритет над Basic Auth, если задан). |
| `UPSTREAM_MCP_URL` | `""` | `""` | URL официального MCP-сервера (для хакатона: `https://mcp.yookassa.ru/hackathon`). |
| `UPSTREAM_MCP_TOKEN` | `""` | `""` | Bearer-токен для подключения к `UPSTREAM_MCP_URL`. |
| `UPSTREAM_MCP_PREFIX` | `""` | `yk_` | Префикс для инструментов Official MCP (например, `yk_` → `yk_create_payment`), отделяющий их от одноимённых OpenAPI-методов. |

### Политика HITL, роли и аутентификация

| Переменная | По умолчанию | В Dokploy | Назначение |
| --- | --- | --- | --- |
| `APPROVAL_ENABLED` | `""` | `${REQUIRE_APPROVAL:-true}` | Включение HITL. Непустое значение переопределяет устаревший `REQUIRE_APPROVAL`. |
| `REQUIRE_APPROVAL` | `false` | `true` | Устаревший синоним `APPROVAL_ENABLED` (используется, если `APPROVAL_ENABLED` пуст). |
| `APPROVAL_AMOUNT_THRESHOLD` | `10000` | `100000` | Порог суммы операции в копейках для перехвата HITL (`100000` = `1 000 ₽`). |
| `ADMIN_API_KEY` | `""` | `""` | Секретный ключ администратора для `X-Admin-Key` / `Authorization: Bearer`. |
| `AGENT_TOKENS` | `""` | `""` | Статические ключи агентов в формате CSV `name:token=role` или `token=role` (`analyst\|support\|admin`). Непустое значение включает `strict_auth`. |
| `STRICT_AGENT_AUTH` | `false` | `false` | Принудительно требовать Bearer-токен агента на `/mcp` вне `DEMO_MODE`. |
| `DEMO_MODE` | `false` | `true` | Публичный демонстрационный режим: анонимный `/mcp` получает роль `analyst`, открыты `/api/demo/run` и `dry_run`-предпросмотр. |

### Вебхуки, прокси и защита от перегрузок

| Переменная | По умолчанию | В Dokploy | Назначение |
| --- | --- | --- | --- |
| `WEBHOOK_SECRET` | `""` | `""` | Общий секрет для проверки `POST /webhooks/yookassa` (`X-Webhook-Secret` или `?secret=...`). |
| `WEBHOOK_ALLOWED_CIDRS` | `""` | `""` | CSV-список разрешённых CIDR для вебхуков; ключевое слово `yookassa` подставляет официальные подсети ЮKassa. |
| `TRUST_PROXY_HEADERS` | `false` | `false` | Доверять `X-Forwarded-For` / `CF-Connecting-IP` от доверенных TCP-пиров (при работе за Nginx / Traefik / Cloudflare). |
| `TRUSTED_PROXIES` | `""` | `""` | CSV IP/CIDR доверенных обратных прокси (если пусто при `TRUST_PROXY_HEADERS=true`, используются loopback и RFC1918). |
| `CORS_ALLOW_ORIGINS` | `""` | `""` | CSV разрешённых CORS Origin (например, `https://ui.example.org`). |
| `RATE_LIMIT_RPM` | `0` | `120` | Лимит запросов в минуту на один клиентский IP (`0` = выключено). |
| `DEDUP_WINDOW_SECS` | `0.0` | `30` | Окно дедупликации повторных мутирующих вызовов `DuplicateGuard` в секундах (`0` = только `in-flight` блокировка). |
| `MAX_RESPONSE_BYTES` | `262144` | `262144` | Максимальный размер JSON-ответа внешнего API до усечения (минимум `4096` байт). |
| `MONTY_MAX_PROCESSES` | `2` | `2` | Размер пула изолированных процессов `AsyncMonty` (ограничивается диапазоном `1..8`). |

### Вспомогательные переменные CLI-агента и VPS-деплоя

Используются только в [`agent/main.py`](../agent/main.py) (`.env.example`) и [`docker-compose.yml`](../docker-compose.yml) (`.env.prod.example`):
- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `MCP_URL` — подключение локального CLI-агента к OpenAI-совместимой LLM и шлюзу.
- `GATEWAY_DOMAIN`, `GATEWAY_PORT` — домен и локальный loopback-порт при деплое на VPS.

---

## 4. Коды ошибок и диагностика

| HTTP-код | Когда возникает | Типовое тело ответа и действие |
| :-: | --- | --- |
| `400 Bad Request` | Некорректный JSON, попытка удалить встроенную роль или env-токен, неверный `scenario` в `/api/demo/run`, невалидный `account_id` или тип поля в `/policy`. | `{"error": "..."}` — исправьте формат запроса. |
| `401 Unauthorized` | Отсутствует или неверен `X-Admin-Key` на управляющем маршруте; неверный/отозванный Bearer-токен агента. | `{"error": "Требуется ключ администратора (X-Admin-Key)", "admin_auth_required": true}`. |
| `403 Forbidden` | Неверный `WEBHOOK_SECRET` или IP отправителя не входит в `WEBHOOK_ALLOWED_CIDRS`; попытка использовать ключ агента с чужим `X-Account-Id`. | `{"error": "IP-адрес ... не входит в белый список вебхуков"}`. |
| `404 Not Found` | Неизвестный `approval_id`, `agent_id`, `role_name`, `rule_id`, `pack_id`, `operation_id`, `account_id` или путь `/assets/*` (включая заблокированный path traversal). | `{"error": "Unknown ..."}`. |
| `409 Conflict` | Попытка повторно одобрить/отклонить уже обработанную HITL-заявку или конкурентный запуск одного `approval_id`. | `{"error": "Approval apr_... is executed, expected pending"}`. |
| `422 Unprocessable Entity` | Ошибка валидации `Plan`, аргументов по JSON Schema, нарушение лимитов RBAC/сумм, несовместимый бизнес-пак, ошибка перекомпиляции `/reload`, невалидный payload вебхука. | `{"error": "..."}` — содержит подсказку, какой параметр или шаг исправить. |
| `429 Too Many Requests` | Сработал `SlidingWindowRateLimiter` (`RATE_LIMIT_RPM`). | `{"error": "Превышен лимит частоты запросов...", "retry_after": 12, "request_id": "..."}` + заголовок `Retry-After`. |
| `503 Service Unavailable` | `GET /ready` до завершения первичной компиляции OpenAPI. | `{"ready": false, "tools": 0}`. |

Внутри MCP-вызовов (`POST /mcp`) прикладные ошибки валидации, RBAC и внешнего API возвращаются как `ToolError` с понятной инструкцией к следующему шагу для LLM (`format_rest_error()` в [`gateway/registry.py`](../gateway/registry.py)).

---

## 5. Примеры `curl`

### Проверка готовности и метрик стенда

```bash
curl -sS https://yookassa.ruka.me/ready | jq
curl -sS https://yookassa.ruka.me/health | jq '{status, openapi_tools, upstream_mcp_tools, demo_mode}'
curl -sS https://yookassa.ruka.me/metrics | jq '.comparison'
```

### Поиск инструментов по каталогу (`POST /api/search`)

```bash
curl -sS -X POST https://yookassa.ruka.me/api/search \
  -H 'Content-Type: application/json' \
  -d '{"tag": "Official MCP"}' | jq '.result[] | {name, source, required_args}'
```

### Репетиция возврата с оценкой рисков (`dry_run: true`)

```bash
curl -sS -X POST https://yookassa.ruka.me/api/execute \
  -H 'Content-Type: application/json' \
  -d '{
    "dry_run": true,
    "plan": {
      "steps": [
        {
          "id": "refund",
          "tool": "yk_create_refund",
          "arguments": {
            "payment_id": "00000000-0000-4000-8000-000000000000",
            "amount": {"value": "2500.00", "currency": "RUB"}
          }
        }
      ],
      "return": ["refund"]
    }
  }' | jq '.summary'
```

### 1-клик демо (`POST /api/demo/run`)

```bash
curl -sS -X POST https://yookassa.ruka.me/api/demo/run \
  -H 'Content-Type: application/json' \
  -d '{"scenario": "refund_hitl_preview"}' | jq '.summary'
```

### Выпуск ключа агента и одобрение HITL-заявки (администратор)

```bash
# Выпуск ключа для роли support с лимитом 500 ₽ (50 000 коп.)
curl -sS -X POST https://yookassa.ruka.me/agents \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name": "support-bot", "role": "support", "max_amount_minor": 50000}' | jq

# Одобрение и немедленное исполнение HITL-заявки
curl -sS -X POST https://yookassa.ruka.me/approvals/apr_0123456789ab/approve \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"execute": true}' | jq
```

### Безопасная симуляция вебхука (`POST /webhooks/simulate`)

```bash
curl -sS -X POST https://yookassa.ruka.me/webhooks/simulate \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "type": "notification",
    "event": "payment.waiting_for_capture",
    "object": {"id": "2d9a8c10-000f-5000-a000-1234567890ab", "status": "waiting_for_capture"}
  }' | jq
```
