# Программируемый MCP-шлюз для REST API (ЮKassa)

Динамический MCP-сервер (Streamable HTTP) поверх любой OpenAPI 3.0/3.1 спецификации. Вместо того чтобы отдавать языковой модели десятки тяжёлых схем инструментов в `tools/list`, шлюз предоставляет всего **три метаинструмента**:

1. **`search(...)` (Гибридный поиск)** — поддерживает два режима в одном инструменте:
   - **Серверный фильтр / regex** (`query`, `names`, `tag`, `method`, `include_schemas`) — быстрый поиск по имени, пути, тегу и описанию без генерации Python-кода.
   - **Code Mode (`code`)** — модель пишет Python-код, который выполняется в изолированной песочнице [Pydantic Monty](https://github.com/pydantic/monty) по каталогу `tools` и вырезает только нужные фрагменты крупных схем (> 16 КиБ).
2. **`execute(plan)` (Multi-action Plan)** — модель передаёт декларативный JSON-план цепочки REST-запросов (с подстановкой `$ref`, шаблонами `$template`, циклами `for_each`, условиями `when` и политикой ошибок `on_error`), а сервер сам валидирует и выполняет весь сценарий без промежуточных прогонов через LLM.
3. **`save_action(...)` (Кастомные действия продавца)** — ИИ может сохранить новый переиспользуемый сценарий с входными параметрами (`$input`) прямо на сервере (`custom_actions/*.json`). Действие попадает в общий пул каталога (`source: "custom"`, тег `Custom`), переживает перезапуски и обновления OpenAPI, и **любой другой агент**, подключённый к аккаунту продавца, сразу находит его через `search(...)` и запускает через `execute(...)`.

В комплекте также идут:
- **Веб-дашборд и визуализатор OpenAPI ↔ MCP** (`GET /ui`) — живое сопоставление эндпоинтов OpenAPI, инструментов официального MCP ЮKassa и кастомных действий, счётчик экономии токенов, песочница с режимом **Репетиции (`dry_run`)**, витрина готовых бизнес-паков, мастер подключения агентов с выдачей ключей, симулятор вебхуков ЮKassa, очередь подтверждений HITL и журнал запросов с ролями.
- **Режим репетиции (`dry_run: true` в `execute`)** — выполняет безопасные `GET`-шаги (чтобы развернуть `for_each` и проверить `when`), блокирует все мутации и возвращает полную сводку последствий (`affected_ids`, `planned_mutations`, `total_amount_minor`, `risky_steps_count`, `would_require_approval`).
- **Мультиагентные роли и API-ключи (`/roles`, `/agents`)** — разграничение прав между подключёнными агентами (`analyst`, `support`, `admin`): фильтрация каталога `search`, блокировка запрещённых шагов в `execute` и учёт вызовов по агентам в `/metrics` и логах.
- **Бизнес-паки в 1 клик (`/packs`) и триггеры по вебхукам ЮKassa (`/webhooks/yookassa`)** — мгновенная установка готовых наборов сценариев (`shop_starter`, `yookassa_pro`) и автоматический запуск кастомных действий при событиях вроде `payment.waiting_for_capture` (с поддержкой HITL и `dry_run`).
- **Прокси официального MCP ЮKassa** (`UPSTREAM_MCP_URL` + `UPSTREAM_MCP_TOKEN`) — объединяет официальный MCP ЮKassa с OpenAPI REST-операциями и кастомными действиями в единый каталог.
- **Контур подтверждения человеком (Human-in-the-Loop)** — перехват рискованных операций (возвраты, удаления, выплаты, крупные суммы) до явного подтверждения через `/ui` или API.
- **Готовый скачиваемый Agent Skill** для LLM-клиентов продавца — [skills/yookassa-mcp-gateway/SKILL.md](skills/yookassa-mcp-gateway/SKILL.md) (доступен прямо с сервера через `GET /skill` и MCP-ресурс `gateway://skill`).

При изменении OpenAPI (по HTTP с поддержкой `ETag` / `If-Modified-Since` или в локальном YAML/JSON-файле) фоновый watcher автоматически перекомпилирует каталог и атомарно обновляет его без перезапуска шлюза.

---

## Архитектура вкратце

```mermaid
flowchart LR
    LLM["ИИ-агент / MCP-клиент"] -- "1. search(python)" --> GW["MCP-шлюз (FastMCP)"]
    LLM -- "2. execute(plan JSON)" --> GW
    GW -- "Monty sandbox" --> CM["Code Mode (tools)"]
    GW -- "Plan Engine" --> EX["Multi-Action Executor"]
    EX -- "HTTPX + Auth + Idempotence-Key" --> API["REST API (Mock / ЮKassa)"]
    API -. "OpenAPI polling (ETag / SHA-256)" .-> W["CatalogWatcher"]
    W -- "atomic swap" --> REG["ToolRegistry"]
```

Подробный разбор всех модулей, диаграммы последовательности и модель безопасности — в [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).  
Полный справочник формата JSON-планов для `execute(plan)` — в [docs/PLAN_DSL.md](docs/PLAN_DSL.md).

---

## Быстрый старт: демо в 1 команду (без LLM-ключа)

В репозитории уже подготовлено виртуальное окружение `.venv` со всеми зависимостями (Python 3.12). Для запуска самодостаточного сценария из 7 шагов выполните:

```bash
.venv/bin/python -m scripts.demo
# или через Makefile:
make demo
```

Скрипт поднимет демонстрационное платёжное API и MCP-шлюз на локальных портах и проверит все **9 сценариев**:
1. `tools/list` отдаёт только `['search', 'execute', 'save_action']`, тогда как `/catalog` содержит 7 REST-операций.
2. Поиск операций по тегам, методам и схемам через `search` в песочнице Monty.
3. Цепочку вызовов `create_payment → get_receipt → create_refund` со ссылками `$ref` и шаблонами `$template`.
4. Пакетный и условный план с `for_each`, `$item` и `when` (выгрузка чеков всех успешных платежей + подтверждение `demo-3` по условию `status == "pending"`).
5. **Автоматическое расширение MCP при изменении OpenAPI**: после активации новых эндпоинтов в демо API (`list_currencies`, `get_payment_summary`) шлюз сам подхватывает их без `POST /reload`.
6. Компиляцию полной официальной спецификации ЮKassa ([specs/yookassa.yaml](specs/yookassa.yaml)): **36 из 36 операций**, 0 пропусков (с автогенерацией `Idempotence-Key` и поддержкой `deepObject`).
7. **Кастомное действие продавца и скачиваемый Skill**: Агент #1 сохраняет `payment_with_receipt` через `save_action`, Агент #2 находит его в общем пуле через `search(tag="Custom")` и запускает через `execute`, а `GET /skill` отдаёт `SKILL.md`.
8. **Контур HITL и экономия токенов**: блокировка возврата `create_refund`, подтверждение через `/approvals/{id}/approve` и проверка телеметрии `/metrics`.
9. **Режим Dry-Run, роли агентов, бизнес-пак и вебхуки ЮKassa**: репетиция пакетного возврата (`dry_run=true`) без побочных эффектов, выпуск ключа `analyst` через `/agents` (скрыты мутации), установка пакета `shop_starter` в 1 клик и авто-подтверждение `demo-3` по вебхуку `payment.waiting_for_capture`.

---

## Продакшен-деплой на VPS (за отдельным Nginx на 443)

В [docker-compose.yml](docker-compose.yml) запускается **только наш проект** (`gateway` + персистентный том `/data` со SQLite WAL `gateway.db`, кастомными действиями и правилами вебхуков; биндится на `127.0.0.1:8000`, наружу Python не торчит). Для вашего отдельного Docker-контейнера Nginx подготовлен готовый HTTPS-конфиг [deploy/nginx-yookassa-mcp.conf](deploy/nginx-yookassa-mcp.conf):

```bash
# 1. Поднять наш проект в 1 команду (генерирует .env, ключи и собирает образ):
./deploy/deploy.sh

# 2. Подключить контейнер шлюза к сети вашего Nginx-контейнера:
docker network connect <имя_сети_nginx> yookassa-mcp-gateway
```

Подробная схема продакшен-архитектуры, настройка Nginx на 443 и переключение на песочницу/прод ЮKassa — в [docs/PRODUCTION_ARCHITECTURE.md](docs/PRODUCTION_ARCHITECTURE.md).

---

## Запуск сервисов вручную

### 1. Демонстрационный REST API (порт 8001)

```bash
.venv/bin/uvicorn mock_api.main:app --host 127.0.0.1 --port 8001
# или: make run-mock
```

Демо API хранит данные в памяти (предустановлены платежи `demo-1`, `demo-2`, `demo-3` и чеки `receipt-1..3`, суммы в копейках) и публикует OpenAPI на `http://127.0.0.1:8001/openapi.json`.

### 2. MCP-шлюз (порт 8000)

Во втором терминале:

```bash
.venv/bin/uvicorn gateway.main:app --host 127.0.0.1 --port 8000
# или: make run-gateway
```

Полезные эндпоинты шлюза:
- `http://127.0.0.1:8000/ui` — **веб-дашборд** (визуализация OpenAPI ↔ MCP, песочница, кастомные действия, HITL-очередь, метрики токенов, журнал запросов).
- `http://127.0.0.1:8000/mcp` — Streamable HTTP точка подключения для любого MCP-клиента (плюс MCP-ресурс `gateway://skill`).
- `GET http://127.0.0.1:8000/skill` — скачать готовый [SKILL.md](skills/yookassa-mcp-gateway/SKILL.md) для подключения к агенту продавца (`curl -fsS http://127.0.0.1:8000/skill -o SKILL.md`).
- `GET http://127.0.0.1:8000/metrics` и `GET http://127.0.0.1:8000/mapping` — живая статистика экономии токенов и детальная карта сопоставления OpenAPI ↔ MCP.
- `GET http://127.0.0.1:8000/approvals` и `GET/POST http://127.0.0.1:8000/policy` — очередь и политика подтверждений (HITL).
- `GET http://127.0.0.1:8000/packs` и `POST http://127.0.0.1:8000/packs/{pack_id}/install` — готовые стартовые пакеты действий (`shop_starter`, `yookassa_pro`) в 1 клик.
- `GET http://127.0.0.1:8000/roles` и `GET/POST/DELETE http://127.0.0.1:8000/agents` — управление ролями (`analyst`, `support`, `admin`) и API-ключами подключённых агентов.
- `GET/POST/DELETE http://127.0.0.1:8000/webhooks/rules`, `GET /webhooks/log`, `POST /webhooks/yookassa` — правила авто-запуска действий по вебхукам ЮKassa.
- `POST http://127.0.0.1:8000/api/execute` — выполнение плана из веб-песочницы (поддерживает `dry_run: true`).
- `GET http://127.0.0.1:8000/health` — состояние шлюза, хэш OpenAPI, счётчики OpenAPI / Official MCP / Custom, интервал опроса.
- `GET http://127.0.0.1:8000/catalog` — компактный список скомпилированных операций и кастомных действий.
- `GET http://127.0.0.1:8000/actions` / `DELETE /actions/{name}` — просмотр и удаление сохранённых кастомных действий продавца.
- `POST http://127.0.0.1:8000/reload` — принудительная перекомпиляция OpenAPI-каталога и ресинк официального MCP.

### Как руками проверить обновление OpenAPI → MCP (3 способа)

1. **Сразу в браузере (рекомендуется для демо):**
   - Запустите `make run-mock` и `make run-gateway`, откройте `http://127.0.0.1:8000/ui`.
   - Во вкладке **«OpenAPI ↔ MCP маппинг»** сейчас 7 операций.
   - В другом терминале добавьте новый эндпоинт на лету:
     ```bash
     curl -fsS -X POST http://127.0.0.1:8001/_demo/add-custom-route \
       -H 'Content-Type: application/json' \
       -d '{"path":"/promo/check","operation_id":"check_promo","summary":"Проверка промокода","tag":"Promo","sample_response":{"discount":15}}'
     ```
   - Через ≤5 секунд (интервал `OPENAPI_POLL_INTERVAL=5`) таблица в `/ui` автоматически обновится и покажет **8-й инструмент `check_promo` с зелёным бейджем `NEW`** — его сразу можно запустить во вкладке «Песочница».
2. **Включить пакет дополнительных маршрутов на демо API:**
   ```bash
   curl -fsS -X POST http://127.0.0.1:8001/_demo/enable-extra-routes
   ```
   Через ~5 секунд в `/ui` и `/catalog` автоматически появятся `list_currencies` и `get_payment_summary`.
3. **Как разработчик — отредактировать локальный файл или код:**
   - Запустите шлюз на локальный YAML-файл (`OPENAPI_SOURCE=./my_spec.yaml make run-gateway`) или добавьте маршрут прямо в [mock_api/main.py](mock_api/main.py) (запустив uvicorn с `--reload`).
   - Измените файл спецификации / добавьте `@app.get(...)` — фоновый watcher заметит новый SHA-256 и сразу обновит MCP-каталог.

---

## Запуск со спецификацией ЮKassa (36/36 операций)

Чтобы поднять шлюз с официальной спецификацией `specs/yookassa.yaml`:

```bash
OPENAPI_SOURCE=specs/yookassa.yaml \
REST_BASE_URL=http://127.0.0.1:8001 \
.venv/bin/uvicorn gateway.main:app --host 127.0.0.1 --port 8000
# или: make run-yookassa
```

Для подключения к реальному стенду ЮKassa задаются `REST_BASE_URL=https://api.yookassa.ru/v3` и учётные данные `REST_BASIC_AUTH_USER` / `REST_BASIC_AUTH_PASSWORD` (или `REST_BEARER_TOKEN`) в `.env` — они инжектируются шлюзом на уровне HTTP-заголовков и никогда не попадают в контекст LLM.

---

## Запуск CLI-агента с LLM

Скопируйте `.env.example` в `.env` и заполните `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` (поддерживается любой OpenAI-compatible провайдер, включая локальные `llama.cpp` / `vLLM` / `Ollama`).

### Одиночный запрос (с подробным логом шагов `-v`)

```bash
.venv/bin/python -m agent.main -v \
  'Найди через search схемы чтения платежа и чека, затем через execute получи чек по платежу demo-1 и выведи номер и сумму.'
```

```bash
.venv/bin/python -m agent.main -v \
  'Создай тестовый платёж на 4200 копеек с описанием "Проверка CLI" и покажи ID платежа и номер чека.'
```

### Интерактивный режим (REPL)

```bash
.venv/bin/python -m agent.main -i -v
```

Флаги CLI:
- `-v, --verbose` — вывод в `stderr` каждого раунда LLM, сгенерированного кода `search` / JSON-плана `execute` и ответа MCP.
- `-i, --interactive` — интерактивная сессия с сохранением истории диалога (выход: `exit` или `quit`).
- `--mcp-url URL` — переопределение адреса MCP-сервера (по умолчанию из `MCP_URL` или `http://127.0.0.1:8000/mcp`).
- `--max-rounds N` — лимит раундов LLM за один запрос (по умолчанию `10`).

---

## Переменные окружения

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `OPENAPI_SOURCE` | `http://127.0.0.1:8001/openapi.json` | URL (`http/https`) или путь к локальному YAML/JSON-файлу OpenAPI |
| `REST_BASE_URL` | `http://127.0.0.1:8001` | Базовый URL целевого REST API (блокирует редиректы и подмену `servers`) |
| `OPENAPI_POLL_INTERVAL` | `5.0` | Интервал фоновой проверки OpenAPI в секундах (`0` — отключить опрос) |
| `HTTP_TIMEOUT_SECS` | `10.0` | Таймаут HTTP-запросов шлюза к OpenAPI и REST API |
| `CUSTOM_ACTIONS_DIR` | `custom_actions` | Каталог на диске для хранения пользовательских действий (`*.json`) |
| `UPSTREAM_MCP_URL` | — | URL официального MCP ЮKassa (`https://mcp.yookassa.ru`) для проксирования в общий пул |
| `UPSTREAM_MCP_TOKEN` | — | Bearer-токен для `UPSTREAM_MCP_URL` (не раскрывается моделям и в логах) |
| `UPSTREAM_MCP_PREFIX` | — | Необязательный префикс имён инструментов официального MCP |
| `REQUIRE_APPROVAL` | `false` | Включить HITL-подтверждение для возвратов, удалений и крупных сумм |
| `APPROVAL_AMOUNT_THRESHOLD` | `10000` | Порог суммы (в копейках), с которого платёж требует HITL-подтверждения |
| `AGENT_TOKENS` | — | CSV `name:token=role` (или `token=role`) для статических ключей агентов (`analyst`\|`support`\|`admin`); при непустом значении включает строгую проверку Bearer-токена (`strict_auth=true`) |
| `DATA_DIR` | — | Каталог SQLite-БД `gateway.db` (персистентность агентов, HITL, логов и метрик) |
| `ADMIN_API_KEY` | — | Ключ для защиты управляющих маршрутов (`/policy`, `/approvals`, `/agents`, `/reload`, `/api/*`) |
| `WEBHOOK_SECRET` | — | Секрет для `POST /webhooks/yookassa` (`X-Webhook-Secret` или `?secret=`) |
| `WEBHOOK_ALLOWED_CIDRS` | — | Белый список подсетей вебхуков (`yookassa` разворачивается в официальные CIDR ЮKassa) |
| `TRUST_PROXY_HEADERS` | `false` | Доверять `X-Forwarded-For` / `X-Real-IP` за обратным прокси (Caddy/Nginx) |
| `RATE_LIMIT_RPM` | `0` | Ограничение запросов/мин на `/mcp`, `/api/*`, `/webhooks/yookassa` (`0` — выключено) |
| `DEDUP_WINDOW_SECS` | `0` | Окно защиты (в секундах) от повторных мутаций без явного `Idempotence-Key` |
| `MAX_RESPONSE_BYTES` | `262144` | Порог усечения сверхкрупных ответов REST API |
| `MONTY_MAX_PROCESSES` | `2` | Число воркеров песочницы Pydantic Monty (`1..8`) |
| `REST_BASIC_AUTH_USER` | — | Логин Basic Auth (например, `shopId` ЮKassa) |
| `REST_BASIC_AUTH_PASSWORD` | — | Пароль Basic Auth (секретный ключ ЮKassa) |
| `REST_BEARER_TOKEN` | — | Bearer-токен (приоритетнее Basic Auth, если заданы оба) |
| `MCP_URL` | `http://127.0.0.1:8000/mcp` | URL MCP-шлюза для CLI-агента |
| `LLM_BASE_URL` | — | Base URL OpenAI-compatible API |
| `LLM_API_KEY` | — | Ключ API провайдера LLM |
| `LLM_MODEL` | — | Имя модели (например, `gpt-4o-mini`, `qwen3-4b` и т. д.) |

---

## Тестирование

```bash
.venv/bin/pytest -v
# или: make test
```

Набор тестов проверяет:
- компиляцию всех 36/36 операций `specs/yookassa.yaml`, валидацию JSON Schema, блокировку опасных заголовков и работу с `ETag` (`tests/test_compiler.py`);
- сериализацию `path` / `query` / `deepObject` / `header`, автогенерацию `Idempotence-Key`, защиту от SSRF/редиректов и инъекцию авторизации (`tests/test_registry.py`);
- гибридный `search` (regex/фильтры + `include_schemas`, защита от переполнения) и лимиты песочницы Monty (`tests/test_codemode.py`);
- декларативный процессор планов (`$ref`, `default`, `$template`, `for_each`/`$item`, `when`, `on_error`, лимиты вызовов) (`tests/test_executor.py`) и режим репетиции `dry_run` (`tests/test_dry_run.py`);
- кастомные действия, HITL-политики, прокси официального MCP и детерминированную телеметрию токенов (`tests/test_actions.py`, `tests/test_policy.py`, `tests/test_upstream.py`, `tests/test_metrics.py`);
- мультиагентные роли и API-ключи (`tests/test_scopes.py`), стартовые пакеты действий и триггеры по вебхукам (`tests/test_packs_webhooks.py`);
- сквозную работу по Streamable HTTP, веб-дашборд `/ui`, автоматическое обновление при изменении HTTP OpenAPI и локального YAML-файла, а также агентный цикл (`tests/test_gateway.py`).

### Результаты живого A/B-теста на локальных моделях (`llama-server`, `Vulkan0`)

Проверено на 4 естественных запросах на русском без подсказок имён инструментов (`--temp 0.35 --seed 17`):
- **P1**: чек по `demo-1` (цепочка `get_payment` → `get_receipt` с `$ref`)
- **P2**: создать платёж на 3500 коп. и вернуть чек
- **P3**: чеки всех успешных платежей (`for_each` + `$item`)
- **P4**: проверить `demo-3` и подтвердить при `pending` (`when` + `capture_payment`)

| Модель и режим поиска | Ошибки синтаксиса в `search` | Попытки вызова `execute` | Результат в API (реальные действия) |
| --- | --- | --- | --- |
| `Qwen3-4B-Instruct-2507` (только `code`) | 4 ошибки Monty | 0 из 4 | 0 из 4 (модель выводила план текстом) |
| `Qwen3-4B-Instruct-2507` (гибридный `search`) | 0 | 3 из 4 | 1 из 4 (**P2** создан в API и дан ответ) |
| `Qwen3.5-9B (Q3_K_S)` (гибридный `search`) | 0 (1 `KeyError` на ЮKassa) | 4 из 4 | **3 из 4** (**P1** 2-шаговый `$ref`, **P2** создан платёж в API, **P4** `when` + `capture_payment` за 11.8 с) |

Дополнительно на каталоге ЮKassa (36 операций, `specs/yookassa.yaml`) `Qwen3.5-9B` через `search(tag=...)` корректно нашла точные имена `post_payments` и `get_payouts_search` с путями `/payments` и `/payouts/search`.

Вывод: серверный regex/фильтр убирает синтаксические ошибки на этапе обнаружения и экономит раунды у локальных моделей, Code Mode (`code=...`) нужен для больших OpenAPI-схем (> 16 КиБ), а качество оркестрации сложных многошаговых планов напрямую зависит от класса модели.

---

## Структура проекта

```text
yookassa/
├── gateway/
    ├── config.py        # Конфигурация из окружения и заголовки авторизации
    ├── compiler.py      # Парсинг OpenAPI 3.0/3.1 и компиляция операций в память
    ├── actions.py       # Хранилище (ActionStore) и модель кастомных действий
    ├── upstream.py      # Streamable HTTP мост к официальному MCP ЮKassa
    ├── policy.py        # Политика рисков и очередь подтверждений (HITL)
    ├── scopes.py        # Мультиагентные роли (analyst/support/admin) и реестр ключей
    ├── storage.py       # SQLite WAL персистентность (/data/gateway.db)
    ├── security.py      # Админ-ключ, CIDR/секрет вебхуков, rate-limiter, ASGI middleware
    ├── packs.py         # Стартовые бизнес-пакеты действий (shop_starter, yookassa_pro)
    ├── webhooks.py      # Правила и обработчик входящих вебхуков ЮKassa
    ├── metrics.py       # Детерминированный подсчёт экономии токенов (по агентам и всего)
    ├── watcher.py       # CatalogManager и фоновый polling OpenAPI (ETag / SHA-256)
    ├── registry.py      # Единый реестр (ретраи GET, DuplicateGuard, подсказки ошибок)
    ├── codemode.py      # Гибридный поиск (regex/фильтры + песочница Pydantic Monty)
    ├── executor.py      # Процессор планов execute(plan) и dry_run-анализатор
    ├── ui/index.html    # Веб-дашборд (маппинг, dry-run, паки, роли, вебхуки, HITL)
    └── main.py          # FastMCP + HTTP API (/ui, /ready, /metrics, /packs, /roles, /webhooks)
├── deploy/
│   ├── nginx-yookassa-mcp.conf # Готовый HTTPS (443) конфиг для отдельного Nginx-контейнера
│   └── deploy.sh               # Интерактивный скрипт деплоя проекта в 1 команду
├── Dockerfile                  # Multi-stage продакшен-образ (non-root appuser + HEALTHCHECK)
├── docker-compose.yml          # Только наш проект (gateway + том /data + профиль demo)
├── .env.prod.example           # Шаблон окружения для VPS
├── skills/
│   └── yookassa-mcp-gateway/
│       └── SKILL.md     # Готовый скачиваемый Skill для ИИ-агентов продавца
├── mock_api/
│   └── main.py          # Локальный платёжный FastAPI с динамическими демо-маршрутами
├── agent/
│   └── main.py          # CLI-агент (OpenAI-compatible + MCP Client, REPL, --verbose)
├── scripts/
│   └── demo.py          # Самодостаточная демонстрация всех возможностей без LLM
├── specs/
│   └── yookassa.yaml    # Официальная OpenAPI-спецификация ЮKassa (36 операций)
├── docs/
│   ├── ARCHITECTURE.md            # Детальная архитектура модулей и безопасность
│   ├── PRODUCTION_ARCHITECTURE.md # Топология на VPS, модель угроз и деплой
│   └── PLAN_DSL.md                # Справочник конфигурации планов execute(plan)
├── tests/               # Модульные и интеграционные тесты (pytest)
├── Makefile             # Удобные команды запуска и проверки
```
