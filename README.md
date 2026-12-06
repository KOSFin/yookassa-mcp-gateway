<p align="center">
  <img src="docs/assets/banner.png" alt="YooGate — безопасный программируемый MCP-шлюз для платежей ЮKassa" width="100%"/>
</p>

<p align="center">
  <a href="https://yookassa.ruka.me/"><img src="https://img.shields.io/badge/Live_Demo-yookassa.ruka.me-0070FF?style=flat-square" alt="Live Demo yookassa.ruka.me"/></a>
  <img src="https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square" alt="Python 3.12+"/>
  <img src="https://img.shields.io/badge/FastMCP-3.x_(Streamable_HTTP)-0A2540?style=flat-square" alt="FastMCP 3"/>
  <img src="https://img.shields.io/badge/Pytest-65_tests-059669?style=flat-square" alt="Pytest"/>
  <img src="https://img.shields.io/badge/tools%2Flist-45_%E2%86%92_3_(98%2C3%25_экономии)-059669?style=flat-square" alt="Token savings 98.3%"/>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-5B6573?style=flat-square" alt="MIT License"/></a>
</p>

**YooGate MCP** — программируемый корпоративный MCP-шлюз поверх **Official MCP ЮKassa** (`https://mcp.yookassa.ru/hackathon`) и **REST API v3 ЮKassa** (`specs/yookassa.yaml`). Вместо 45 тяжёлых JSON-схем агент всегда видит ровно **3 метаинструмента** (`search`, `execute`, `save_action`), ключи магазина (`shopId`/`SecretKey` и `UPSTREAM_MCP_TOKEN`) остаются на сервере, а возвраты, отмены и крупные суммы проходят через репетицию `dry_run` и подтверждение человеком (**HITL**).

> Команда **`pencil`**, Трек 2 · **«Интегратор»**, хакатон «Агентизация платежей с MCP ЮKassa». Независимый open-source проект, не является официальным сервисом ЮKassa / ООО НКО «ЮМани».

---

## Содержание

### Разделы README
- [Метрики и экономия токенов](#метрики-и-экономия-токенов)
- [Быстрый тест для жюри (30 секунд)](#быстрый-тест-для-жюри-30-секунд)
- [Проведённые исследования и инженерные решения](#проведённые-исследования-и-инженерные-решения)
- [Сравнительная таблица решений](#сравнительная-таблица-решений)
- [Архитектура и безопасность](#архитектура-и-безопасность)
- [Стек технологий и инженерные решения](#стек-технологий-и-инженерные-решения)
- [Интерфейс и скриншоты](#интерфейс-и-скриншоты)
- [Соответствие критериям хакатона (100 баллов)](#соответствие-критериям-хакатона-100-баллов)
- [Локальный запуск и деплой](#локальный-запуск-и-деплой)
- [Структура репозитория](#структура-репозитория)

### Подробная документация (`docs/`)
- [**`docs/GUIDE.md`**](docs/GUIDE.md) — подробное руководство мерчанта, интегратора и администратора по всем 11 разделам кабинета, `simulate_role` в песочнице и подключению вебхуков в ЛК ЮKassa
- [**`docs/ARCHITECTURE.md`**](docs/ARCHITECTURE.md) — архитектура модулей, Plan DSL, Monty Code Mode, OpenAPI watcher и поток выполнения
- [**`docs/SECURITY.md`**](docs/SECURITY.md) — модель угроз, Zero Credential Exposure, SHA-256 токены, RBAC + runtime-проверка сумм, HITL TOCTOU, `DuplicateGuard`, прокси и вебхуки
- [**`docs/API_REFERENCE.md`**](docs/API_REFERENCE.md) — полный справочник всех HTTP и MCP эндпоинтов, env-переменных, кодов ошибок и примеров `curl`
- [**`docs/PLAN_DSL.md`**](docs/PLAN_DSL.md) — спецификация декларативных цепочек `execute` (`$ref`, `$template`, `for_each`/`$item`, `when`, `dry_run`)
- [**`docs/PITCH.md`**](docs/PITCH.md) — 10 слайдов презентации, посекундный 3-минутный скрипт выступления и 10 острых Q&A для жюри

---

## Метрики и экономия токенов

<p align="center">
  <img src="docs/assets/benchmark.png" alt="Сравнение расхода токенов tools/list: 45 инструментов без шлюза против 3 метаинструментов YooGate MCP" width="100%"/>
</p>

| Среда замера | Без шлюза (45 схем) | YooGate MCP (3 метаинструмента) | Экономия |
| --- | ---: | ---: | ---: |
| **Живой стенд, 1 ход** (`GET /api/dashboard`) | 102 066 ток. / 329 930 байт | **1 692 ток.** / **5 016 байт** | **98,3% (60,3×)** |
| **Офлайн-скрипт, 1 ход** (`scripts/benchmark_tokens.py`) | 93 892 ток. / 301 420 байт | **1 415 ток.** / **4 240 байт** | **98,5% (66,35×)** |
| **Против 9 инструментов Official MCP** (офлайн) | 5 369 ток. / 17 636 байт | **1 415 ток.** / **4 240 байт** | **73,6% (3,79×)** |
| **15-шаговая сессия + Plan DSL** (с учётом ответов `search`) | 1 408 380 ток. (15 раундов) | **13 279 ток.** (7 раундов) | **99,1% (−1 395 101 ток.)** |

> **Методология:** токены оцениваются детерминированной BPE-эвристикой из [`gateway/metrics.py`](gateway/metrics.py) (~4 латинских/цифровых или ~2 кириллических символа на токен), а **не** `tiktoken`, чтобы скрипт `python3 scripts/benchmark_tokens.py` работал полностью автономно без сети и словарей. Абсолютный объём UTF-8 байт объективен (`329 930 → 5 016` байт на стенде, `301 420 → 4 240` байт офлайн — сокращение в **65–71×**), поэтому порядок экономии ~98% сохраняется на любом токенизаторе.

---

## Быстрый тест для жюри (30 секунд)

Публичный стенд открывается без авторизации в безопасном `DEMO_MODE` (анонимный `/mcp` работает с ролью `analyst`, в кабинете доступно 1-клик демо и `dry_run` без риска списаний):

| Ресурс | Адрес | Что проверить |
| --- | --- | --- |
| **Веб-кабинет (11 разделов)** | [https://yookassa.ruka.me/](https://yookassa.ruka.me/) | Главная, 1-клик демо, split-песочница, каталог 45 инструментов |
| **MCP Streamable HTTP** | `https://yookassa.ruka.me/mcp` | Подключение из Cursor, Claude Desktop, VS Code |
| **Agent Skill (`SKILL.md`)** | [https://yookassa.ruka.me/skill](https://yookassa.ruka.me/skill) | Инструкция для LLM (также MCP-ресурс `gateway://skill`) |
| **Readiness-проба** | [https://yookassa.ruka.me/ready](https://yookassa.ruka.me/ready) | Статус компиляции OpenAPI и общего каталога |
| **Встроенная документация** | [https://yookassa.ruka.me/#docs](https://yookassa.ruka.me/#docs) | Справка по Plan DSL, 54-ФЗ, RBAC и вебхукам внутри UI |

### Готовые конфиги для MCP-клиентов

<details open>
<summary><strong>Cursor</strong> (<code>~/.cursor/mcp.json</code> или <code>.cursor/mcp.json</code>)</summary>

```json
{
  "mcpServers": {
    "yookassa-yoogate": {
      "url": "https://yookassa.ruka.me/mcp",
      "headers": {
        "Authorization": "Bearer <AGENT_TOKEN>"
      }
    }
  }
}
```

</details>

<details>
<summary><strong>Claude Desktop</strong> (<code>claude_desktop_config.json</code>)</summary>

```json
{
  "mcpServers": {
    "yookassa-yoogate": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://yookassa.ruka.me/mcp",
        "--header",
        "Authorization: Bearer <AGENT_TOKEN>"
      ]
    }
  }
}
```

</details>

<details>
<summary><strong>VS Code / GitHub Copilot</strong> (<code>.vscode/mcp.json</code>)</summary>

```json
{
  "servers": {
    "yookassa-yoogate": {
      "type": "http",
      "url": "https://yookassa.ruka.me/mcp",
      "headers": {
        "Authorization": "Bearer <AGENT_TOKEN>"
      }
    }
  }
}
```

</details>

> Без заголовка `Authorization` публичный стенд работает в роли `analyst` (только чтение). Токен с ролью `support` или `admin` выпускает администратор в разделе **«Доступ и роли» (`#access`)**.

### 3 промпта для быстрой проверки

1. **Гибрид Official MCP + REST API v3 (сверка платежей и настройки магазина `/me`, подходит для роли `analyst`):**
   > «Через `search` найди инструменты списка платежей Official MCP и чтения настроек магазина `get_me` из REST API v3, затем одним `execute` получи реквизиты магазина (`get_me`) и 5 последних успешных платежей с их чеками 54-ФЗ и сведи результат в таблицу.»
2. **Платёж с фискальным чеком 54-ФЗ и сохранением способа оплаты (Official MCP `/hackathon`):**
   > «Создай тестовый платёж на 1 490.00 RUB с чеком 54-ФЗ (позиция «Подписка YooGate Pro», НДС без НДС, email `buyer@example.com`) и флагом `save_payment_method: true`, верни ссылку на оплату и покажи, как повторить автоплатёж по `payment_method_id`.»
3. **Безопасный возврат 2 500 ₽ через `dry_run` + HITL:**
   > «Сделай репетицию (`dry_run: true`) возврата 2 500.00 RUB с чеком 54-ФЗ по последнему успешному платежу и покажи сводку рисков (`affected_ids`, `total_amount_minor`, `would_require_approval`). Затем отправь боевой `execute` — если сработает HITL, передай мне `approval_id` для подтверждения в веб-кабинете.»

---

## Проведённые исследования и инженерные решения

### 1. Разбор стоимости OpenAPI-схем ЮKassa (`python3 scripts/benchmark_tokens.py`)

Развёртывание локальных `$ref` в OpenAPI-спецификации REST API v3 ЮKassa ([`specs/yookassa.yaml`](specs/yookassa.yaml)) показало, что львиную долю контекста съедают всего 5 составных платёжных методов — одна только схема `post_payments` в **16,5 раз** тяжелее всего `tools/list` шлюза YooGate целиком:

| # | Операция REST API v3 ЮKassa | UTF-8 байт | Токенов | Во сколько раз тяжелее всего `tools/list` YooGate |
| :-: | --- | ---: | ---: | ---: |
| 1 | `post_payments` | 74 831 | 23 315 | **16,5×** |
| 2 | `post_refunds` | 38 267 | 11 776 | **8,3×** |
| 3 | `post_invoices` | 37 381 | 11 558 | **8,2×** |
| 4 | `post_payments_payment_id_capture` | 34 225 | 10 697 | **7,6×** |
| 5 | `post_receipts` | 33 778 | 10 434 | **7,4×** |

На 15-шаговой агентской сессии (с учётом `+3 374` токенов ответов `search`) наивный подход на 45 инструментах тратит **1 408 380** токенов только на схемы, YooGate без объединения шагов — **24 599** токенов (**−98,3%**), а **YooGate + Plan DSL** (2 `search` + 5 пакетных `execute`) — **13 279** токенов (**−99,1%**).

### 2. A/B-тест на слабой локальной LLM (`Qwen3.5-9B Q3_K_S` vs `Qwen3-4B`)

*Условия замера: локальный прогон команды на `llama-server` (`Vulkan0`, `--temp 0.35 --seed 17`), 4 естественных запроса на русском языке без подсказок имён инструментов: P1 — чек по `demo-1` (`$ref`), P2 — создать платёж на 3 500 коп. и вернуть чек, P3 — чеки всех успешных платежей (`for_each`), P4 — условный `capture` (`when`).*

| Модель и режим `search` | Ошибки синтаксиса в `search` | Попытки `execute` | Результат в API (с 1-го прогона) |
| --- | --- | :-: | --- |
| `Qwen3-4B-Instruct-2507` (только Code Mode `code`) | 4 ошибки Monty | 0 из 4 | 0 из 4 (модель выводила план текстом) |
| `Qwen3-4B-Instruct-2507` (гибридный `search`) | 0 | 3 из 4 | 1 из 4 (P2 создан в API) |
| **`Qwen3.5-9B (Q3_K_S)` (гибридный `search`)** | **0** *(1 `KeyError` на ЮKassa)* | **4 из 4** | **3 из 4** (P1 `$ref`, P2 платёж, P4 `when` + `capture` за 11,8 с) |

На полной 36-операционной спецификации ЮKassa (`specs/yookassa.yaml`) `Qwen3.5-9B` через `search(tag=...)` безошибочно нашла `post_payments` (`/payments`) и `get_payouts_search` (`/payouts/search`), тогда как наивный каталог в **88 523 токена** вообще не помещается в типовое контекстное окно локальной 9B-модели. Именно этот эксперимент доказал необходимость **гибридного `search`** (простые серверные фильтры по умолчанию + Code Mode для вырезки полей из тяжёлых схем) и режима `compact=True`.

### 3. Почему не «переписывать MCP вручную», OpenAPI и совместимость версий

- **`specs/yookassa.yaml` — это внешняя спецификация REST API v3 ЮKassa**, а *не* автосгенерированная схема FastAPI самого шлюза. Компилятор [`gateway/compiler.py`](gateway/compiler.py) собирает **36 из 36 операций** на лету в памяти: автоматически помечает 14 мутирующих ручек флагом `auto_idempotence=True` (подстановка UUID v4 в `Idempotence-Key`), поддерживает `style: deepObject` для `GET /payouts/search`, преобразует OpenAPI 3.0 `nullable: true` в JSON Schema Draft 2020-12 и изолирует несовместимые с Python regex-шаблоны в `x-original-pattern`.
- **Нулевой простой при обновлениях (`gateway/watcher.py`):** фоновый `CatalogManager` опрашивает OpenAPI по `ETag` / `Last-Modified` (`304 Not Modified`) и сравнивает **SHA-256** сырых байтов. Перекомпиляция идёт в отдельном потоке с атомарной заменой под `Lock`; при битой спецификации сохраняется прежний рабочий каталог.
- **Dynamic OpenAPI Overlay (`/openapi/custom`):** позволяет интегратору добавить новый метод ЮKassa или внутренний эндпоинт мерчанта в `_openapi_overlay.json` без правки кода и без перезапуска.
- **Динамическая совместимость версий MCP:** шлюз автоматически поддерживает оба формата имён списков (`get_payments` / `get_payments_list`, `get_refunds` / `get_refunds_list`), поэтому сценарии, паки и карта покрытия работают с любой версией сервера без ручных правок ([`gateway/registry.py`](gateway/registry.py)).

---

## Сравнительная таблица решений

| Критерий | Прямой REST API | Только Official MCP | Наивный OpenAPI → MCP | **YooGate MCP** |
| --- | --- | --- | --- | --- |
| Покрытие API ЮKassa | 36 методов REST v3 | 9 базовых методов (54-ФЗ, счета, возвраты) | 36 методов REST v3 | **45 методов** (9 Official MCP в приоритете + 27 уник. REST v3) |
| Размер `tools/list` / ход | Не применимо (код вручную) | ~5 369 токенов | ~88 523–102 066 токенов | **1 415–1 692 токена (98,3–98,5% экономии)** |
| Многошаговые цепочки за 1 LLM-раунд | Нет (ручной оркестратор) | Нет | Нет | **Да** (`Plan DSL`: `$ref`, `for_each`, `when`, `$template`) |
| Изоляция ключей `shopId`/`SecretKey` | На стороне клиента | На стороне MCP-сервера | Зависит от обёртки | **Да** (Zero Credential Exposure + SHA-256 токены агентов) |
| RBAC + runtime-лимиты сумм | Нет | Нет | Нет | **Да** (`analyst`/`support`/`admin` + кастомные роли + runtime check) |
| Репетиция `dry_run` + HITL (TOCTOU) | Нет | Нет | Нет | **Да** (impact summary + атомарный `approved → executing`) |
| Защита от дублей LLM | Ручной `Idempotence-Key` | Зависит от клиента | Нет | **Да** (авто-UUID + `DuplicateGuard` с in-flight lock) |
| Автообновление при изменении API | Переписывание клиента | Зависит от провайдера | Ручная перегенерация | **Да** (`ETag`/SHA-256 watcher + Dynamic Overlay) |
| Работа на локальных 9B-моделях | — | Частично | Не влезает в контекст | **Да** (проверено на `Qwen3.5-9B Q3_K_S`) |

---

## Архитектура и безопасность

<p align="center">
  <img src="docs/assets/architecture.png" alt="Архитектура YooGate MCP" width="100%"/>
</p>

<p align="center">
  <img src="docs/assets/security-flow.png" alt="Контур безопасности YooGate MCP: исходящие вызовы агента и входящие вебхуки" width="100%"/>
</p>

### Поток `Dry-Run` + `HITL` (защита от ошибочных списаний и TOCTOU)

```mermaid
sequenceDiagram
    participant A as "AI-агент (Bearer SHA-256)"
    participant GW as "YooGate MCP (/mcp)"
    participant SEC as "RBAC + HITL + DuplicateGuard"
    participant OP as "Оператор (Веб-кабинет)"
    participant YK as "Official MCP / REST API v3"

    A->>GW: execute(plan, dry_run=true)
    GW->>SEC: Проверка роли и симуляция мутаций
    SEC-->>A: Impact summary (affected_ids, total_amount_minor, risk_flags)
    A->>GW: execute(plan, dry_run=false)
    GW->>SEC: Рискованная операция (возврат / сумма >= порога)
    SEC-->>A: approval_required (approval_id + SHA-256 plan_hash)
    OP->>GW: POST /approvals/{id}/approve
    GW->>SEC: Атомарный переход pending -> approved -> executing (CAS)
    GW->>YK: Запрос с серверными ключами + авто-Idempotence-Key
    YK-->>GW: JSON-ответ ЮKassa
    GW-->>OP: status = executed + результат
```

Ключевые гарантии безопасности (подробно в [**`docs/SECURITY.md`**](docs/SECURITY.md)):
- **Zero Credential Exposure:** `REST_BASIC_AUTH_USER`/`PASSWORD` (`SecretKey`), `REST_BEARER_TOKEN` и `UPSTREAM_MCP_TOKEN` инжектируются только на исходящих запросах шлюза.
- **SHA-256 токены агентов:** в SQLite WAL и памяти хранятся только хэши (`_by_token_hash`), открытый ключ (`yk_mcp_...`) показывается один раз.
- **RBAC + runtime-проверка сумм:** лимит `max_amount_minor` проверяется статически и повторно в runtime после раскрытия `$ref`/`$template`/`$input`/`$item`; симуляция `simulate_role` в песочнице допускается **строго при `dry_run: true`**.
- **Вебхуки и периметр:** проверка `WEBHOOK_SECRET` (`hmac.compare_digest`), официальных CIDR ЮKassa (`WEBHOOK_ALLOWED_CIDRS=yookassa`), извлечение крайнего правого недоверенного хопа `X-Forwarded-For` / `CF-Connecting-IP` при Uvicorn `--no-proxy-headers`, безопасный `POST /webhooks/simulate` (всегда `dry_run: true`), path-traversal защита `GET /assets/*` + SVG sandbox CSP.

---

## Стек технологий и инженерные решения

| Технология | Роль в проекте | Почему выбрана именно она |
| --- | --- | --- |
| **Python 3.12+** | Основной runtime | Нативный `asyncio`, строгая типизация (`dataclasses`, `Pydantic v2`), быстрая экосистема для OpenAPI/JSON Schema и MCP. |
| **FastMCP 3.x** | MCP-сервер (`Streamable HTTP`) | Нативная поддержка `stateless_http=True`, `json_response=True`, MCP-ресурсов (`gateway://skill`) и совмещение с кастомными HTTP-маршрутами в одном ASGI-приложении. |
| **Pydantic Monty (`pydantic-monty`)** | Изоляция Code Mode (`search(code=...)`) | Rust-песочница подмножества Python без сети, ФС и `env`, с жёсткими аппаратными квотами (`0.25s` CPU, `16 MiB` RAM, `4 КиБ` кода) и пулом процессов (`MONTY_MAX_PROCESSES`). |
| **SQLite WAL** | Персистентность состояния (`/data/gateway.db`) | Нулевая операционная сложность (один контейнер без внешней БД), атомарные CAS-переходы HITL (`WHERE status = ?`), надёжное хранение SHA-256 токенов, ролей, метрик и логов. |
| **Vanilla HTML/CSS/JS** | Модульный веб-кабинет (`gateway/ui/`) | Нулевой бандлер и зависимости фронтенда, мгновенная загрузка, прозрачный аудит кода и готовность к встраиванию как раздел *Интеграция → ИИ-агенты* в ЛК ЮKassa. |
| **Uvicorn (`--workers 1 --no-proxy-headers`)** | ASGI-сервер в контейнере | Один воркер гарантирует консистентность in-memory блокировок (`ApprovalStore`, `DuplicateGuard`, `SlidingWindowRateLimiter`); `--no-proxy-headers` передаёт шлюзу реальный TCP-пир для защиты от XFF-спуфинга. |
| **Docker + Dokploy / Cloudflare** | Деплой и изоляция | Multi-stage образ, `appuser` (non-root), `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, встроенный `HEALTHCHECK /ready`, единый домен для UI, API и `/mcp`. |

---

## Интерфейс и скриншоты

Модульный веб-кабинет ([`gateway/ui/index.html`](gateway/ui/index.html) + [`styles.css`](gateway/ui/styles.css) + [`app.js`](gateway/ui/app.js)) включает **11 разделов** в трёх группах:
- **Операции:** Главная (`#home`), Подтверждения HITL (`#approvals`), Журнал (`#logs`).
- **Интеграция:** Подключение MCP (`#connect`), Инструменты (`#tools`), Сценарии (`#scenarios`), единая split-Песочница (`#sandbox` с `simulate_role` в `dry_run`), Вебхуки (`#webhooks` с мультиаккаунтным симулятором).
- **Настройки:** Доступ и роли (`#access`), О шлюзе и OpenAPI (`#about`), встроенная Документация (`#docs`).

> **Честное позиционирование дизайна:** YooGate — отдельный кабинет интегратора на собственном домене, осознанно выполненный в нативном дизайн-языке личного кабинета ЮKassa (сворачиваемый серый сайдбар `#F3F5F8`, белый лист контента `#FFFFFF`, кремовый тестовый баннер, шторки по `Escape`). Это даёт мерчанту нулевой порог входа и показывает готовность к нативному встраиванию в раздел *Интеграция → ИИ-агенты*. Знак YooGate собственный; это независимый проект команды **`pencil`**, а не официальный сервис ООО НКО «ЮМани».

| Главная — обзор, статус MCP/OpenAPI и экономия токенов | Подтверждения HITL |
| --- | --- |
| ![Главная с обзором и экономией токенов](docs/assets/ui-home.png) | ![Очередь подтверждений HITL](docs/assets/ui-approvals.png) |

| Каталог 45 инструментов — выдвижная шторка `yk_create_payment` (`Escape`) | Готовые сценарии и пакет «ЮKassa Hackathon Pro» |
| --- | --- |
| ![Каталог инструментов с открытой шторкой yk_create_payment](docs/assets/ui-tools-drawer.png) | ![Готовые сценарии и пакет ЮKassa Hackathon Pro](docs/assets/ui-scenarios.png) |

### Демонстрация в движении

| Сценарий | Скринкаст |
| --- | --- |
| **Dry-Run и контроль HITL.** Репетиция возврата 2 500 ₽ без списания при пороге подтверждения 1 000 ₽ и настройка политики в шторке. | ![Репетиция возврата и настройка политики HITL](gateway/ui/media/demo-hitl.gif) |
| **Симуляция ролей (RBAC).** «Аналитик» → 403, «Поддержка» с лимитом 500 ₽ → 403, «Администратор» → 200 с перехватом HITL. | ![Симуляция возврата под тремя ролями](gateway/ui/media/demo-sandbox-rbac.gif) |
| **Подключение за 1 минуту и каталог 45 операций.** Переключение между Cursor, Claude Desktop и VS Code, копирование конфигурации и инспектор `yk_create_payment`. | ![Подключение MCP-клиента и просмотр схемы операции](gateway/ui/media/demo-connect.gif) |

---

## Соответствие критериям хакатона (100 баллов)

| Блок критериев | Макс. балл | Как YooGate MCP закрывает критерии |
| --- | :-: | --- |
| **1. Бизнес и продукт** | **35** | Реальная боль интеграторов (102 066 токенов/ход + риск неконтролируемых возвратов); окупаемость с 1-й недели на экономии LLM-токенов; онбординг нового магазина < 10 мин; 1-клик бизнес-паки; мультиаккаунтность и модель Open-Core. |
| **2. Технологии** | **26** | Полная компиляция 36/36 операций `specs/yookassa.yaml` + приоритетный мост к Official MCP (9/9) с резолвом алиасов `get_payments`/`*_list`; Monty Code Mode; Plan DSL; авто-watcher `ETag`/SHA-256 + Overlay; модульная документация и 65 автотестов (`pytest`). |
| **3. MCP, агентность и автономность** | **20** | Программируемый MCP Streamable HTTP (`search`, `execute`, `save_action`, `gateway://skill`); 54-ФЗ + `save_payment_method` + автоплатежи + гибридный `capture`; автономное выполнение многошаговых планов и вебхук-триггеров с безопасным HITL для рисков. |
| **4. Презентация и демо** | **15** | Живой стенд [`https://yookassa.ruka.me/`](https://yookassa.ruka.me/) без логина, 1-клик демо, split-песочница с `simulate_role`, готовые промпты и 10-слайдовый питч с Q&A в [`docs/PITCH.md`](docs/PITCH.md). |
| **5. ИИ-судья: качество кода** | **4** | Чистая модульная архитектура, Zero Credential Exposure, SHA-256 хэши токенов, runtime-проверка сумм, атомарный HITL (TOCTOU), `DuplicateGuard`, SSRF/XFF/path-traversal защита ([`docs/SECURITY.md`](docs/SECURITY.md)). |

---

## Локальный запуск и деплой

### Быстрый локальный старт (Python 3.12+)

```bash
uv sync
cp .env.example .env

# 1. Прогон автотестов
uv run pytest -q

# 2. Воспроизводимый офлайн-бенчмарк токенов (без сети и ключей)
python3 scripts/benchmark_tokens.py

# 3. Самодостаточная демонстрация всех 9 сценариев без LLM-ключа
uv run python -m scripts.demo
```

### Запуск с Official MCP хакатона и live REST API v3 ЮKassa

```bash
OPENAPI_SOURCE=specs/yookassa.yaml \
REST_BASE_URL=https://api.yookassa.ru/v3 \
REST_BASIC_AUTH_USER=<SHOP_ID> \
REST_BASIC_AUTH_PASSWORD=<SECRET_KEY> \
UPSTREAM_MCP_URL=https://mcp.yookassa.ru/hackathon \
UPSTREAM_MCP_TOKEN=<UPSTREAM_MCP_TOKEN> \
UPSTREAM_MCP_PREFIX=yk_ \
REQUIRE_APPROVAL=true \
APPROVAL_AMOUNT_THRESHOLD=100000 \
DATA_DIR=./data \
uv run uvicorn gateway.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers
```

### Продакшен-деплой

- **Dokploy:** готовый [`docker-compose.dokploy.yml`](docker-compose.dokploy.yml) — один защищённый контейнер на порту `8000`, volume `/data`, `read_only: true`, `cap_drop: [ALL]`, `HEALTHCHECK /ready`.
- **VPS + Nginx:** [`docker-compose.yml`](docker-compose.yml), [`deploy/deploy.sh`](deploy/deploy.sh) и руководство [`docs/PRODUCTION_ARCHITECTURE.md`](docs/PRODUCTION_ARCHITECTURE.md).
- **Полный список всех 28 env-переменных и HTTP/MCP маршрутов:** [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md).

---

## Структура репозитория

```text
gateway/
  main.py        FastMCP /mcp и HTTP API (/api/dashboard, /api/demo/run, /webhooks/*, /skill)
  compiler.py    Компилятор OpenAPI 3.0/3.1 -> каталог инструментов (36/36 операций ЮKassa)
  watcher.py     Фоновый watcher OpenAPI (ETag/SHA-256) и Dynamic Overlay
  upstream.py    Мост к Official MCP ЮKassa (/hackathon)
  registry.py    Единый реестр, резолв алиасов MCP, DuplicateGuard, авто-Idempotence-Key
  codemode.py    Гибридный поиск (фильтры/regex + Pydantic Monty sandbox + compact_schema)
  executor.py    Процессор Plan DSL ($ref, $template, for_each, when) и dry_run
  policy.py      Политика HITL и атомарная очередь подтверждений (TOCTOU-safe)
  scopes.py      RBAC (analyst/support/admin + кастомные роли) и SHA-256 токены агентов
  security.py    X-Admin-Key, CIDR ЮKassa, XFF/CF-Connecting-IP, SlidingWindowRateLimiter
  webhooks.py    Мультиаккаунтные правила вебхуков и dry-run симулятор
  packs.py       1-клик бизнес-паки (yookassa_hackathon_pro, yookassa_pro и др.)
  accounts.py    Изоляция аккаунтов/магазинов
  storage.py     Персистентность SQLite WAL (/data/gateway.db)
  metrics.py     Детерминированная телеметрия экономии токенов и раундов
  ui/            Модульный веб-кабинет (index.html + styles.css + app.js)
docs/            GUIDE.md, ARCHITECTURE.md, SECURITY.md, API_REFERENCE.md, PLAN_DSL.md, PITCH.md
skills/          Agent Skill (skills/yookassa-mcp-gateway/SKILL.md -> GET /skill)
scripts/         benchmark_tokens.py (офлайн-бенчмарк) и demo.py (9 сценариев без LLM)
specs/           yookassa.yaml (внешняя OpenAPI-спецификация REST API v3 ЮKassa, 36 операций)
tests/           65 автотестов pytest (безопасность, HITL, RBAC, Plan DSL, вебхуки, MCP)
```

---

## Лицензия

[MIT](LICENSE). **YooGate MCP** — независимый open-source проект команды **`pencil`** для хакатона «Агентизация платежей с MCP ЮKassa», не является официальным сервисом ЮKassa / ООО НКО «ЮМани».
