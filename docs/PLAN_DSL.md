# Справочник формата планов `execute(plan)`

Инструмент `execute` принимает один аргумент `plan` — JSON-конфигурацию последовательности REST-вызовов. Сервер валидирует весь план до первого сетевого запроса, исполняет шаги последовательно, хранит промежуточные результаты в памяти и возвращает только те шаги, которые перечислены в `return`.

---

## Верхнеуровневая структура `Plan`

```json
{
  "steps": [ ... ],
  "return": ["step_id_1", "step_id_2"],
  "on_error": "stop"
}
```

| Поле | Тип | Обязательно | Описание |
| --- | --- | --- | --- |
| `steps` | `list[Step]` (1..50) | Да | Список шагов в порядке выполнения |
| `return` | `list[StepID]` (1..50) | Да | Уникальные `id` шагов, результаты которых вернутся модели |
| `on_error` | `"stop"` \| `"continue"` | Нет (`"stop"`) | Глобальная политика при ошибке шага |

Идентификатор шага (`StepID`) должен соответствовать шаблону `^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$`.

---

## Структура шага `Step`

| Поле | Тип | Обязательно | Описание |
| --- | --- | --- | --- |
| `id` | `StepID` | Да | Уникальное имя шага в рамках плана |
| `tool` | `string` | Да | Точное имя инструмента из каталога (`search`) |
| `arguments` | `object` | Нет (`{}`) | Аргументы по `input_schema` инструмента (body передаётся внутри `arguments.body`) |
| `when` | `WhenCondition` | Нет | Условие запуска шага; если ложно — шаг пропускается и возвращает `{"skipped": true}` |
| `for_each` | `{"$ref": "step.list"}` | Нет | Повторяет шаг для каждого элемента массива (до 50 элементов) |
| `on_error` | `"stop"` \| `"continue"` | Нет | Переопределяет `plan.on_error` для данного шага |

---

## Поддерживаемые выражения внутри `arguments`

### 1. Ссылка на результат предыдущего шага — `$ref`

```json
{"$ref": "payment.receipt_id"}
```

- Путь записывается через точку; индексы массивов указываются числами (`"items.0.id"`).
- Можно указать значение по умолчанию на случай, если поле отсутствует или предыдущий шаг был пропущен через `when`:
  ```json
  {"$ref": "optional_step.comment", "default": "без комментария"}
  ```
- Ссылка обязана указывать на шаг, который объявлен **раньше** текущего.

### 2. Строковый шаблон — `$template`

```json
{"$template": "Возврат по чеку {receipt.id} на сумму {receipt.amount} коп."}
```

- Подставляет значения из предыдущих шагов (`{step.field}`) или из текущего элемента `for_each` (`{@item}` / `{@item.field}`).
- Числа и булевы значения форматируются строкой (`true` / `false`), объекты/списки сериализуются в JSON.

### 3. Элемент цикла — `$item` (только при наличии `for_each`)

- `{"$item": ""}` — сам элемент массива (например, строка ID в списке `["id1", "id2"]`).
- `{"$item": "receipt_id"}` — вложенное поле элемента (поддерживаются пути через точку и опциональный `"default"`).
- Результатом шага с `for_each` становится массив ответов по каждому элементу. Если у шага задано `"on_error": "continue"`, упавшая итерация записывается в массив как `{"error": "..."}`.

### 4. Входной параметр кастомного действия — `$input` (только внутри `save_action`)

В планах, сохраняемых через `save_action`, можно ссылаться на входные параметры, объявленные в `input_schema.properties`:

- `{"$input": "payment_id"}` или `{"$input": "customer.id", "default": "anon"}`
- `{"$template": "Заказ {@input.order_id}: чек {r.id}"}`

В обычных разовых вызовах `execute(plan)` использование `$input` и `{@input.*}` запрещено на уровне валидации.

---

## Условия `when`

```json
"when": {
  "ref": "payment.status",
  "eq": "pending"
}
```

В объекте `when` указывается `ref` (путь к полю более раннего шага) и **ровно один** оператор:

| Оператор | Тип значения | Поведение |
| --- | --- | --- |
| `eq` | любой JSON | Истина, если поле найдено и равно значению (поддерживает `false` и `null`) |
| `neq` | любой JSON | Истина, если поле найдено и не равно значению |
| `in` | массив JSON | Истина, если поле найдено и входит в указанный список |
| `exists` | `boolean` | `true` — поле существует; `false` — поле отсутствует (в т.ч. если шаг был пропущен) |

---

## Ограничения безопасности

- Максимум **50 шагов** в одном плане (`MAX_STEPS = 50`).
- Максимум **50 элементов** в одном `for_each` (`MAX_FOREACH_ITEMS = 50`).
- Максимум **100 REST-вызовов** суммарно на весь план (`MAX_TOTAL_CALLS = 100`).

---

## Примеры планов

### 1. Один шаг (простой запрос)

```json
{
  "steps": [
    {
      "id": "payments",
      "tool": "list_payments",
      "arguments": {"status": "succeeded", "limit": 10}
    }
  ],
  "return": ["payments"]
}
```

### 2. Цепочка со ссылкой `$ref` (создать платёж → получить чек)

```json
{
  "steps": [
    {
      "id": "p",
      "tool": "create_payment",
      "arguments": {"body": {"amount": 1500, "description": "Заказ #101"}}
    },
    {
      "id": "r",
      "tool": "get_receipt",
      "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}
    }
  ],
  "return": ["p", "r"]
}
```

### 3. Цепочка с `$ref` и `$template` (оформление возврата с комментарием)

```json
{
  "steps": [
    {
      "id": "p",
      "tool": "get_payment",
      "arguments": {"payment_id": "demo-2"}
    },
    {
      "id": "r",
      "tool": "get_receipt",
      "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}
    },
    {
      "id": "refund",
      "tool": "create_refund",
      "arguments": {
        "body": {
          "payment_id": {"$ref": "p.id"},
          "reason": {"$template": "Возврат по чеку {r.id} на сумму {r.amount} коп."}
        }
      }
    }
  ],
  "return": ["refund"]
}
```

### 4. Пакетная обработка `for_each` + `$item` (получить чеки для всех успешных платежей)

```json
{
  "steps": [
    {
      "id": "succeeded",
      "tool": "list_payments",
      "arguments": {"status": "succeeded"}
    },
    {
      "id": "receipts",
      "tool": "get_receipt",
      "for_each": {"$ref": "succeeded"},
      "arguments": {"receipt_id": {"$item": "receipt_id"}}
    }
  ],
  "return": ["receipts"]
}
```

### 5. Условное выполнение `when` + устойчивость к ошибкам `on_error: "continue"`

```json
{
  "steps": [
    {
      "id": "p3",
      "tool": "get_payment",
      "arguments": {"payment_id": "demo-3"}
    },
    {
      "id": "capture_p3",
      "tool": "capture_payment",
      "when": {"ref": "p3.status", "eq": "pending"},
      "arguments": {"payment_id": {"$ref": "p3.id"}}
    },
    {
      "id": "optional_missing",
      "tool": "get_payment",
      "on_error": "continue",
      "arguments": {"payment_id": "unknown-id"}
    }
  ],
  "return": ["capture_p3", "optional_missing"]
}
```

---

## Режим репетиции (`dry_run: true`)

Вызов `execute(plan=..., dry_run=true)` (а также `POST /api/execute` с `"dry_run": true`) прогоняет план в режиме анализа последствий **без реальных мутаций**:
- все `GET`-шаги выполняются по-настоящему, чтобы подставить актуальные элементы `for_each` и условия `when`;
- `GET`-шаги, зависящие от результатов предыдущих мутаций, симулируются и помечаются как `simulated_dependent_read`;
- ни один `POST`/`PUT`/`PATCH`/`DELETE` шаг не отправляется в REST API и не попадает в HITL-очередь;
- в ответе возвращаются `summary` (`read_calls_executed`, `mutations_planned`, `steps_skipped`, `affected_tools`, `affected_ids`, `total_amount_minor`, `risky_steps_count`, `would_require_approval`), `planned_mutations` (каждая с `depends_on`), `read_results` и `step_trace`.
