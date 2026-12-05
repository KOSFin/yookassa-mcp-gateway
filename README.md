<p align="center">
  <img src="docs/assets/banner.png" alt="YooGate — безопасный MCP-шлюз для платежей ЮKassa" width="100%"/>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/ЮKassa_MCP_Hackathon-Трек_«Интегратор»-0070FF?style=flat-square" alt="Hackathon Track"/>
  <img src="https://img.shields.io/badge/Команда-pencil-111827?style=flat-square" alt="Team pencil"/>
  <img src="https://img.shields.io/badge/tools%2Flist-45_%E2%86%92_3_(98%2C3%25_экономии)-059669?style=flat-square" alt="Token savings"/>
  <img src="https://img.shields.io/badge/MCP-Streamable_HTTP-0070FF?style=flat-square" alt="MCP Streamable HTTP"/>
  <img src="https://img.shields.io/badge/License-MIT-5B6573?style=flat-square" alt="MIT License"/>
</p>

**YooGate** — программируемый MCP-шлюз поверх **Official MCP ЮKassa** (`https://mcp.yookassa.ru/hackathon`) и **REST API v3 ЮKassa**. Агент видит 3 метаинструмента вместо 45 схем, ключи магазина остаются на сервере, а возвраты и крупные суммы проходят через репетицию `dry_run` и подтверждение человеком (HITL).

Команда **`pencil`**, трек «Интегратор», хакатон «Агентизация платежей с MCP ЮKassa». Независимый проект, не является официальным сервисом ЮKassa / ООО НКО «ЮМани».

## Цифры живого стенда

Источник: `GET https://yookassa.ruka.me/api/dashboard` (поле `metrics.comparison`).

| Метрика | Без шлюза | YooGate |
| --- | ---: | ---: |
| Инструментов в контексте LLM | 45 (9 Official MCP + 36 REST API v3) | **3** (`search`, `execute`, `save_action`) |
| Токенов `tools/list` на 1 ход | 102 066 | **1 692** (**98,3% экономии**) |
| Байт `tools/list` на 1 ход | 329 930 | **5 016** |

Офлайн-замер воспроизводится без сети и ключей: `python3 scripts/benchmark_tokens.py` считает по статическому снимку схем Official MCP и `specs/yookassa.yaml` (**93 892 → 1 415 ток., 98,5%**). Цифры отличаются от стенда, потому что стенд берёт живой `tools/list` с `/hackathon` и реальные схемы трёх метаинструментов FastMCP. Токены оцениваются детерминированной BPE-эвристикой из [`gateway/metrics.py`](gateway/metrics.py), это не `tiktoken`.

> **Находка.** В документации хакатона инструменты списков называются `get_payments_list` и `get_refunds_list`, а живой `tools/list` на `https://mcp.yookassa.ru/hackathon` отдаёт `get_payments` и `get_refunds`. Шлюз резолвит оба варианта имён динамически ([`gateway/registry.py`](gateway/registry.py), `upstream_tool_name`), поэтому демо-планы, паки и карта покрытия REST ↔ MCP работают при любой версии сервера.

## Быстрый тест (30 секунд)

| Ресурс | Адрес |
| --- | --- |
| Веб-кабинет | [https://yookassa.ruka.me](https://yookassa.ruka.me) |
| MCP (Streamable HTTP) | `https://yookassa.ruka.me/mcp` |
| Agent Skill | [https://yookassa.ruka.me/skill](https://yookassa.ruka.me/skill) |
| Готовность | [https://yookassa.ruka.me/ready](https://yookassa.ruka.me/ready) |

```json
{
  "mcpServers": {
    "yookassa-yoogate": {
      "url": "https://yookassa.ruka.me/mcp",
      "headers": { "Authorization": "Bearer <AGENT_TOKEN>" }
    }
  }
}
```

Без токена стенд работает в публичном `DEMO_MODE` с ролью `analyst`. Токен с нужной ролью выпускает администратор в разделе «Доступ и роли».

Промпты для проверки:

1. «Через `search` найди инструменты списка платежей и чеков Official MCP, затем одним `execute` получи 5 последних успешных платежей и их чеки 54-ФЗ и сведи в таблицу.»
2. «Создай тестовый платёж на 1 490 ₽ с чеком 54-ФЗ (email `buyer@example.com`) и `save_payment_method: true`, верни ссылку на оплату.»
3. «Сделай `dry_run` возврата 500 ₽ по последнему успешному платежу и покажи риски. Боевой возврат без одобрения оператора не проводи.»

## Интерфейс

Модульный веб-кабинет: [`gateway/ui/index.html`](gateway/ui/index.html) + [`styles.css`](gateway/ui/styles.css) + [`app.js`](gateway/ui/app.js), без сборщика и фреймворков.

- Дизайн-язык личного кабинета ЮKassa: серый сайдбар, белый лист контента, тестовый баннер, синяя кнопка справки. Мерчанту не нужно привыкать к новому интерфейсу.
- 10 разделов в трёх группах: «Операции» (Главная, Подтверждения HITL, Журнал), «Интеграция» (Подключение MCP, Инструменты, Сценарии, Песочница, Вебхуки), «Настройки» (Доступ и роли, О шлюзе и OpenAPI).
- Сворачиваемый сайдбар (`[`), поиск по каталогу (`/`), боковые шторки закрываются по `Escape`, учтён `prefers-reduced-motion`.
- 1-клик демо через `POST /api/demo/run`: поиск по каталогу и три сценария (возврат с HITL, платёж с чеком 54-ФЗ, гибридный план MCP + REST) в автономном `dry_run` без списаний.
- Симулятор вебхуков ходит в `POST /webhooks/simulate`: все подходящие правила выполняются только как `dry_run`, нужен ключ администратора.

| Главная — обзор и экономия токенов | Демо в один клик — возврат 2 500 ₽ с перехватом HITL |
| --- | --- |
| ![Главная с обзором и экономией токенов](docs/assets/ui-home.png) | ![Демо возврата 2 500 ₽ с перехватом HITL](docs/assets/ui-demo-hitl.png) |

| Каталог 45 инструментов — выдвижная шторка `yk_create_payment` закрывается по `Escape` | Готовые сценарии и пакет «ЮKassa Hackathon Pro» |
| --- | --- |
| ![Каталог инструментов с открытой шторкой yk_create_payment](docs/assets/ui-tools-drawer.png) | ![Готовые сценарии и пакет ЮKassa Hackathon Pro](docs/assets/ui-scenarios.png) |

YooGate — независимый проект команды `pencil` для хакатона, интерфейс повторяет дизайн-язык ЛК ЮKassa, но не является официальным сервисом.

## Архитектура

<p align="center">
  <img src="docs/assets/architecture.png" alt="Архитектура YooGate" width="100%"/>
</p>

| Слой | Источник | Что даёт |
| --- | --- | --- |
| Official MCP ЮKassa (приоритет) | `https://mcp.yookassa.ru/hackathon` | 9 инструментов: платежи с чеком 54-ФЗ и автоплатежом, счета, возвраты, чеки, списки `get_payments` / `get_refunds` |
| REST API v3 ЮKassa | [`specs/yookassa.yaml`](specs/yookassa.yaml) + Overlay | 36 операций, из них 27 не покрыты MCP: `capture` / `cancel`, выплаты, сделки, вебхуки, `/me`, самозанятые |
| Сценарии мерчанта | `save_action`, [`gateway/packs.py`](gateway/packs.py) | Многошаговые планы и 1-клик паки, доступные всем агентам магазина |

- `search` — фильтры и regex по единому каталогу плюс Code Mode в песочнице [Pydantic Monty](https://github.com/pydantic/monty).
- `execute` — декларативный Plan DSL (`$ref`, `$template`, `for_each`, `when`, `on_error`) за один LLM-раунд, режим `dry_run`, HITL. Справочник: [docs/PLAN_DSL.md](docs/PLAN_DSL.md).
- OpenAPI отслеживается по `ETag` и SHA-256 и перекомпилируется без перезапуска ([`gateway/watcher.py`](gateway/watcher.py)).

Подробно: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/PRODUCTION_ARCHITECTURE.md](docs/PRODUCTION_ARCHITECTURE.md), питч: [docs/PITCH.md](docs/PITCH.md).

## Безопасность

- Ключи ЮKassa (`REST_BASIC_AUTH_*`, `UPSTREAM_MCP_TOKEN`) подставляются только в исходящие запросы шлюза и не попадают в контекст LLM, ответы и логи.
- Токены агентов хранятся в SQLite только как SHA-256 хэши и показываются один раз при выпуске.
- RBAC (`analyst`, `support`, `admin`, кастомные роли) с лимитом суммы, который проверяется и до запуска, и в runtime после раскрытия `$ref` / `$item`.
- HITL фиксирует хэш плана и исполняет одобрение атомарно (`pending → approved → executing → executed`).
- Автоматический `Idempotence-Key` и окно дедупликации против двойных списаний.
- Вебхуки: `WEBHOOK_SECRET`, CIDR ЮKassa, доверенные прокси, rate limit. Симулятор `POST /webhooks/simulate` всегда работает в `dry_run`.
- Code Mode изолирован (4 КиБ кода, 250 мс CPU, 16 МиБ RAM, без сети и ФС); REST-запросы идут только на `REST_BASE_URL` без редиректов.

## Запуск

```bash
uv sync
cp .env.example .env
uv run pytest -q                 # тесты
python3 scripts/benchmark_tokens.py   # офлайн-бенчмарк
uv run python -m scripts.demo         # демонстрация без LLM
```

С официальной спецификацией и MCP хакатона:

```bash
OPENAPI_SOURCE=specs/yookassa.yaml \
REST_BASE_URL=https://api.yookassa.ru/v3 \
UPSTREAM_MCP_URL=https://mcp.yookassa.ru/hackathon \
UPSTREAM_MCP_TOKEN=<UPSTREAM_MCP_TOKEN> \
REQUIRE_APPROVAL=true \
uv run uvicorn gateway.main:app --host 127.0.0.1 --port 8000
```

Деплой: [`docker-compose.dokploy.yml`](docker-compose.dokploy.yml) для Dokploy (один сервис на порту `8000`, том `/data`, `HEALTHCHECK /ready`) и [`deploy/vps/`](deploy/vps/) для VPS из образа GHCR.

| Переменная | Назначение |
| --- | --- |
| `OPENAPI_SOURCE` / `REST_BASE_URL` | Спецификация OpenAPI и базовый URL REST API |
| `UPSTREAM_MCP_URL` / `UPSTREAM_MCP_TOKEN` / `UPSTREAM_MCP_PREFIX` | Official MCP ЮKassa |
| `REQUIRE_APPROVAL` / `APPROVAL_AMOUNT_THRESHOLD` | HITL и порог суммы в копейках |
| `DEMO_MODE` / `ADMIN_API_KEY` / `AGENT_TOKENS` | Публичный режим, ключ администратора, статические ключи агентов |
| `WEBHOOK_SECRET` / `WEBHOOK_ALLOWED_CIDRS` | Проверка входящих вебхуков (`yookassa` — официальные CIDR) |
| `TRUSTED_PROXIES` / `RATE_LIMIT_RPM` / `DEDUP_WINDOW_SECS` | Прокси, лимит запросов, окно дедупликации |
| `DATA_DIR` | Персистентность (SQLite WAL, сценарии, Overlay, правила вебхуков) |

## Структура

```text
gateway/
  main.py        FastMCP /mcp и HTTP API (/api/dashboard, /api/demo/run, /webhooks, /skill)
  compiler.py    OpenAPI 3.0/3.1 → каталог инструментов
  watcher.py     Фоновое обновление OpenAPI и Overlay
  upstream.py    Мост к Official MCP ЮKassa
  registry.py    Единый реестр, резолв имён MCP, DuplicateGuard
  executor.py    Plan DSL и dry_run
  policy.py      HITL и очередь подтверждений
  scopes.py      RBAC и хэши токенов
  webhooks.py    Правила вебхуков и симулятор
  ui/            index.html + styles.css + app.js
skills/yookassa-mcp-gateway/SKILL.md   Agent Skill (GET /skill)
scripts/benchmark_tokens.py            Офлайн-бенчмарк токенов
specs/yookassa.yaml                    REST API v3 ЮKassa (36 операций)
tests/                                 pytest
```

## Лицензия

[MIT](LICENSE). YooGate — независимый проект команды `pencil` для хакатона ЮKassa MCP, не является официальным сервисом ООО НКО «ЮМани».
