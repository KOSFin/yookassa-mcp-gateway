<p align="center">
  <img src="docs/assets/banner.png" alt="YooGate — безопасный программируемый MCP-шлюз для платежей ЮKassa" width="100%"/>
</p>

<p align="center">
  <a href="https://yookassa.ruka.me/"><img src="https://img.shields.io/badge/Live_Demo-yookassa.ruka.me-0070FF?style=flat-square" alt="Live Demo yookassa.ruka.me"/></a>
  <img src="https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square" alt="Python 3.12+"/>
  <img src="https://img.shields.io/badge/FastMCP-3.x_(Streamable_HTTP)-0A2540?style=flat-square" alt="FastMCP 3"/>
  <img src="https://img.shields.io/badge/Pytest-85_tests-059669?style=flat-square" alt="Pytest 85 tests"/>
  <img src="https://img.shields.io/badge/tools%2Flist-45_%E2%86%92_3_(98%2C3%25_экономии)-059669?style=flat-square" alt="Token savings 98.3%"/>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-5B6573?style=flat-square" alt="MIT License"/></a>
</p>

**YooGate MCP** — программируемый корпоративный MCP-шлюз поверх **Official MCP ЮKassa** (`https://mcp.yookassa.ru/hackathon`) и **REST API v3 ЮKassa** (`specs/yookassa.yaml`). Вместо 45 тяжёлых JSON-схем агент всегда видит ровно **3 метаинструмента** (`search`, `execute`, `save_action`), ключи магазина (`shopId`/`SecretKey` и `UPSTREAM_MCP_TOKEN`) остаются на сервере, а возвраты, отмены и крупные суммы проходят через репетицию `dry_run` и подтверждение человеком (**HITL**).

> Команда **`pencil`**, Трек 2 · **«Интегратор»**, хакатон «Агентизация платежей с MCP ЮKassa». Независимый open-source проект, не является официальным сервисом ЮKassa / ООО НКО «ЮМани».

---

## Содержание

### Разделы README
- [Метрики и экономия токенов](#метрики-и-экономия-токенов)
- [Окупаемость и экономика в ₽](#окупаемость-и-экономика-в-)
- [Масштабирование: новый клиент за 1 минуту](#масштабирование-новый-клиент-за-1-минуту)
- [Тезисы доклада ЮKassa → реализация в YooGate](#тезисы-доклада-юkassa--реализация-в-yoogate)
- [Мировые архитектурные ориентиры](#мировые-архитектурные-ориентиры)
- [Быстрый тест для жюри (1 минута)](#быстрый-тест-для-жюри-1-минута)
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
- [**`docs/PITCH.md`**](docs/PITCH.md) — 8 основных слайдов + 3 слайда приложения (PDF, 11 слайдов)
- [**Слайды защиты (PDF)**](docs/pitch/YooGate-MCP-Pitch-pencil.pdf) · [**Речь защиты**](docs/PITCH_SCRIPT.md) · [**Шпаргалка команды**](docs/TEAM_CHEATSHEET.md)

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
| **15-шаговая сессия + Plan DSL** (офлайн-снимок `scripts/benchmark_tokens.py`: `15 × 93 892`, с учётом ответов `search`) | 1 408 380 ток. (15 раундов) | **13 279 ток.** (7 раундов) | **99,1% (−1 395 101 ток.)** |
| **Та же сессия, пересчёт на живой стенд** (`15 × 102 066`; `7 × 1 692 + 3 374`) | 1 530 990 ток. (15 раундов) | **15 218 ток.** (7 раундов) | **99,0% (−1 515 772 ток.)** |

> **Методология:** токены оцениваются детерминированной BPE-эвристикой из [`gateway/metrics.py`](gateway/metrics.py) (~4 латинских/цифровых или ~2 кириллических символа на токен), а **не** `tiktoken`, чтобы скрипт `python3 scripts/benchmark_tokens.py` работал полностью автономно без сети и словарей. Абсолютный объём UTF-8 байт объективен (`329 930 → 5 016` байт на стенде, `301 420 → 4 240` байт офлайн — сокращение в **65–71×**), поэтому порядок экономии ~98% сохраняется на любом токенизаторе.
>
> **Прозрачная математика сессии:** офлайн-строка — это `15 × 93 892 = 1 408 380` против `7 × 1 415 + 3 374 = 13 279`. На живом стенде те же 15 шагов дают `15 × 102 066 = 1 530 990` против `7 × 1 692 + 3 374 = 15 218` (**−99,0%**); без объединения шагов в Plan DSL — `15 × 1 692 + 3 374 = 28 754` (**−98,1%**).

---

## Окупаемость и экономика в ₽

Экономия на одном ходе LLM (живой стенд): `102 066 − 1 692 = 100 374` входных токена.

```text
Экономия ₽/мес = N_ходов/мес × 100 374 × Цена_₽_за_1M / 1 000 000
```

| Показатель (явные допущения: 10 000 ходов/мес, 100 ₽ за 1M входных токенов) | Значение |
| --- | ---: |
| Сэкономленный контекст | `10 000 × 100 374` ≈ **1,0 млрд ток./мес** |
| Экономия без кэша | ≈ **100 000 ₽/мес** (≈ 139 ₽/ч при работе 24×7) |
| Экономия с prompt caching (кэш удешевляет повтор схем, допустим ×0,1) | ≈ **10 000 ₽/мес** (≈ 14 ₽/ч) |
| Хостинг шлюза (1 VPS или Dokploy) | ≈ **1 500–3 000 ₽/мес** |
| Онбординг клиента у интегратора: 16–24 ч × 3 000 ₽/ч вручную → 1–5 минут на готовом шлюзе | **48–72 тыс. ₽ экономии на каждом клиенте** |

> **Честно про кэш:** prompt caching снижает цену повторяющихся схем, но не освобождает окно контекста и не убирает падение точности модели на 45 схемах. Даже в пессимистичном сценарии с кэшем экономия в 3–6 раз превышает стоимость хостинга. Подставьте цену своей модели: формула линейна.

---

## Масштабирование: новый клиент за 1 минуту

Единая лестница онбординга (одинакова в README, [`docs/GUIDE.md`](docs/GUIDE.md) и [`docs/PITCH.md`](docs/PITCH.md)):

| Шаг | Время | Что делает интегратор |
| --- | :-: | --- |
| **Новый агент или клиент на готовом шлюзе** | **1 минута, без кода** | Выпускает ключ с ролью и лимитом в «Доступ и роли», ставит бизнес-пак в 1 клик, копирует готовый JSON для Cursor / Claude / VS Code |
| **Новый магазин на развёрнутом шлюзе** | **5 минут** | Задаёт `shopId`/`SecretKey` и `UPSTREAM_MCP_TOKEN` в env, ставит пак ([`docs/GUIDE.md`](docs/GUIDE.md#4-типовой-онбординг-нового-магазина-за-5-минут)) |
| **Развёртывание шлюза с нуля** | **< 10 минут** | Dokploy-шаблон [`docker-compose.dokploy.yml`](docker-compose.dokploy.yml) или `./deploy/deploy.sh` на VPS |

**Мультиаккаунтность сегодня:** аккаунт — это рабочее пространство (агенты, сценарии, правила вебхуков, метрики) в рамках одного магазина. Второй магазин = второй инстанс из Dokploy-шаблона (5 минут); горизонтальное масштабирование идёт по магазинам, поэтому `--workers 1` и SQLite на инстанс достаточно. Зашифрованное хранилище (vault) ключей на аккаунт и OAuth ЮKassa — в roadmap.

---

## Тезисы доклада ЮKassa → реализация в YooGate

| Тезис доклада ЮKassa (слайды 28–44) | Как реализовано в YooGate | Доказательство |
| --- | --- | --- |
| **Объём схемы = деньги:** каждое описание инструмента оплачивается на каждом ходе | 3 метаинструмента вместо 45 схем, схемы подгружаются по запросу через `search`, `compact=True` для тяжёлых схем | `102 066 → 1 692` ток. (−98,3%), [`scripts/benchmark_tokens.py`](scripts/benchmark_tokens.py) |
| **Ошибка = инструкция для модели** | Ошибки `4xx/5xx` и JSON Schema превращаются в подсказку: какой параметр поправить, какой `search` вызвать, не повторять мутацию | `format_rest_error` в [`gateway/registry.py`](gateway/registry.py) |
| **Динамический `tools/list`** | Каталог собирается на лету из Official MCP и OpenAPI, watcher `ETag`/SHA-256 и Overlay добавляют операции без перезапуска клиента | [`gateway/watcher.py`](gateway/watcher.py), `POST /openapi/custom` |
| **Слабые и локальные модели** | Гибридный `search` (фильтры по умолчанию, Code Mode по желанию) и строгий `SKILL.md` | `Qwen3.5-9B`: 3 из 4 многошаговых сценариев с 1-го прогона |
| **Дубли вызовов от LLM** | Авто-`Idempotence-Key` (UUID v4) для 14 мутирующих операций + `DuplicateGuard` с in-flight lock | [`docs/SECURITY.md`](docs/SECURITY.md#6-защита-от-дублей-duplicateguard-и-idempotence-key) |
| **HITL и разделение ключей** | Ключи магазина только на сервере, агенты получают свои токены (SHA-256) с ролью и лимитом, рискованные операции ждут оператора (`dry_run` + атомарный HITL) | [`docs/SECURITY.md`](docs/SECURITY.md) |

### Мировые архитектурные ориентиры

- **Cloudflare Code Mode.** Около 2 500 эндпоинтов Cloudflare API доступны через `search()` и `execute()`. По замерам Cloudflare, размер входных схем сократился с ~1,17 млн до ~1 000 токенов (−99,9%). YooGate применяет этот паттерн к платёжному API ЮKassa и дополняет его финансовым контуром безопасности с RBAC, `dry_run` и атомарным HITL с защитой от TOCTOU. [Code Mode](https://blog.cloudflare.com/code-mode/) · [Code Mode для всего API](https://blog.cloudflare.com/code-mode-mcp/)
- **Anthropic Engineering.** *Tool Search Tool* соответствует `search` с естественным поиском и `compact=True`. *Programmatic Tool Calling* соответствует `execute` на Plan DSL с `$ref`, `for_each` и `when`, который связывает шаги без передачи промежуточного JSON через модель. Подход *Tool Use Examples* в YooGate реализован через примеры в `SKILL.md` и сохранение повторяемых сценариев через `save_action`. [Code execution with MCP](https://www.anthropic.com/research/code-execution-with-mcp) · [Advanced Tool Use](https://www.anthropic.com/research/advanced-tool-use)

---

## Быстрый тест для жюри (1 минута)

Публичный стенд открывается без авторизации в безопасном `DEMO_MODE` (анонимный `/mcp` работает с ролью `analyst` и читает данные без Bearer-токена, в кабинете доступно 1-клик демо и `dry_run` без риска списаний):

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
   > «Создай тестовый платёж на 490.00 RUB с чеком 54-ФЗ (позиция «Подписка YooGate Pro», НДС без НДС, email `buyer@example.com`) и флагом `save_payment_method: true`, верни ссылку на оплату и покажи, как повторить автоплатёж по `payment_method_id`.»

   *490 ₽ проходит и под лимит роли `support` (≤ 500 ₽), и ниже порога HITL (1 000 ₽). Для боевого вызова нужен токен `support` или `admin`; без токена (`analyst`) добавьте `dry_run: true` — шлюз покажет сводку последствий и решение RBAC без списаний.*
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

На 15-шаговой агентской сессии (офлайн-снимок `scripts/benchmark_tokens.py`, с учётом `+3 374` токенов ответов `search`) наивный подход на 45 инструментах тратит **1 408 380** токенов (`15 × 93 892`) только на схемы, YooGate без объединения шагов — **24 599** токенов (**−98,3%**), а **YooGate + Plan DSL** (2 `search` + 5 пакетных `execute`) — **13 279** токенов (**−99,1%**). В пересчёте на живой стенд: **1 530 990 → 15 218** (**−99,0%**).

### 2. A/B-тест на слабой локальной LLM (`Qwen3.5-9B Q3_K_S` vs `Qwen3-4B`)

*Условия замера: локальный прогон команды на `llama-server` (`Vulkan0`, `--temp 0.35 --seed 17`), 4 естественных запроса на русском языке без подсказок имён инструментов: P1 — чек по `demo-1` (`$ref`), P2 — создать платёж на 3 500 коп. и вернуть чек, P3 — чеки всех успешных платежей (`for_each`), P4 — условный `capture` (`when`).*

| Модель и режим `search` | Ошибки синтаксиса в `search` | Попытки `execute` | Результат в API (с 1-го прогона) |
| --- | --- | :-: | --- |
| `Qwen3-4B-Instruct-2507` (только Code Mode `code`) | 4 ошибки Monty | 0 из 4 | 0 из 4 (модель выводила план текстом) |
| `Qwen3-4B-Instruct-2507` (гибридный `search`) | 0 | 3 из 4 | 1 из 4 (P2 создан в API) |
| **`Qwen3.5-9B (Q3_K_S)` (гибридный `search`)** | **0** *(1 `KeyError` в выражении модели, исправлен на 2-й попытке)* | **4 из 4** | **3 из 4 многошаговых сценариев с 1-го прогона** (P1 `$ref`, P2 платёж, P4 `when` + `capture` за 11,8 с) |

На полной 36-операционной спецификации ЮKassa (`specs/yookassa.yaml`) `Qwen3.5-9B` через `search(tag=...)` безошибочно нашла `post_payments` (`/payments`) и `get_payouts_search` (`/payouts/search`), тогда как наивный каталог в **88 523 токена** не помещается в окно `--ctx-size 32768`, с которым мы запускали 9B на потребительской GPU.

> **Методика:** это внутренний прогон команды (4 промпта P1–P4 приведены выше, параметры `llama-server` указаны в условиях), а не стандартизованный бенчмарк; сырые логи — по запросу. Именно этот эксперимент доказал необходимость **гибридного `search`** (простые серверные фильтры по умолчанию + Code Mode для вырезки полей из тяжёлых схем) и режима `compact=True`.

### 3. Почему не «переписывать MCP вручную», OpenAPI и совместимость версий

- **`specs/yookassa.yaml` — это внешняя спецификация REST API v3 ЮKassa**, а *не* автосгенерированная схема FastAPI самого шлюза. Компилятор [`gateway/compiler.py`](gateway/compiler.py) собирает **36 из 36 операций** на лету в памяти: автоматически помечает 14 мутирующих ручек флагом `auto_idempotence=True` (подстановка UUID v4 в `Idempotence-Key`), поддерживает `style: deepObject` для `GET /payouts/search`, преобразует OpenAPI 3.0 `nullable: true` в JSON Schema Draft 2020-12 и изолирует несовместимые с Python regex-шаблоны в `x-original-pattern`.
- **Нулевой простой при обновлениях (`gateway/watcher.py`):** фоновый `CatalogManager` опрашивает OpenAPI по `ETag` / `Last-Modified` (`304 Not Modified`) и сравнивает **SHA-256** сырых байтов. Перекомпиляция идёт в отдельном потоке с атомарной заменой под `Lock`; при битой спецификации сохраняется прежний рабочий каталог.
- **Dynamic OpenAPI Overlay (`/openapi/custom`):** позволяет интегратору добавить новый метод ЮKassa или внутренний эндпоинт мерчанта в `_openapi_overlay.json` без правки кода и без перезапуска.
- **Динамическая совместимость версий MCP:** шлюз автоматически поддерживает оба формата имён списков (`get_payments` / `get_payments_list`, `get_refunds` / `get_refunds_list`), поэтому сценарии, паки и карта покрытия работают с любой версией сервера без ручных правок ([`gateway/registry.py`](gateway/registry.py)).

---

## Сравнительная таблица решений

| Критерий | Прямой REST API | Только Official MCP | Наивный OpenAPI → MCP | **YooGate MCP** |
| --- | --- | --- | --- | --- |
| Покрытие API ЮKassa | 36 методов REST v3 | 9 базовых методов (54-ФЗ, счета, возвраты) | 36 методов REST v3 | **45 инструментов в каталоге** = 9 Official MCP + 36 REST API v3 (из них 27 уникальных сверх MCP) → **36 уникальных операций** |
| Размер `tools/list` / ход | Не применимо (код вручную) | ~5 369 токенов | ~88 523 токена (36 REST) | **1 415–1 692 токена (98,3–98,5% экономии)** |
| Многошаговые цепочки за 1 LLM-раунд | Ручной оркестратор | На стороне интегратора | Ручной оркестратор | **Да** (`Plan DSL`: `$ref`, `for_each`, `when`, `$template`) |
| Изоляция ключей `shopId`/`SecretKey` | На стороне клиента | На стороне MCP-сервера | Зависит от обёртки | **Да** (Zero Credential Exposure + SHA-256 токены агентов) |
| RBAC + runtime-лимиты сумм | Пишется вручную | На стороне интегратора | Пишется вручную | **Да** (`analyst`/`support`/`admin` + кастомные роли + runtime check) |
| Репетиция `dry_run` + HITL (TOCTOU) | Пишется вручную | На стороне интегратора | Пишется вручную | **Да** (impact summary + атомарный `approved → executing`) |
| Защита от дублей LLM | Ручной `Idempotence-Key` | Idempotence на стороне API (`Idempotence-Key`) | Ручной `Idempotence-Key` | **Да** (авто-UUID + `DuplicateGuard` с in-flight lock) |
| Автообновление при изменении API | Переписывание клиента | Обновляется на стороне ЮKassa | Ручная перегенерация | **Да** (`ETag`/SHA-256 watcher + Dynamic Overlay) |
| Работа на локальных 9B-моделях | — | Да (5 369 ток.) | Не влезает в окно 32K | **Да** (проверено на `Qwen3.5-9B Q3_K_S`) |

> YooGate не заменяет Official MCP ЮKassa, а встаёт **защитным слоем поверх него**: 9 официальных инструментов всегда в приоритете, а роли, лимиты, подтверждения и пакетные планы добавляются там, где их иначе пришлось бы писать каждому интегратору.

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

| Блок | Подкритерий | Макс. | Как YooGate MCP закрывает подкритерий | Доказательство |
| --- | --- | :-: | --- | --- |
| **1. Бизнес и продукт (35)** | Актуальность | 5 | Боль интеграторов совпадает с тезисами доклада ЮKassa: объём схемы = деньги, слабые модели, дубли, HITL | [Тезисы доклада → YooGate](#тезисы-доклада-юkassa--реализация-в-yoogate) |
| | Применимость | 5 | Сегмент: веб-студии, интеграторы и SaaS, которые ведут 5–200 магазинов; агенты поддержки, финансиста и BI | [`docs/GUIDE.md`](docs/GUIDE.md) |
| | Окупаемость | 5 | Формула в ₽: `N_ходов × 100 374 × Цена_₽_за_1M / 1 000 000`; пример ≈ 100 000 ₽/мес (≈ 10 000 ₽/мес с кэшем) при хостинге 1 500–3 000 ₽/мес; 48–72 тыс. ₽ экономии интегратора на онбординге клиента | [Окупаемость в ₽](#окупаемость-и-экономика-в-) |
| | MVP | 5 | Ядро: 3 метаинструмента + RBAC + `dry_run` + HITL. Сознательно не делали в MVP: vault ключей на аккаунт, OAuth ЮKassa, биллинг, горизонтальный кластер | [`docs/PITCH.md`](docs/PITCH.md) |
| | Масштабируемость | 5 | Новый агент или клиент на готовом шлюзе — **1 минута без кода**; новый магазин — **5 минут**; шлюз с нуля — **< 10 минут** | [Масштабирование](#масштабирование-новый-клиент-за-1-минуту) |
| | Обоснованность ИИ | 5 | Зачем LLM, а не скрипт или кнопка в ЛК: запросы поддержки и финансиста формулируются свободно («верни деньги за вчерашний заказ, если чек пробит»), а LLM превращает их в план `execute`; скрипт пришлось бы писать под каждый вопрос | [3 промпта](#3-промпта-для-быстрой-проверки) |
| | Disrupt | 5 | Агент сам собирает многошаговый процесс за 1 LLM-раунд, а человек подтверждает только риск; работает даже на локальной 9B-модели | [A/B на Qwen](#2-ab-тест-на-слабой-локальной-llm-qwen35-9b-q3_k_s-vs-qwen3-4b) |
| **2. Технологии (26)** | Степень проработки | 7 | 36/36 операций `specs/yookassa.yaml` + мост к Official MCP (9/9) с резолвом алиасов; Monty Code Mode; Plan DSL; watcher `ETag`/SHA-256 + Overlay | [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) |
| | Коммиты в дни хакатона | 5 | Все коммиты репозитория сделаны 5–6 декабря 2026 | `git log` |
| | Документация | 4 | README, GUIDE, ARCHITECTURE, SECURITY, API_REFERENCE, PLAN_DSL, PITCH, встроенная справка `#docs` | [`docs/`](docs/) |
| | Обоснованность MCP | 6 | `tools/list` −98,3%, ошибки-подсказки, динамический каталог, Skill как MCP-ресурс `gateway://skill` | [Метрики](#метрики-и-экономия-токенов) |
| | Код и репозиторий | 4 | MIT, модульная структура, 85 автотестов (`pytest`), Docker hardening, CI | [`tests/`](tests/) |
| **3. MCP (20)** | Глубина MCP | 7 | Все 9 инструментов `/hackathon`: чек 54-ФЗ, `save_payment_method`, автоплатёж по `payment_method_id`, счета, возвраты с чеком, `get_receipts` + гибридный `capture` через REST | [`SKILL.md`](skills/yookassa-mcp-gateway/SKILL.md) |
| | Агентность | 7 | `search` + `execute` + `save_action`, динамические схемы, `compact`, ошибки-инструкции | [`docs/PLAN_DSL.md`](docs/PLAN_DSL.md) |
| | Автономность | 6 | Вебхук → правило → `execute` через `dry_run` и HITL; `approve` с выполнением; рекомендованная перепроверка статуса через `get_payment` в сценарии правила | [`docs/GUIDE.md`](docs/GUIDE.md#5-как-подключить-http-уведомления-вебхуки-в-лк-юkassa) |
| **4. Презентация (15)** | Качество представления | 3 | 8 основных слайдов + 3 приложения (PDF, 11 стр.) | [`docs/PITCH.md`](docs/PITCH.md) |
| | Демо | 7 | Живой стенд [`https://yookassa.ruka.me/`](https://yookassa.ruka.me/) без логина, платёж 490 ₽ без HITL, возврат 2 500 ₽ с HITL, чек-лист перед слотом и GIF как план Б | [Скринкасты](#демонстрация-в-движении) |
| | Логика и последовательность | 5 | Обложка → Проблема → Решение → Демо → Замеры и ₽ → Подключение и окупаемость → Открытые исследования и 6 рисков → Итог и план развития | [`docs/PITCH.md`](docs/PITCH.md) |
| **5. ИИ-судья (4)** | Качество кода | 4 | Zero Credential Exposure, SHA-256 хэши токенов, runtime-проверка сумм, атомарный HITL (TOCTOU), `DuplicateGuard`, SSRF/XFF/path-traversal защита | [`docs/SECURITY.md`](docs/SECURITY.md) |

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
  accounts.py    Изоляция рабочих пространств (аккаунтов) в рамках магазина
  storage.py     Персистентность SQLite WAL (/data/gateway.db)
  metrics.py     Детерминированная телеметрия экономии токенов и раундов
  ui/            Модульный веб-кабинет (index.html + styles.css + app.js)
docs/            GUIDE.md, ARCHITECTURE.md, SECURITY.md, API_REFERENCE.md, PLAN_DSL.md, PITCH.md, PITCH_SCRIPT.md, TEAM_CHEATSHEET.md
  pitch/         YooGate-MCP-Pitch-pencil.pdf
skills/          Agent Skill (skills/yookassa-mcp-gateway/SKILL.md -> GET /skill)
scripts/         benchmark_tokens.py (офлайн-бенчмарк) и demo.py (9 сценариев без LLM)
specs/           yookassa.yaml (внешняя OpenAPI-спецификация REST API v3 ЮKassa, 36 операций)
tests/           85 автотестов pytest (безопасность, HITL, RBAC, Plan DSL, вебхуки, MCP)
```

---

## Лицензия

[MIT](LICENSE). **YooGate MCP** — независимый open-source проект команды **`pencil`** для хакатона «Агентизация платежей с MCP ЮKassa», не является официальным сервисом ЮKassa / ООО НКО «ЮМани».
