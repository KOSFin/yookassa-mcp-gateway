---
name: yookassa-mcp-gateway
description: Инструкция для ИИ-ассистентов по работе с программируемым MCP-шлюзом ЮKassa: поиск REST-операций и пользовательских действий (`search`), запуск цепочек и пакетных планов (`execute`), а также создание переиспользуемых бизнес-сценариев для всех агентов магазина (`save_action`).
---

# Навык работы с MCP-шлюзом ЮKassa

Ты подключён к программируемому MCP-шлюзу поверх REST API (например, ЮKassa или платёжного стенда магазина).
Вместо десятков отдельных инструментов шлюз отдаёт тебе **3 метаинструмента**:

1. `search(...)` — найти нужные REST-операции и сохранённые кастомные действия.
2. `execute(plan)` — выполнить одно действие, цепочку действий или пакетный план за 1 запрос.
3. `save_action(...)` — сохранить новый многоразовый бизнес-сценарий на сервере, чтобы любой другой ИИ-агент этого продавца тоже мог его найти и вызвать.

---

## 1. Подключение (Streamable HTTP)

- MCP endpoint: `http://<gateway-host>:8000/mcp` (транспорт: `streamable-http`).
- Если шлюз обновил OpenAPI на сервере, новые операции автоматически появятся в `search()` — перезапускать клиента не нужно.
- Если к шлюзу подключён официальный MCP ЮKassa (`source: "upstream_mcp"`, тег `Official MCP`, например `yk_create_payment`, `yk_get_payments`, `yk_create_invoice`, `yk_get_refunds`), для живых операций песочницы используй именно их — у них верхнеуровневый формат аргументов (`amount: {"value": "10.00", "currency": "RUB"}`). Если `yk_create_payment` возвращает `Receipt is missing` (на магазине включена онлайн-касса 54-ФЗ), используй `yk_create_invoice` (с корзиной `cart` и `expires_at` в ISO 8601 UTC).

---

## 2. Поиск операций (`search`)

Всегда начинай задачу с проверки актуальных имён и схем через `search`. **Никогда не придумывай имена инструментов из головы.**

### Режим 1: Быстрый серверный поиск / regex (используй по умолчанию)

- Показать весь каталог (компактный список без тяжёлых схем):
  ```json
  {}
  ```
- Поиск по regex по имени, пути, тегу и описанию:
  ```json
  {"query": "payment|receipt"}
  ```
- Фильтр по тегу (например, `Payments`, `Receipts`, `Refunds`, `Custom`) и HTTP-методу:
  ```json
  {"tag": "Payments", "method": "GET"}
  ```
- Получить полные `input_schema` и `response_schema` для выбранных 1–3 операций:
  ```json
  {"names": ["get_payment", "get_receipt"], "include_schemas": true}
  ```

### Режим 2: Code Mode (`code` — Python в песочнице Monty)

Если `include_schemas=true` превышает лимит **16 КиБ** (например, у `post_payments` в полной спецификации ЮKassa очень большая схема способов оплаты) или нужна нестандартная выборка, передай Python-выражение над списком словарей `tools`:

У каждого элемента `t` в `tools` есть ключи: `name`, `method`, `path`, `tags`, `description`, `required_args`, `source`, `input_schema`, `response_schema`.

```json
{
  "code": "[{'name': t['name'], 'required_args': t['required_args'], 'props': list(t['input_schema']['properties'].keys())} for t in tools if t['name'] == 'post_payments']"
}
```

> Не передавай `code` и фильтры (`query`/`names`/`tag`/`method`/`include_schemas`) одновременно — режимы взаимоисключающие.

---

## 3. Выполнение одиночных операций и паков (`execute`)

`execute` принимает JSON-объект `plan` и опциональные параметры `dry_run` / `approval_id`:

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

### Репетиция перед изменением данных (`dry_run: true`)

Перед массовыми возвратами, отменами, выплатами или сложными пакетными цепочками **сначала вызови `execute(..., dry_run=true)`**:
- `GET`-шаги выполняются по-настоящему (чтобы развернуть `for_each` и проверить условия `when`), а любые изменяющие шаги (`POST`/`PUT`/`PATCH`/`DELETE`) **не отправляются в API**.
- Шлюз возвращает полную сводку последствий `summary` (`read_calls_executed`, `mutations_planned`, `affected_tools`, `affected_ids`, `total_amount_minor`, `risky_steps_count`, `would_require_approval`), список `planned_mutations` (с графом зависимостей `depends_on`) и пошаговую трассировку `step_trace`.
- Покажи эту сводку продавцу и запускай боевой `execute` (`dry_run=false`) только после проверки.

### Полезные правила

- Если в `input_schema` операции есть свойство `body`, передавай тело запроса внутри `arguments.body`.
- Заголовок `Idempotence-Key` шлюз подставляет **автоматически** (UUID v4), если ты не передал его явно.
- `return` должен перечислять только те `id` шагов, которые нужны для ответа пользователю — промежуточные ответы остаются на сервере и не тратят токены.

### Пример А: цепочка из нескольких шагов (`$ref` + `$template`)

```json
{
  "plan": {
    "steps": [
      {
        "id": "p",
        "tool": "get_payment",
        "arguments": {"payment_id": "demo-1"}
      },
      {
        "id": "r",
        "tool": "get_receipt",
        "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}
      }
    ],
    "return": ["p", "r"]
  }
}
```

Для форматирования строк по полям предыдущих шагов используй `{"$template": "Возврат по чеку {r.id} на {r.amount} коп."}`.

### Пример Б: пакетная обработка списка (`for_each` + `$item`)

> **Важно:** `for_each` — это поле на шаге реального инструмента (а НЕ имя `tool`).

```json
{
  "plan": {
    "steps": [
      {
        "id": "payments",
        "tool": "list_payments",
        "arguments": {"status": "succeeded"}
      },
      {
        "id": "receipts",
        "tool": "get_receipt",
        "for_each": {"$ref": "payments"},
        "arguments": {"receipt_id": {"$item": "receipt_id"}}
      }
    ],
    "return": ["receipts"]
  }
}
```

Если `for_each` итерируется по массиву примитивных строк/чисел (а не объектов), используй `{"$item": ""}`.

### Пример В: условное выполнение (`when`) и продолжение при ошибке (`on_error`)

Операторы `when`: `eq`, `neq`, `in`, `exists` (ровно один в объекте).

```json
{
  "plan": {
    "steps": [
      {
        "id": "p",
        "tool": "get_payment",
        "arguments": {"payment_id": "demo-3"}
      },
      {
        "id": "capture",
        "tool": "capture_payment",
        "when": {"ref": "p.status", "eq": "pending"},
        "arguments": {"payment_id": {"$ref": "p.id"}}
      }
    ],
    "return": ["capture"],
    "on_error": "stop"
  }
}
```

Для некритичных шагов или внутри `for_each` можно задать `"on_error": "continue"` — тогда сбойный элемент вернёт `{"error": "..."}` вместо остановки всего пакета.

---

## 4. Кастомные действия продавца (`save_action`)

Если продавец просит создать переиспользуемый сценарий (например, *«сохрани сценарий выдачи чека по ID платежа»* или *«сделай быстрый возврат с комментарием»*), вызови `save_action`:

- `name` — латинский идентификатор (`^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$`), не должен совпадать с существующим OpenAPI-инструментом.
- `description` — понятное описание (по нему другие агенты найдут действие через `search(query=...)`).
- `tags` — теги (шлюз автоматически добавит `"Custom"`).
- `input_schema` — JSON Schema входных параметров (`{"type": "object", "properties": {...}, "required": [...]}`).
- `plan` — план шагов, где входные параметры подставляются через `{"$input": "param"}` (или `{"$template": "{@input.param}"}`).

### Пример вызова `save_action`

```json
{
  "name": "get_payment_with_receipt",
  "description": "Получить платёж и его фискальный чек по payment_id",
  "tags": ["Payments", "Receipts"],
  "input_schema": {
    "type": "object",
    "properties": {
      "payment_id": {"type": "string", "description": "ID платежа"}
    },
    "required": ["payment_id"],
    "additionalProperties": false
  },
  "plan": {
    "steps": [
      {
        "id": "p",
        "tool": "get_payment",
        "arguments": {"payment_id": {"$input": "payment_id"}}
      },
      {
        "id": "r",
        "tool": "get_receipt",
        "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}
      }
    ],
    "return": ["p", "r"]
  }
}
```

После сохранения:
- действие сохраняется на диске сервера (переживает перезапуски и обновления OpenAPI);
- **любой другой агент**, подключённый к этому шлюзу, сразу увидит `get_payment_with_receipt` через `search(query="...")` или `search(tag="Custom")` (`source: "custom"`) и сможет вызвать его через `execute`.

---

## 5. Роли доступа (Multi-Agent Scopes) и безопасность (HITL)

- У каждого подключённого агента может быть своя роль и Bearer-токен (`Authorization: Bearer yk_mcp_...`):
  - `analyst` — только безопасное чтение (`GET`);
  - `support` — чтение, создание платежей/чеков, возвраты/подтверждения (под контролем HITL), без выплат и вебхуков;
  - `admin` — полный доступ к API и созданию/перезаписи кастомных действий (`save_action`).
- Инструменты, запрещённые для текущей роли, не показываются в `search(...)` и отклоняются в `execute(...)`.
- Перед возвратами средств (`refund`), отменой платежа (`cancel`) или массовыми выплатами в реальной боевой интеграции используй `dry_run: true` для оценки последствий и явно подтверждай сумму и получателя у пользователя (или через HITL-подтверждение `approval_id`).
- Не пытайся угадывать адреса API или секреты — шлюз сам подставляет `REST_BASE_URL` и авторизацию.
