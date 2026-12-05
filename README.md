<p align="center">
  <img src="docs/assets/banner.svg" alt="YooGate MCP — программируемый MCP-шлюз поверх Official MCP и REST API v3 ЮKassa" width="100%"/>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/ЮKassa_MCP_Hackathon-Трек_«Интегратор»-0070FF?style=flat-square" alt="Hackathon Track"/>
  <img src="https://img.shields.io/badge/Команда-pencil-111827?style=flat-square" alt="Team pencil"/>
  <img src="https://img.shields.io/badge/tools%2Flist-45_%E2%86%92_3_(%E2%88%9298.5%25)-059669?style=flat-square" alt="Token Savings"/>
  <img src="https://img.shields.io/badge/Protocol-MCP_Streamable_HTTP-0070FF?style=flat-square" alt="MCP Streamable HTTP"/>
  <img src="https://img.shields.io/badge/OpenAPI-3.0_%2F_3.1_(36_ops)-334155?style=flat-square" alt="OpenAPI"/>
  <img src="https://img.shields.io/badge/License-MIT-5B6573?style=flat-square" alt="MIT License"/>
</p>

**YooGate MCP** — программируемый MCP-шлюз корпоративного уровня для экосистемы **ЮKassa** (команда **`pencil`**, Трек 2 · **«Интегратор»**, хакатон «Агентизация платежей с MCP ЮKassa»).

Вместо того чтобы на каждом шаге диалога отправлять языковой модели **45 тяжёлых JSON-схем** (9 инструментов официального MCP + 36 операций REST API v3 = **93 895 токенов/раунд**), шлюз отдаёт всего **3 метаинструмента** (**1 415 токенов/раунд**, экономия **−98.5% / 66.4×**):

1. **`search(...)`** — гибридный поиск по единому каталогу (быстрые серверные фильтры/regex + Code Mode в изолированной песочнице [Pydantic Monty](https://github.com/pydantic/monty) для вырезки нужных полей из тяжёлых схем > 16 КиБ).
2. **`execute(plan, dry_run, approval_id)`** — выполнение декларативных многошаговых планов (`$ref`, `$template`, `for_each`, `when`, `on_error`) на стороне сервера за **1 LLM-раунд**, с режимом репетиции **`dry_run`** и контуром подтверждения человеком (**HITL**).
3. **`save_action(...)`** — сохранение переиспользуемых бизнес-сценариев мерчанта (`$input`) прямо на сервере, чтобы любой другой подключённый агент сразу находил и вызывал их.

---

## Быстрый тест для жюри (30 секунд)

Публичный стенд развёрнут на **Dokploy** (актуальная сборка обновляется при каждом деплое ветки):

| Ресурс | Адрес | Назначение |
| --- | --- | --- |
| **Веб-дашборд (5 разделов)** | [https://yookassa.ruka.me](https://yookassa.ruka.me) | Обзор, каталог инструментов, песочница `Dry-Run`, мастер агентов RBAC, HITL и аудит |
| **MCP Endpoint (Streamable HTTP)** | `https://yookassa.ruka.me/mcp` | Подключение Cursor, Claude Desktop, VS Code, локальных LLM и CLI-агента |
| **Скачиваемый Agent Skill** | [https://yookassa.ruka.me/skill](https://yookassa.ruka.me/skill) | Инструкция `SKILL.md` для агентов (`curl -fsS https://yookassa.ruka.me/skill -o SKILL.md`) |
| **Проверка готовности (Health)** | [https://yookassa.ruka.me/ready](https://yookassa.ruka.me/ready) | Readiness-проба контейнера и число загруженных инструментов |
| **Входящие вебхуки ЮKassa** | `https://yookassa.ruka.me/webhooks/yookassa` | Приём событий ЮKassa с проверкой секрета, CIDR и авто-запуском сценариев |

### Подключение за 15 секунд (Cursor / Claude Desktop / VS Code)

Выпустите персональный Bearer-токен с нужной ролью (`analyst`, `support` или `admin`) в разделе **«Агенты и доступы»** дашборда и добавьте блок в `mcp.json`:

```json
{
  "mcpServers": {
    "yoogate-yookassa": {
      "url": "https://yookassa.ruka.me/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_TOKEN>"
      }
    }
  }
}
```

### 3 готовых промпта для проверки жюри

1. **Сверка платежей и фискальных чеков за 1 план (Read-Only, подходит даже для роли `analyst`):**
   > «Через `search` найди инструменты списка платежей и фискальных чеков официального MCP ЮKassa, затем за один вызов `execute` получи последние 5 успешных платежей и связанные с ними чеки 54-ФЗ, и сведи всё в таблицу: ID, сумма, статус чека.»

2. **Платёж с чеком 54-ФЗ и сохранением карты / автоплатёж (Official MCP `/hackathon`):**
   > «Создай тестовый платёж на 1 490.00 RUB с фискальным чеком по 54-ФЗ (товар «Подписка YooGate Pro», НДС без НДС, email `buyer@example.com`) и флагом `save_payment_method: true`, верни ссылку на оплату и объясни, как повторить списание по `payment_method_id` для автоплатежа.»

3. **Безопасный возврат через `dry_run` + HITL (демонстрация защитного контура):**
   > «Сначала сделай репетицию (`dry_run: true`) возврата 500.00 RUB с чеком 54-ФЗ по последнему успешному платежу и покажи сводку последствий. После моего подтверждения отправь боевой `execute` — если сработает HITL, выдай `approval_id`, чтобы я одобрил операцию в дашборде `/ui`.»

---

## Простым языком: как это работает и зачем нужен OpenAPI

- **Что такое `specs/yookassa.yaml`?** Это **внешняя официальная OpenAPI-спецификация REST API v3 ЮKassa** (36 операций), а *не* внутренняя схема FastAPI самого шлюза. Шлюз читает её на лету и компилирует операции в каталог инструментов в памяти — без генерации кода и без ручного переписывания обёрток под каждый новый метод.
- **Как отслеживаются изменения (SHA-256 и `watcher.py`)?** Фоновый процесс `CatalogManager` (`gateway/watcher.py`) периодически проверяет источник спецификации: по HTTP с поддержкой кэширования **`ETag` / `If-Modified-Since` (`304 Not Modified`)** или по локальному файлу. Изменения определяются по **SHA-256 хэшу** сырых байтов. При обновлении спецификация перекомпилируется в отдельном потоке и атомарно подменяется под `Lock` — **без перезапуска сервера** и без потери рабочего каталога при ошибке парсинга.
- **Зачем нужен Dynamic OpenAPI Overlay (`/openapi/custom`)?** Если у мерчанта появился собственный внутренний эндпоинт или ЮKassa выпустила новый метод, которого ещё нет в базовом YAML, разработчик может добавить его через API или UI в файл `_openapi_overlay.json` — оверлей поверх базовой спецификации мгновенно станет доступен всем агентам и переживёт обновление базового файла.

---

## Граница ответственности: Official MCP (9) vs REST API v3 (27 доп. из 36)

YooGate **не заменяет** официальный MCP ЮKassa, а **усиливает его**: объединяет оба слоя в единый управляемый каталог с **жёстким приоритетом Official MCP** над дублирующимися операциями REST API v3.

| Слой | Источник | Инструменты / возможности | Когда используется |
| --- | --- | --- | --- |
| **Official MCP ЮKassa** *(приоритет)* | `https://mcp.yookassa.ru/hackathon` (`source: "upstream_mcp"`) | **9 инструментов**: `create_payment` (+ чек 54-ФЗ + `save_payment_method`/автоплатёж), `get_payment`, `get_payments_list`, `create_invoice` (+ чек), `get_invoice`, `create_refund` (+ чек), `get_refund`, `get_refunds_list`, `get_receipts` | **По умолчанию** для всех базовых сценариев платежей, счетов, чеков, возвратов и подписок |
| **REST API v3 ЮKassa** *(расширение)* | `specs/yookassa.yaml` + Overlay (`source: "openapi"`) | **36 операций OpenAPI**, из которых **27 уникальных дополнительных методов**: двухстадийные `capture` и `cancel` платежа, массовые выплаты (`payouts`, `payouts/search` с `deepObject`), безопасные сделки (`deals`), персональные данные (`personal_data`), самозанятые (`self_employed`), управление вебхуками (`/webhooks`), настройки магазина (`/me`), `payment_methods` | Когда бизнесу нужны корпоративные и интеграционные сценарии за пределами 9 базовых инструментов MCP |
| **Кастомные действия и паки** | `save_action(...)`, `gateway/packs.py` (`source: "custom"`) | Многошаговые бизнес-сценарии мерчанта и 1-клик пакеты (`yookassa_hackathon_pro`, `yookassa_pro`, `yookassa_sandbox_mcp`, `shop_starter`) | Повторяемые цепочки (например, «аудит платежа + чеки + возвраты» или «сверка счёта») за 1 вызов |

---

## Архитектура и карта ролей

<p align="center">
  <img src="docs/assets/architecture.svg" alt="Архитектура YooGate MCP" width="100%"/>
</p>

<p align="center">
  <img src="docs/assets/roles.svg" alt="Карта ролей YooGate MCP" width="100%"/>
</p>

### 5 разделов веб-интерфейса `/ui` (светлый минимализм ЮKassa)

Интерфейс построен как единый центр управления для мерчанта, интегратора и администратора стенда:

1. **Обзор (Дашборд)** — агрегированная сводка (`GET /api/dashboard`): экономия токенов и сэкономленные LLM-раунды, статус Official MCP и OpenAPI (SHA-256), быстрый выбор аккаунта мерчанта и индикация `DEMO_MODE`.
2. **Инструменты и паки** — единый каталог **Official MCP (9) + REST API v3 (36) + Custom**, инспектор схем и байт/токенов, конструктор OpenAPI Overlay и установка готовых бизнес-паков в 1 клик (включая **`yookassa_hackathon_pro`** под 9 инструментов `/hackathon`).
3. **Песочница (`Plan DSL` + `Dry-Run`)** — интерактивный запуск планов и кастомных действий с режимом репетиции `dry_run: true`: до реального списания/возврата показывает карточку последствий (`affected_ids`, `planned_mutations`, `total_amount_minor`, `would_require_approval`).
4. **Агенты и доступы (RBAC)** — управление встроенными (`analyst`, `support`, `admin`) и кастомными ролями с лимитом суммы, выпуск/отзыв Bearer-токенов, готовый JSON-конфиг для Cursor/Claude и кнопка скачивания `SKILL.md`.
5. **Безопасность и аудит (HITL + Вебхуки)** — очередь подтверждений рискованных операций («Одобрить» / «Отклонить»), настройка порога суммы HITL, правила и симулятор вебхуков ЮKassa, сквозной журнал аудита по ролям и аккаунтам.

Подробное описание модулей, диаграммы последовательности и модель угроз — в [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), справочник формата планов — в [docs/PLAN_DSL.md](docs/PLAN_DSL.md), питч и ответы на вопросы жюри — в [docs/PITCH.md](docs/PITCH.md).

---

## Воспроизводимый бенчмарк экономии токенов

Бенчмарк запускается локально без внешних API-ключей и без `fastmcp` (нужен только Python 3 и `PyYAML`):

```bash
python3 scripts/benchmark_tokens.py
# Машиночитаемый JSON-отчёт:
python3 scripts/benchmark_tokens.py --json
```

> **Методика подсчёта:** используется та же детерминированная BPE-эвристика, что и в рантайм-телеметрии [`gateway/metrics.py`](gateway/metrics.py) (**это аналитическая эвристика, а не `tiktoken`**): ~4 латинских/цифровых символа или ~2 кириллических символа на токен, групповая пунктуация JSON (1..3 символа) = 1 токен; OpenAPI `$ref` развёрнуты в `$defs` аналогично [`gateway/compiler.py`](gateway/compiler.py).

### 1. Накладные расходы `tools/list` на 1 LLM-раунд

| Вариант каталога | Инструментов | UTF-8 байт | Токенов / раунд | Экономия YooGate / раунд |
| --- | ---: | ---: | ---: | ---: |
| Официальный MCP ЮKassa (`/hackathon`) | 9 | 17 646 | 5 372 | −3 957 (−73.7%, 3.8×) |
| REST API v3 ЮKassa (`specs/yookassa.yaml`, `$ref`→`$defs`) | 36 | 283 785 | 88 523 | −87 108 (−98.4%, 62.56×) |
| **Полный объединённый каталог (MCP + REST v3)** | **45** | **301 430** | **93 895** | **−92 480 (−98.5%, 66.36×)** |
| **YooGate MCP (`search`, `execute`, `save_action`)** | **3** | **4 240** | **1 415** | базовый уровень |

### 2. Сессия из 15 шагов API (с учётом ответов `search`: +3 379 токенов)

| Сценарий | LLM-раундов | Токенов на схемы + `search` | Чистая экономия vs 45 инструментов |
| --- | ---: | ---: | ---: |
| Наивный MCP (45 инструментов, 1 вызов = 1 раунд) | 15 | 1 408 425 | 0 (0%) |
| Наивный OpenAPI MCP (36 инструментов, 1 вызов = 1 раунд) | 15 | 1 327 845 | — |
| YooGate MCP (без объединения в Plan DSL, 15 раундов + `search`) | 15 | 24 604 | −1 383 821 (−98.3%) |
| **YooGate MCP + Plan DSL (2 `search` + 5 пакетных `execute`)** | **7** | **13 284** | **−1 395 141 (−99.1%)** |

> Для сравнения: одна только операция `post_payments` из `specs/yookassa.yaml` после раскрытия `$ref` занимает **74 831 байт (23 315 токенов)** — это в **16.5 раз** тяжелее всего `tools/list` YooGate целиком.

### Локальный A/B-тест на открытой модели `Qwen3.5-9B`

*Источник данных: внутренний локальный прогон команды на `llama-server` (`Vulkan0`, `--temp 0.35 --seed 17`), 4 естественных запроса на русском без подсказок имён инструментов (P1: чек по `demo-1` с `$ref`; P2: создать платёж + вернуть чек; P3: пакетная выгрузка чеков `for_each`; P4: условный `capture` через `when`).*

| Модель и режим поиска | Ошибки синтаксиса в `search` | Попытки вызова `execute` | Результат в API (реальные действия) |
| --- | --- | --- | --- |
| `Qwen3-4B-Instruct-2507` (только `code`) | 4 ошибки Monty | 0 из 4 | 0 из 4 (модель выводила план текстом) |
| `Qwen3-4B-Instruct-2507` (гибридный `search`) | 0 | 3 из 4 | 1 из 4 (P2 создан в API) |
| **`Qwen3.5-9B (Q3_K_S)` (гибридный `search`)** | **0** (1 `KeyError` на ЮKassa) | **4 из 4** | **3 из 4** (P1 `$ref`, P2 платёж, P4 `when` + `capture` за 11.8 с) |

На полной спецификации ЮKassa (36 операций) `Qwen3.5-9B` через `search(tag=...)` безошибочно нашла `post_payments` (`/payments`) и `get_payouts_search` (`/payouts/search`), тогда как наивный каталог в **88 523 токена** вообще не помещается в типовое контекстное окно локальной 9B-модели.

---

## Безопасность и готовность к продакшену

- **Полная изоляция ключей ЮKassa**: `REST_BASIC_AUTH_USER` / `REST_BASIC_AUTH_PASSWORD` и `UPSTREAM_MCP_TOKEN` подставляются исключительно на уровне исходящих HTTP-заголовков шлюза (`gateway/registry.py`, `gateway/upstream.py`). Они никогда не попадают в контекст LLM, ответы инструментов, песочницу Monty или логи.
- **SHA-256 хэши токенов агентов**: выпущенные Bearer-токены (`yk_mcp_...`) хранятся в SQLite (`gateway.db`) в виде **SHA-256 хэшей** (`_by_token_hash`); сам токен отображается администратору ровно один раз при создании.
- **RBAC с runtime-проверкой сумм**: роли (`analyst`, `support`, `admin`, кастомные роли) ограничивают допустимые HTTP-методы, теги, инструменты и максимальную сумму операции `max_amount_minor` — проверка выполняется как до запуска плана, так и **в runtime** после раскрытия динамических ссылок `$ref` / `$item`.
- **HITL с защитой от гонки (TOCTOU)**: рискованные операции (возвраты, отмены, выплаты, `DELETE`, суммы ≥ `APPROVAL_AMOUNT_THRESHOLD`) перехватываются с фиксацией SHA-256 хэша плана (`plan_hash`). Подтверждение выполняется через атомарный переход состояний **`pending → approved → executing → executed`**, что исключает повторное списание при конкурентных запросах.
- **`DuplicateGuard` + `Idempotence-Key`**: автоматическая генерация UUID v4 в заголовке `Idempotence-Key` для 14 мутирующих операций ЮKassa + скользящее окно дедупликации (`DEDUP_WINDOW_SECS`) защищают от двойного вызова при ретраях модели.
- **Защита вебхуков и прокси**: `POST /webhooks/yookassa` поддерживает проверку `WEBHOOK_SECRET`, официальных CIDR-подсетей ЮKassa (`WEBHOOK_ALLOWED_CIDRS=yookassa`) и корректное извлечение клиентского IP за Cloudflare / обратным прокси (`X-Forwarded-For` и `CF-Connecting-IP` от доверенных TCP-пиров), а также rate-limiter (`RATE_LIMIT_RPM`).
- **Режим публичного стенда (`DEMO_MODE`)** и **мультиаккаунтность (`gateway/accounts.py`)**: позволяют жюри и мерчантам изолированно тестировать свои кастомные действия, агентов и метрики под разными никами без риска повредить чужое окружение.
- **Изоляция Code Mode и защита от SSRF**: Python-выражения в `search(code=...)` выполняются в отдельном процессе `AsyncMonty` (лимиты: 4 КиБ кода, 250 мс CPU, 16 МиБ RAM, без сети и ФС); исходящие REST-запросы идут строго на `REST_BASE_URL` с `follow_redirects=False` и блокировкой `BLOCKED_HEADERS`.

---

## Локальный запуск и деплой на Dokploy / VPS

### 1. Локальная установка и запуск (Python 3.12+ / `uv`)

```bash
# Клонирование и установка зависимостей (через uv или стандартный venv)
uv sync
# или через pip:
# python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"

# Скопируйте шаблон переменных и при необходимости задайте токен хакатонного MCP
cp .env.example .env
```

Быстрая самодостаточная демонстрация всех сценариев без LLM-ключа:

```bash
uv run python -m scripts.demo
# или: make demo
```

Запуск шлюза с официальной спецификацией ЮKassa (36 операций) и подключением к хакатонному MCP (`https://mcp.yookassa.ru/hackathon`):

```bash
OPENAPI_SOURCE=specs/yookassa.yaml \
REST_BASE_URL=https://api.yookassa.ru/v3 \
UPSTREAM_MCP_URL=https://mcp.yookassa.ru/hackathon \
UPSTREAM_MCP_TOKEN=<YOUR_UPSTREAM_MCP_TOKEN> \
REQUIRE_APPROVAL=true \
uv run uvicorn gateway.main:app --host 127.0.0.1 --port 8000
```

После запуска откройте `http://127.0.0.1:8000/ui`.

Запуск модульных и интеграционных тестов:

```bash
uv run pytest -v
# или: make test
```

### 2. Деплой на Dokploy (единый домен на порту `8000`)

Для развёртывания в **Dokploy** подготовлен файл `docker-compose.dokploy.yml`:
- Один сервис `gateway` слушает порт **`8000`**, на который Traefik/Dokploy направляет публичный HTTPS-домен (в нашем стенде — `https://yookassa.ruka.me`).
- Персистентный том `/data` хранит SQLite WAL (`gateway.db`), кастомные действия (`custom_actions/*.json`), OpenAPI Overlay (`_openapi_overlay.json`) и правила вебхуков.
- Встроенный `HEALTHCHECK` проверяет `GET /ready`.
- По умолчанию в Compose включён `DEMO_MODE`, REST направлен на loopback, а официальный MCP отключён. Для подключения ЮKassa задайте `REST_BASE_URL` и/или `UPSTREAM_MCP_URL` с соответствующими ключами через Environment в Dokploy.
- Uvicorn запускается с `--no-proxy-headers`. Если нужны исходные IP за Traefik, задайте IP или CIDR доверенного прокси в `TRUSTED_PROXIES` и настройте прокси на очистку входящих forwarded-заголовков.

### 3. Деплой готового образа GHCR на VPS (`deploy/vps/`)

Для классического VPS за отдельным Nginx/Cloudflare в каталоге [`deploy/vps/`](deploy/vps/) лежат готовые файлы:
- [`deploy/vps/docker-compose.ghcr.yml`](deploy/vps/docker-compose.ghcr.yml) — запуск read-only контейнера (`no-new-privileges`, `cap_drop: ALL`) из GHCR на `127.0.0.1:8000` с сетью `yookassa_frontend`.
- [`deploy/vps/update.sh`](deploy/vps/update.sh) — обновление образа и перезапуск контейнера одной командой.
- [`deploy/nginx-yookassa-mcp.conf`](deploy/nginx-yookassa-mcp.conf) и [`deploy/deploy.sh`](deploy/deploy.sh) — альтернативный скрипт локальной сборки с конфигом HTTPS Nginx (подробности в [docs/PRODUCTION_ARCHITECTURE.md](docs/PRODUCTION_ARCHITECTURE.md)).

### Основные переменные окружения

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `OPENAPI_SOURCE` | `http://127.0.0.1:8001/openapi.json` | URL (`http/https`) или путь к локальному YAML/JSON OpenAPI (например, `specs/yookassa.yaml`) |
| `REST_BASE_URL` | `http://127.0.0.1:8001` | Базовый URL целевого REST API (`https://api.yookassa.ru/v3`), редиректы отключены |
| `OPENAPI_POLL_INTERVAL` | `5.0` | Интервал фоновой проверки OpenAPI в секундах (`0` — отключить) |
| `UPSTREAM_MCP_URL` | — | URL официального MCP ЮKassa (`https://mcp.yookassa.ru/hackathon`) |
| `UPSTREAM_MCP_TOKEN` | — | Bearer-токен для `UPSTREAM_MCP_URL` (изолирован от LLM и логов) |
| `UPSTREAM_MCP_PREFIX` | — | Опциональный префикс имён инструментов официального MCP |
| `REQUIRE_APPROVAL` | `false` | Включить контур подтверждения человеком (HITL) |
| `APPROVAL_AMOUNT_THRESHOLD` | `10000` | Порог суммы в копейках для обязательного HITL-подтверждения |
| `DEMO_MODE` | `false` | Безопасный публичный режим стенда для демонстрации |
| `AGENT_TOKENS` | — | Статические ключи агентов `name:token=role`; непустое значение включает `strict_auth=true` |
| `ADMIN_API_KEY` | — | Ключ администратора (`X-Admin-Key`) для управляющих эндпоинтов |
| `DATA_DIR` | — | Каталог персистентности (`/data` → SQLite WAL `gateway.db`, `custom_actions/`) |
| `WEBHOOK_SECRET` | — | Секрет для проверки входящих вебхуков `POST /webhooks/yookassa` |
| `WEBHOOK_ALLOWED_CIDRS` | — | Разрешённые подсети вебхуков (`yookassa` разворачивается в официальные CIDR ЮKassa) |
| `STRICT_AGENT_AUTH` | `false` | Требовать ключ агента на MCP вне `DEMO_MODE` |
| `CORS_ALLOW_ORIGINS` | — | Разрешённые CORS origin через запятую |
| `TRUSTED_PROXIES` | — | IP и CIDR доверенных TCP-пиров через запятую для обработки `X-Forwarded-For` и `CF-Connecting-IP` |
| `TRUST_PROXY_HEADERS` | `false` | При отсутствии `TRUSTED_PROXIES` включает обработку proxy-заголовков от loopback и приватных сетей |
| `RATE_LIMIT_RPM` | `0` | Лимит запросов/мин на `/mcp`, `/api/*`, `/webhooks/yookassa` |
| `DEDUP_WINDOW_SECS` | `0` | Окно `DuplicateGuard` (в секундах) против повторных мутаций |
| `REST_BASIC_AUTH_USER` / `PASSWORD` | — | Учётные данные `shopId` / секретный ключ ЮKassa для REST API v3 |

---

## Скриншоты интерфейса

> Раздел для финальных скриншотов живого стенда `https://yookassa.ruka.me/ui` после деплоя на Dokploy.

<!-- TODO: после финального деплоя на https://yookassa.ruka.me добавить скриншоты в docs/assets/screens/ -->
<!--
| Обзор и экономия токенов | Каталог Official MCP + OpenAPI |
| --- | --- |
| ![Обзор](docs/assets/screens/01-dashboard.png) | ![Каталог](docs/assets/screens/02-catalog.png) |

| Песочница Plan DSL и Dry-Run | Мастер агентов RBAC и очередь HITL |
| --- | --- |
| ![Песочница](docs/assets/screens/03-sandbox-dry-run.png) | ![Агенты и HITL](docs/assets/screens/04-agents-hitl.png) |
-->

---

## Структура проекта

```text
yookassa-mcp-gateway/
├── gateway/
│   ├── main.py          # FastMCP (/mcp), HTTP API (/api/dashboard, /ready, /skill, /webhooks)
│   ├── config.py        # Конфигурация из окружения, DEMO_MODE и заголовки авторизации
│   ├── compiler.py      # Парсинг OpenAPI 3.0/3.1 и компиляция 36/36 операций в память
│   ├── watcher.py       # CatalogManager, фоновый polling (ETag/SHA-256) и OpenAPI Overlay
│   ├── upstream.py      # Streamable HTTP мост к официальному MCP ЮKassa (/hackathon)
│   ├── registry.py      # Единый реестр инструментов, ретраи GET, DuplicateGuard
│   ├── codemode.py      # Гибридный поиск: серверные фильтры/regex + песочница Monty
│   ├── executor.py      # Процессор планов Plan DSL ($ref, for_each, when) и Dry-Run
│   ├── actions.py       # Хранилище (ActionStore) кастомных действий продавца
│   ├── accounts.py      # Реестр аккаунтов мерчантов (изоляция сценариев и метрик)
│   ├── scopes.py        # RBAC-роли, SHA-256 хэши токенов (_by_token_hash), лимиты сумм
│   ├── policy.py        # Политика рисков HITL и атомарная очередь подтверждений
│   ├── packs.py         # 1-клик бизнес-паки (yookassa_hackathon_pro, yookassa_pro, ...)
│   ├── webhooks.py      # Правила и движок авто-запуска по вебхукам ЮKassa
│   ├── storage.py       # SQLite WAL персистентность (/data/gateway.db)
│   ├── security.py      # X-Admin-Key, CIDR/CF-Connecting-IP вебхуков, rate-limiter
│   ├── metrics.py       # Детерминированная телеметрия экономии токенов по аккаунтам
│   └── ui/index.html    # Веб-дашборд (5 разделов в стиле ЮKassa)
├── skills/
│   └── yookassa-mcp-gateway/
│       └── SKILL.md     # Готовый Agent Skill (отдаётся через GET /skill и gateway://skill)
├── scripts/
│   ├── benchmark_tokens.py  # Автономный воспроизводимый бенчмарк экономии токенов
│   └── demo.py              # Самодостаточная демонстрация всех сценариев без LLM
├── specs/
│   └── yookassa.yaml    # Внешняя спецификация REST API v3 ЮKassa (36 операций)
├── agent/
│   └── main.py          # CLI-агент (OpenAI-compatible + MCP Client, REPL, --verbose)
├── mock_api/
│   └── main.py          # Локальный демо-API с динамическими маршрутами для тестов
├── deploy/
│   ├── vps/             # Готовый docker-compose.ghcr.yml и update.sh для VPS
│   ├── deploy.sh        # Скрипт сборки и запуска на сервере
│   └── nginx-yookassa-mcp.conf
├── docs/
│   ├── assets/          # SVG-баннер, схема архитектуры и карта ролей в стиле ЮKassa
│   ├── ARCHITECTURE.md  # Внутренняя архитектура модулей и модель безопасности
│   ├── PLAN_DSL.md      # Справочник декларативных планов execute(plan)
│   ├── PITCH.md         # Сценарий 3-минутного питча, структура 10 слайдов и Q&A жюри
│   └── PRODUCTION_ARCHITECTURE.md
├── tests/               # Модульные и интеграционные тесты (pytest)
├── Dockerfile           # Multi-stage образ (non-root + HEALTHCHECK /ready)
├── docker-compose.yml   # Локальный Docker-запуск
├── LICENSE              # MIT License
└── Makefile
```

---

## Лицензия

Проект распространяется под лицензией [MIT](LICENSE) (`Copyright (c) 2026 Team pencil / YooGate MCP`).
