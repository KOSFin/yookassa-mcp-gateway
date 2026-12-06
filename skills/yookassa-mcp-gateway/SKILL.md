---
name: yookassa-mcp-gateway
description: Инструкция для ИИ-ассистентов по работе с YooGate MCP (программируемым MCP-шлюзом поверх официального MCP ЮKassa /hackathon и REST API v3): поиск инструментов (`search`), запуск цепочек и репетиция `dry_run` (`execute`), создание переиспользуемых бизнес-сценариев (`save_action`), соблюдение ролей RBAC и контура HITL.
---

# Навык работы с YooGate MCP (ЮKassa)

Ты подключён к **YooGate MCP** — программируемому MCP-шлюзу поверх **официального MCP ЮKassa (`https://mcp.yookassa.ru/hackathon`)** и **REST API v3 ЮKassa (`specs/yookassa.yaml`)**.

Вместо 45 отдельных схем шлюз отдаёт тебе всего **3 метаинструмента** (на публичном стенде это 1 692 токена `tools/list` вместо 102 066, 98,3% экономии):

1. **`search(...)`** — найти нужные инструменты официального MCP ЮKassa, операции OpenAPI REST API v3 и сохранённые кастомные действия мерчанта.
2. **`execute(plan, dry_run=false, approval_id=null)`** — выполнить одиночный вызов, цепочку (`$ref`, `$template`), цикл (`for_each`) или условный сценарий (`when`) за **1 запрос**, с поддержкой безопасной репетиции `dry_run`.
3. **`save_action(...)`** — сохранить новый переиспользуемый бизнес-сценарий на сервере, чтобы любой другой ИИ-агент этого мерчанта сразу мог его найти и вызвать.

---

## 1. Подключение и приоритет источников

- **Публичный стенд хакатона:** `https://yookassa.ruka.me/mcp` (локально: `http://127.0.0.1:8000/mcp`), транспорт: `streamable-http`, заголовок `Authorization: Bearer <YOUR_MCP_TOKEN>`. На публичном стенде гостевое чтение (роль `analyst`, только read-only операции) работает и без Bearer-токена; для создания платежей и возвратов нужен токен `support` или `admin`.
- **Официальный upstream MCP ЮKassa:** `https://mcp.yookassa.ru/hackathon` (`source: "upstream_mcp"`, тег `Official MCP`).
- **Обновление каталога на лету:** если шлюз обновил OpenAPI или подключил новый Overlay-эндпоинт, новые операции сразу появятся в `search()` без перезапуска клиента.

### Обязательное правило приоритета: Official MCP > REST API v3

В каталоге YooGate присутствуют одновременно **9 инструментов официального MCP ЮKassa** и **36 операций OpenAPI REST API v3**.

1. **Всегда используй инструменты Official MCP (`source: "upstream_mcp"`, тег `Official MCP`)** для всех операций, которые они покрывают — **не вызывай дублирующие REST-методы** (`post_payments`, `get_payments`, `post_invoices`, `post_refunds`, `get_refunds`, `get_receipts`), если доступен соответствующий инструмент Official MCP. REST-операции и инструменты MCP различай по полю `source` в выдаче `search`.
2. **Используй операции REST API v3 (`source: "openapi"`)** только для **27 дополнительных методов**, которых нет в Official MCP: двухстадийное подтверждение/отмена (`post_payments_payment_id_capture`, `post_payments_payment_id_cancel`), выплаты (`payouts`, `payouts/search`), сделки (`deals`), вебхуки (`/webhooks`), настройки магазина (`/me`), самозанятые (`self_employed`), персональные данные (`personal_data`).
3. **Имена инструментов всегда проверяй через `search(...)`** — если на шлюзе задан `UPSTREAM_MCP_PREFIX` (например, `yk_` или `mcp_`), используй точное имя из выдачи `search`.

### 9 инструментов официального MCP ЮKassa (`/hackathon`)

| Инструмент | Назначение и ключевые возможности |
| --- | --- |
| `create_payment` | Создание платежа с подтверждением (`redirect`), **фискальным чеком 54-ФЗ (`receipt`)**, двухстадийной оплатой (`capture: false`), **сохранением способа оплаты (`save_payment_method: true`)** и **автоплатежом по `payment_method_id`** |
| `get_payment` | Детали и актуальный статус платежа по `payment_id` (включая `payment_method.id` для автоплатежей) |
| `get_payments` | Список платежей с фильтрами по `status`, датам (`created_at_*`, `captured_at_*`), `payment_method`, `limit`, `cursor` |
| `create_invoice` | Выставление счёта на оплату с корзиной `cart`, параметрами платежа (`payment_data`, включая чек 54-ФЗ) и `expires_at` (ISO 8601 UTC) |
| `get_invoice` | Статус, ссылка на оплату и связанный `payment_id` по `invoice_id` |
| `create_refund` | Полный или частичный возврат средств по `payment_id` с поддержкой **чека возврата 54-ФЗ (`receipt`)** |
| `get_refund` | Статус и детали возврата по `refund_id` |
| `get_refunds` | Список возвратов с фильтрами по `payment_id`, `status`, датам, `limit`, `cursor` |
| `get_receipts` | Список фискальных чеков 54-ФЗ с фильтрами по `payment_id`, `refund_id`, `status`, датам, `limit`, `cursor` |

> **Имена списков.** Живой `tools/list` на `https://mcp.yookassa.ru/hackathon` отдаёт `get_payments` и `get_refunds`. В документации хакатона они называются `get_payments_list` и `get_refunds_list`; шлюз сопоставляет оба варианта при сборке демо-планов, паков и карты покрытия. В своих планах всегда используй точное имя из выдачи `search` (на публичном стенде инструменты MCP идут с префиксом `yk_`, например `yk_get_payments`).

> **Подсказка по 54-ФЗ:** если магазин работает с онлайн-кассой (54-ФЗ), передавай объект `receipt` (`customer.email` или `customer.phone` + `items` с `description`, `amount`, `vat_code`, `quantity`) прямо в `create_payment`, `create_invoice` (`payment_data.receipt`) или `create_refund`.

---

## 2. Поиск операций (`search`)

Всегда начинай задачу с проверки актуальных имён и схем через `search`. **Никогда не выдумывай имена инструментов и полей из головы.**

### Режим 1: Быстрый серверный фильтр / regex (используй по умолчанию)

- Показать приоритетные инструменты официального MCP ЮKassa:
  ```json
  {"tag": "Official MCP"}
  ```
- Поиск по regex по имени, пути, тегу и описанию:
  ```json
  {"query": "payment|receipt|refund|invoice"}
  ```
- Поиск кастомных сценариев мерчанта:
  ```json
  {"tag": "Custom"}
  ```
- Получить `input_schema` для выбранных 1–3 инструментов:
  ```json
  {"names": ["create_payment", "get_receipts"], "include_schemas": true}
  ```
- Для тяжёлых OpenAPI-схем (например, `post_payments` ≈ 73 КиБ — больше лимита ответа `search` в 16 КиБ) добавляй `"compact": true`:
  ```json
  {"names": ["post_payments_payment_id_capture"], "include_schemas": true, "compact": true}
  ```

### Режим 2: Code Mode (`code` — Python в песочнице Monty)

Если нужно вырезать отдельные поля из очень крупной схемы или сделать нестандартную фильтрацию по списку `tools` (`name`, `method`, `path`, `tags`, `description`, `required_args`, `source`, `input_schema`, `response_schema`):

```json
{
  "code": "[{'name': t['name'], 'source': t['source'], 'req': t['required_args']} for t in tools if t['source'] == 'upstream_mcp']"
}
```

> Не передавай `code` одновременно с фильтрами (`query`/`names`/`tag`/`method`/`include_schemas`) — режимы взаимоисключающие.

---

## 3. Выполнение планов и репетиция (`execute`)

`execute` принимает JSON-объект `plan` и опциональные `dry_run` / `approval_id`:

```json
{
  "plan": {
    "steps": [ ... ],
    "return": ["step_id"],
    "on_error": "stop"
  },
  "dry_run": false
}
```

### Обязательная репетиция перед рискованными действиями (`dry_run: true`)

Перед возвратами (`create_refund`), отменами (`cancel`), выплатами (`payouts`) или массовыми цепочками **сначала вызови `execute(..., dry_run=true)`**:
- `GET`-шаги выполняются по-настоящему (чтобы развернуть `for_each` и проверить `when`), а любые изменяющие шаги (`POST`/`PUT`/`PATCH`/`DELETE`) **не отправляются в ЮKassa**.
- Шлюз возвращает сводку последствий `summary` (`read_calls_executed`, `mutations_planned`, `affected_tools`, `affected_ids`, `total_amount_minor`, `risky_steps_count`, `would_require_approval`), список `planned_mutations` и `step_trace`.
- Покажи сводку пользователю и запускай боевой `execute` (`dry_run: false`) только после проверки.

### Правила составления планов

- У инструментов **Official MCP** аргументы передаются на верхнем уровне (например, `{"amount": {"value": "490.00", "currency": "RUB"}, "receipt": {...}}`).
- У операций **OpenAPI REST v3** тело запроса передаётся внутри `arguments.body` (если в `input_schema` есть свойство `body`).
- Заголовок `Idempotence-Key` для REST-операций шлюз подставляет **автоматически** (UUID v4).
- В `return` указывай только нужные для итогового ответа `id` шагов — промежуточные данные останутся на сервере и не потратят контекст.

### Пример А: Сверка последних платежей и их чеков 54-ФЗ (Official MCP)

```json
{
  "plan": {
    "steps": [
      {
        "id": "payments",
        "tool": "get_payments",
        "arguments": {"status": "succeeded", "limit": 5}
      },
      {
        "id": "receipts",
        "tool": "get_receipts",
        "arguments": {"status": "succeeded", "limit": 10}
      }
    ],
    "return": ["payments", "receipts"]
  }
}
```

### Пример Б: Платёж с чеком 54-ФЗ и сохранением карты для автоплатежа (Official MCP)

```json
{
  "plan": {
    "steps": [
      {
        "id": "pay",
        "tool": "create_payment",
        "arguments": {
          "amount": {"value": "490.00", "currency": "RUB"},
          "capture": true,
          "save_payment_method": true,
          "confirmation": {
            "type": "redirect",
            "return_url": "https://yookassa.ruka.me/"
          },
          "description": "Подписка YooGate Pro (1 мес.)",
          "receipt": {
            "customer": {"email": "buyer@example.com"},
            "items": [
              {
                "description": "Подписка YooGate Pro",
                "amount": {"value": "490.00", "currency": "RUB"},
                "vat_code": 1,
                "quantity": 1,
                "payment_mode": "full_payment",
                "payment_subject": "service"
              }
            ]
          }
        }
      }
    ],
    "return": ["pay"]
  }
}
```

> Сумма 490 ₽ в примере проходит и под лимит роли `support` (≤ 500 ₽), и ниже порога HITL на стенде (1 000 ₽). Для последующего **автоплатежа** после успешной оплаты передай в `create_payment` сохранённый `payment_method_id` из `get_payment` (без `confirmation`).

### Пример В: Пакетная обработка (`for_each` + `$item`) и условный шаг (`when`)

> **`for_each` — это поле шага, а НЕ имя `tool`.** Операторы `when`: `eq`, `neq`, `in`, `exists`.

```json
{
  "plan": {
    "steps": [
      {
        "id": "p",
        "tool": "get_payment",
        "arguments": {"payment_id": "2d9a8c10-000f-5000-a000-1234567890ab"}
      },
      {
        "id": "capture",
        "tool": "post_payments_payment_id_capture",
        "when": {"ref": "p.status", "eq": "waiting_for_capture"},
        "arguments": {
          "payment_id": {"$ref": "p.id"},
          "body": {"amount": {"$ref": "p.amount"}}
        }
      }
    ],
    "return": ["p", "capture"],
    "on_error": "stop"
  }
}
```

---

## 4. Кастомные действия мерчанта (`save_action`)

Чтобы сохранить переиспользуемый сценарий для всех агентов магазина, вызови `save_action`:
- `name` — латинский идентификатор (`^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$`), не совпадающий с существующими инструментами.
- `description` — понятное описание для поиска через `search`.
- `input_schema` — JSON Schema входных параметров (`{"type": "object", "properties": {...}, "required": [...]}`).
- `plan` — план с подстановкой `{"$input": "param"}` или `{"$template": "{@input.param}"}`.

```json
{
  "name": "payment_full_audit",
  "description": "Получить платёж, его чеки 54-ФЗ и возвраты по payment_id через Official MCP за один вызов",
  "tags": ["Payments", "Receipts", "Refunds"],
  "input_schema": {
    "type": "object",
    "properties": {
      "payment_id": {"type": "string", "description": "ID платежа ЮKassa"}
    },
    "required": ["payment_id"],
    "additionalProperties": false
  },
  "plan": {
    "steps": [
      {"id": "payment", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}},
      {"id": "receipts", "tool": "get_receipts", "arguments": {"payment_id": {"$input": "payment_id"}}},
      {"id": "refunds", "tool": "get_refunds", "arguments": {"payment_id": {"$input": "payment_id"}}}
    ],
    "return": ["payment", "receipts", "refunds"]
  }
}
```

---

## 5. Роли доступа (RBAC) и контур HITL

- У каждого подключённого агента есть роль и Bearer-токен (на сервере хранится только SHA-256 хэш):
  - **`analyst`** — только чтение (`GET` и read-only инструменты Official MCP).
  - **`support`** — чтение, создание платежей/счетов/чеков и возвраты в рамках лимита суммы (под контролем HITL); выплаты, вебхуки и настройки заблокированы.
  - **`admin`** — полный доступ к каталогу и созданию кастомных действий (`save_action`).
- Если операция запрещена ролью или превышает лимит суммы `max_amount_minor` (проверяется в runtime), не повторяй запрещённый вызов в цикле — честно сообщи пользователю об ограничении.
- Если `execute` вернул `{"status": "approval_required", "approval_id": "..."}`, **передай `approval_id` пользователю**, чтобы он подтвердил операцию в веб-кабинете шлюза (раздел «Подтверждения HITL»), после чего при необходимости вызови `execute` с тем же планом и полученным `approval_id`.
- Никогда не запрашивай и не угадывай `shopId` или секретные ключи ЮKassa — шлюз инжектирует их на сервере сам.
