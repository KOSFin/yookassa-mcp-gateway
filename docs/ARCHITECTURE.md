# Архитектура MCP-шлюза

Документ описывает внутреннее устройство всех модулей проекта, жизненный цикл обновления OpenAPI и механизмы безопасности.

---

## 1. Как всё устроено

### Компилятор OpenAPI — [gateway/compiler.py](../gateway/compiler.py)
Отвечает за загрузку OpenAPI 3.0/3.1 (YAML или JSON) по HTTP(S) или с диска и динамическую сборку каталога `Tool` в памяти без генерации промежуточных Python-файлов.

- `fetch_openapi(source, http, etag, last_modified)` возвращает `LoadedSpec` с SHA-256 хэшем байтов спецификации и HTTP-заголовками кэширования (`ETag`, `Last-Modified`). Если сервер отвечает `304 Not Modified`, повторная компиляция не запускается.
- `compile_openapi(document)` обходит `paths` и собирает для каждой операции:
  - имя (`operationId` или fallback вида `get_payments_payment_id`);
  - `summary`, `description`, `tags`, HTTP-метод и шаблон пути;
  - объединённую JSON Schema входных аргументов (`path`, `query`, `header` и `body` для `application/json`) с разрешением локальных `$ref`;
  - JSON Schema первого успешного ответа (`2xx` / `2XX`, `application/json`).
- **Особенности совместимости со спецификацией ЮKassa ([specs/yookassa.yaml](../specs/yookassa.yaml))**:
  - У всех 36 операций в спецификации отсутствует `operationId` — компилятор строит предсказуемые имена из метода и пути (`post_payments`, `get_payouts_search` и т.д.).
  - 14 операций требуют заголовок `Idempotence-Key`. Компилятор отмечает этот параметр флагом `auto_idempotence=True` и не делает его обязательным в `input_schema`: если клиент не передал ключ, шлюз автоматически подставляет `uuid4()`.
  - Операция `GET /payouts/search` использует query-параметр `metadata` со стилем `style: deepObject, explode: true`. Компилятор и реестр поддерживают его сериализацию в вид `metadata[key]=value`.
  - В 4 схемах спецификации ЮKassa (`ReceiptItemSupplier.properties.phone`, `FirstName`, `LastName`, `MiddleName`) присутствуют PCRE/ECMA-регулярные выражения, которые не принимаются Python `re.compile()` и вызывали `SchemaError` в `Draft202012Validator`. При компиляции такие невалидные для Python `pattern` переносятся в `x-original-pattern`, благодаря чему собираются **все 36 из 36 операций**.
  - Конструкция OpenAPI 3.0 `nullable: true` преобразуется в JSON Schema Draft 2020-12 (`type: [..., "null"]` или добавление `{"type": "null"}` в `oneOf`/`anyOf`).

### Менеджер каталога и автоматический watcher — [gateway/watcher.py](../gateway/watcher.py)
`CatalogManager` координирует первичную загрузку, ручной `POST /reload` и периодический фоновый опрос OpenAPI:

```mermaid
sequenceDiagram
    participant API as "REST API / OpenAPI файл"
    participant W as "CatalogManager.watch_loop"
    participant C as "OpenAPI Compiler"
    participant R as "ToolRegistry"

    loop Каждые OPENAPI_POLL_INTERVAL сек
        W->>API: GET (If-None-Match / read_bytes)
        alt 304 Not Modified или SHA-256 совпал
            API-->>W: Без изменений
        else Спецификация обновилась
            API-->>W: Новые байты OpenAPI
            W->>C: compile_openapi() в thread pool
            alt Ошибка парсинга/схемы
                C-->>W: Исключение (запись в last_error)
                Note over R: Прежний рабочий каталог сохраняется!
            else Успех
                W->>R: replace(tools) атомарно под Lock
            end
        end
    end
```

### Реестр, официальный MCP ЮKassa и кастомные действия — [gateway/registry.py](../gateway/registry.py), [gateway/upstream.py](../gateway/upstream.py), [gateway/actions.py](../gateway/actions.py)
`ToolRegistry` объединяет три слоя инструментов в одном общем пуле:
1. **Официальный MCP ЮKassa (`source="upstream_mcp"`, тег `Official MCP`)** — подключается через `UpstreamMCPBridge` (`StreamableHttpTransport` + `Authorization: Bearer <token>`). При совпадении имени с OpenAPI автоматически добавляется префикс `mcp_`.
2. **OpenAPI-операции (`source="openapi"`)** — обновляются атомарно через `replace(tools)` при ручном `POST /reload` или фоновом поллинге OpenAPI.
3. **Кастомные действия продавца (`source="custom"`, `method="ACTION"`, `path="custom://<name>"`)** — создаются любым подключённым агентом через `save_action(...)`, сохраняются `ActionStore` атомарно в `CUSTOM_ACTIONS_DIR/<name>.json` и **не затираются** при обновлении OpenAPI.

- `register_action(action)` проверяет валидность JSON Schema (`type: "object"`), валидирует план с контекстом допустимых `$input`-ключей, запрещает перезапись OpenAPI и upstream MCP операций, а также обнаруживает прямые и косвенные циклы зависимостей через DFS.
- `snapshot()` создаёт неглубокую копию всех словарей на время выполнения плана, поэтому параллельный reload или сохранение нового действия не ломает уже запущенную цепочку шагов.
- `call(name, arguments)` при вызове `custom`-действия проверяет входные аргументы по `input_schema` и рекурсивно запускает его `plan` в `execute_plan(...)` с общим лимитом вызовов `MAX_TOTAL_CALLS = 100` и ограничением глубины `MAX_ACTION_DEPTH = 4`.
- Для REST-операций (`source="openapi"`) заголовки `default_headers` (Basic/Bearer из `GatewayConfig`) накладываются последними, а при ошибках `4xx/5xx` извлекается краткое сообщение (`detail`/`description`/`message`/`error`, до 200 символов).

### Контур подтверждения (HITL) — [gateway/policy.py](../gateway/policy.py)
При `REQUIRE_APPROVAL=true` `ApprovalPolicy.inspect_plan()` анализирует каждый шаг плана (включая вложенные шаги кастомных действий) на три класса рисков:
1. HTTP-метод `DELETE`;
2. финансово-опасные имена/пути (`refund`, `cancel`, `payout`, `delete`, `deactivate`);
3. крупная сумма в `body.amount` (число в копейках или объект ЮKassa `{"value": "..."}` ≥ `APPROVAL_AMOUNT_THRESHOLD`).

Если найден хотя бы один риск и не передан валидный `approval_id`, `execute` **не совершает ни одного REST-запроса**, а сохраняет план с SHA-256 хэшем в `ApprovalStore` и возвращает `{"status": "approval_required", "approval_id": ...}`. Подтвердить или отклонить операцию человек может в веб-дашборде (`/ui`) или через `POST /approvals/{id}/approve|reject` (при этом проверка `plan_hash` исключает подмену плана).

### Телеметрия экономии токенов — [gateway/metrics.py](../gateway/metrics.py)
`GatewayMetrics` рассчитывает детерминированную оценку токенов по компактному JSON:
- сравнивает реальный размер `tools/list` всех операций каталога (`naive_tokens`) и размер 3 метаинструментов шлюза (`gateway_tokens`);
- фиксирует фактические потраченные токены на ответы `search`, число реальных REST-вызовов и сэкономленные LLM-раунды (`max(0, rest_calls - 1)` при успешном многошаговом `execute`).

### Гибридный поиск (Regex/фильтры + Code Mode) — [gateway/codemode.py](../gateway/codemode.py)

Инструмент `search` объединяет два взаимоисключающих режима работы по одному и тому же каталогу в памяти:

1. **Серверный фильтр (`filter_catalog`)** — принимает `query` (regex, с безопасным экранированием при невалидном регулярном выражении), `names`, `tag`, `method` и `include_schemas` (по умолчанию `False`):
   - По умолчанию возвращает только компактные метаданные (`name`, `method`, `path`, `tags`, `description`, `required_args`) — без тяжёлых JSON-схем.
   - Поиск по `query` идёт по объединённой строке `"{name} {method} {path} {tags} {description}"`.
   - Идеально для быстрого поиска ручек без риска синтаксических ошибок Python у небольших моделей.
2. **Code Mode (`search_catalog`)** — принимает Python-выражение `code` и выполняет его в изолированном подпроцессе `AsyncMonty` над списком словарей `tools` с ключами:
   `name`, `description`, `method`, `path`, `tags`, `required_args`, `source`, `input_schema`, `response_schema`.
   - Незаменим, когда `include_schemas=True` превышает лимит 16 КиБ (например, `post_payments` в ЮKassa) или модели нужна произвольная проекция / агрегация по каталогу.

Подробности и ограничения см. в разделе «Безопасность».

### Процессор планов и режим Dry-Run — [gateway/executor.py](../gateway/executor.py)
`Plan`, `execute_plan(plan, registry)` и `dry_run_plan(plan, registry)` реализуют декларативную оркестрацию REST-операций:
- предварительная проверка существования всех инструментов и графа зависимостей до первого сетевого запроса;
- подстановка значений `$ref` (с опциональным `default`), строковых шаблонов `$template`, циклов `for_each` с `$item`, условий `when` (`eq`, `neq`, `in`, `exists`) и политики ошибок `on_error` (`stop` / `continue`);
- **`dry_run_plan`**: выполняет только безопасные `GET`-шаги (чтобы развернуть `for_each` и оценить условия `when`), симулирует ответы отложенных `GET`-шагов, зависящих от мутаций (`simulated_dependent_read`), блокирует запись и формирует полную сводку последствий `summary` (`affected_ids`, `affected_tools`, `total_amount_minor`, `risky_steps_count`, `would_require_approval`, `planned_mutations` с `depends_on` и `step_trace`).

Подробнее — в [docs/PLAN_DSL.md](PLAN_DSL.md).

### Мультиагентные роли, пакеты и вебхуки — [gateway/scopes.py](../gateway/scopes.py), [gateway/packs.py](../gateway/packs.py), [gateway/webhooks.py](../gateway/webhooks.py)
- **`scopes.py`**: определяет роли `analyst` (только `GET`), `support` (`GET`, создание платежей/чеков, возвраты и подтверждения до 50 000 коп. под контролем HITL; блокирует теги `Payouts`, `Webhooks`, `Settings`, `POS links`, `Personal data`) и `admin` (полный доступ + `save_action`). `AgentRegistry` хранит токены в памяти (`_by_token`), включает `strict_auth=true` при непустом `AGENT_TOKENS`, выдаёт новые ключи через `POST /agents` и отдаёт только маскированный `token_preview` в ответах `/agents`.
- **`packs.py`**: встроенные наборы бизнес-сценариев (`shop_starter`, `yookassa_pro`), которые фильтруются по доступным в текущем каталоге инструментам и устанавливаются в 1 клик (`POST /packs/{id}/install`).
- **`webhooks.py`**: сохраняет правила подписки в `_webhook_rules.json` (файл пропускается при загрузке `CustomAction`) и при `POST /webhooks/yookassa` извлекает параметры через dot-path (например, `object.id`), после чего прогоняет целевое действие через `ApprovalPolicy`, `dry_run_plan` или `execute_plan`.

### MCP-сервер, дашборд и скачиваемый Skill — [gateway/main.py](../gateway/main.py), [gateway/ui/index.html](../gateway/ui/index.html), [gateway/config.py](../gateway/config.py)
Оборачивает компоненты в `FastMCP` со Streamable HTTP (`/mcp`), регистрирует 3 метаинструмента (`search`, `execute`, `save_action`), MCP-ресурс `gateway://skill` и предоставляет HTTP-маршруты:
- `GET /ui` (и редирект с `/`) — 7-вкладочный дашборд: маппинг OpenAPI ↔ MCP, песочница + Dry-Run карточка последствий, витрина бизнес-паков, HITL-очередь, мастер подключения и ролей, симулятор/правила вебхуков ЮKassa и журнал запросов с ролями;
- `GET /metrics` и `GET /mapping` — JSON API для телеметрии токенов (в т.ч. по агентам) и карты сопоставления;
- `GET /approvals`, `POST /approvals/{id}/approve|reject`, `GET/POST /policy` — управление HITL;
- `GET /packs`, `POST /packs/{id}/install` — витрина и установка бизнес-паков;
- `GET /roles`, `GET/POST/DELETE /agents` — роли доступа и выпуск API-ключей агентам;
- `GET/POST/DELETE /webhooks/rules`, `GET /webhooks/log`, `POST /webhooks/yookassa` — правила, лог и обработчик вебхуков;
- `GET /skill` — отдаёт [skills/yookassa-mcp-gateway/SKILL.md](../skills/yookassa-mcp-gateway/SKILL.md);
- `GET /health`, `GET /catalog`, `GET /actions`, `DELETE /actions/{name}`, `POST /reload`.

### CLI-агент — [agent/main.py](../agent/main.py)
Минималистичный агент поверх `fastmcp.Client` и `openai.AsyncOpenAI`:
- загружает из MCP только `search` и `execute`;
- поддерживает одиночный режим, интерактивный REPL (`-i`) и трассировку (`-v`);
- дедуплицирует идентичные вызовы инструментов в пределах одного ответа LLM и безопасно обрабатывает оборванный JSON аргументов от небольших локальных моделей.

---

## 2. Поток выполнения запроса пользователя

```mermaid
sequenceDiagram
    participant U as "Пользователь"
    participant A as "LLM / CLI-агент"
    participant MCP as "MCP-шлюз (/mcp)"
    participant M as "Monty Sandbox"
    participant EX as "Plan Executor"
    participant API as "REST API"

    U->>A: Задача (например, чек по платежу + возврат)
    A->>MCP: search("[{'name': t['name'], 'tags': t['tags']} for t in tools]")
    MCP->>M: Выполнить код без сети/ФС
    M-->>MCP: Компактный список операций
    MCP-->>A: result
    A->>MCP: search("[t['input_schema'] for t in tools if t['name'] == ...]")
    MCP-->>A: Нужные схемы аргументов
    A->>MCP: execute(plan={steps: [...], return: [...]})
    MCP->>EX: Валидация Plan + snapshot()
    loop Шаги плана (с $ref, for_each, when)
        EX->>API: REST-запрос (HTTPX)
        API-->>EX: JSON-ответ (сохраняется локально в results)
    end
    EX-->>MCP: Только шаги из return
    MCP-->>A: Конечный результат
    A-->>U: Итоговый ответ
```

---

## 3. Модель безопасности

1. **Изоляция поиска (`search`)**:
   - используется отдельный процесс `AsyncMonty` (никаких `eval`/`exec` в основном процессе);
   - код поиска ограничен **4 КиБ**, время выполнения — **250 мс**, память — **16 МиБ**, размер возвращаемого JSON — **16 КиБ**;
   - в песочницу не передаются сеть, файловая система, переменные окружения и HTTP-клиенты.
2. **Фиксированный целевой API (защита от SSRF)**:
   - все REST-запросы идут строго на `REST_BASE_URL`;
   - поле `servers` внутри OpenAPI игнорируется;
   - `follow_redirects=False` — HTTP-редиректы не выполняются.
3. **Защита путей и заголовков**:
   - path-параметры проверяются на пустые значения, `.`, `..`, `/`, `\` и URL-экранируются через `quote(..., safe="")`;
   - значения заголовков отклоняются при наличии `\r` или `\n`;
   - служебные и чувствительные заголовки (`Host`, `Authorization`, `Proxy-Authorization`, `Cookie`, `Content-Length`, `Transfer-Encoding`, `Connection`, `Upgrade`) заблокированы для пользовательских аргументов (`BLOCKED_HEADERS`);
   - учётные данные из `GatewayConfig` подставляются в `ToolRegistry` в самом конце и недоступны ни модели, ни коду в Monty.
4. **Бюджеты выполнения планов (`execute`)**:
   - максимум **50 шагов** в плане (`MAX_STEPS`);
   - максимум **50 элементов** в одном `for_each` (`MAX_FOREACH_ITEMS`);
   - максимум **100 реальных HTTP-вызовов** на весь план (`MAX_TOTAL_CALLS`).
