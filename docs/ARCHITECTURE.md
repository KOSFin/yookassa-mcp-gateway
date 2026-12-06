# Архитектура YooGate MCP

Документ описывает внутреннее устройство модулей **YooGate MCP**, жизненный цикл синхронизации официального MCP ЮKassa и OpenAPI REST API v3, модель мультиаккаунтности и контур безопасности.

---

## 1. Общая схема взаимодействия

![Архитектура YooGate MCP](assets/architecture.png)

YooGate MCP работает как единая точка входа по протоколу **MCP Streamable HTTP (`/mcp`)** и объединяет три слоя инструментов в одном каталоге:

1. **Официальный MCP ЮKassa (`source="upstream_mcp"`, тег `Official MCP`)** — подключается к `https://mcp.yookassa.ru/hackathon` (9 инструментов: `create_payment`, `get_payment`, `get_payments`, `create_invoice`, `get_invoice`, `create_refund`, `get_refund`, `get_refunds`, `get_receipts`). Имеет **приоритет** над дублирующимися операциями REST API v3. Динамическая совместимость версий MCP: шлюз автоматически поддерживает оба формата имён списков (`get_payments` / `get_payments_list`, `get_refunds` / `get_refunds_list`), поэтому сценарии работают с любой версией сервера без ручных правок.
2. **REST API v3 ЮKassa (`source="openapi"`)** — компилируется на лету из внешней спецификации [`specs/yookassa.yaml`](../specs/yookassa.yaml) (36 операций, включая 27 дополнительных методов: двухстадийный `capture`/`cancel`, выплаты, сделки, вебхуки, настройки магазина `/me` и др.; при подключении к live REST API v3 `https://api.yookassa.ru/v3` шлюз подставляет HTTP Basic Auth из `shopId` и `SecretKey` на сервере) + опциональный Dynamic OpenAPI Overlay (`_openapi_overlay.json`).
3. **Кастомные действия мерчанта (`source="custom"`)** — составные многошаговые сценарии, созданные агентами через `save_action(...)` или установленные из бизнес-паков (`gateway/packs.py`), изолированные по аккаунтам (`gateway/accounts.py`).

В `tools/list` языковая модель всегда видит только **3 метаинструмента** (`search`, `execute`, `save_action`). На живом стенде это **1 692 токена** вместо **102 066** для 45 инструментов (**98,3% экономии**, 60,3×); офлайн-замер `scripts/benchmark_tokens.py` по статическому снимку схем даёт **1 415** вместо **93 892** (**98,5%**, 66,35×).

---

## 2. Устройство модулей

### Компилятор OpenAPI — [gateway/compiler.py](../gateway/compiler.py)
Отвечает за загрузку внешней OpenAPI 3.0/3.1 спецификации (YAML или JSON) по HTTP(S) или с диска и динамическую сборку объектов `Tool` в памяти без генерации промежуточного кода.

- `fetch_openapi(source, http, etag, last_modified)` возвращает `LoadedSpec` с SHA-256 хэшем байтов спецификации и заголовками HTTP-кэширования (`ETag`, `Last-Modified`). При ответе `304 Not Modified` перекомпиляция не выполняется.
- `compile_openapi(document)` для каждой операции извлекает имя (`operationId` или предсказуемый fallback вида `post_payments`, `get_payouts_search`), `summary`, `description`, `tags`, HTTP-метод, путь, объединённую JSON Schema входных параметров (`path`, `query`, `header`, `body`) с раскрытием локальных `$ref` в `$defs` и схему первого успешного ответа `2xx`.
- **Совместимость со спецификацией ЮKassa ([specs/yookassa.yaml](../specs/yookassa.yaml))**:
  - 14 операций требуют заголовок `Idempotence-Key` — компилятор помечает их флагом `auto_idempotence=True`, позволяя шлюзу автоматически подставлять `uuid4()` при отсутствии ключа.
  - `GET /payouts/search` использует `metadata` со стилем `style: deepObject, explode: true` (`metadata[key]=value`).
  - Несовместимые с Python `re.compile()` регулярные выражения в 4 полях (`ReceiptItemSupplier.phone`, `FirstName`, `LastName`, `MiddleName`) безопасно переносятся в `x-original-pattern`, обеспечивая компиляцию **36 из 36 операций** без единого пропуска.
  - Конструкция OpenAPI 3.0 `nullable: true` преобразуется в JSON Schema Draft 2020-12.

### Менеджер каталога, Overlay и Watcher — [gateway/watcher.py](../gateway/watcher.py)
`CatalogManager` управляет первичной загрузкой, ручным `POST /reload`, фоновым опросом OpenAPI, синхронизацией `UpstreamMCPBridge` и динамическим оверлеем (`_openapi_overlay.json` через `/openapi/custom`):

```mermaid
sequenceDiagram
    participant API as "OpenAPI URL / specs/yookassa.yaml"
    participant W as "CatalogManager.watch_loop"
    participant C as "OpenAPI Compiler"
    participant R as "ToolRegistry"

    loop Каждые OPENAPI_POLL_INTERVAL сек
        W->>API: GET (If-None-Match / read_bytes)
        alt 304 Not Modified или SHA-256 совпал
            API-->>W: Без изменений
        else Спецификация или Overlay обновились
            API-->>W: Новые байты OpenAPI
            W->>C: compile_openapi() в thread pool
            alt Ошибка парсинга или схемы
                C-->>W: Исключение (запись в last_error)
                Note over R: Предыдущий рабочий каталог сохраняется!
            else Успех
                W->>R: replace(tools) атомарно под Lock
            end
        end
    end
```

### Реестр, мост Official MCP, кастомные действия и аккаунты — [gateway/registry.py](../gateway/registry.py), [gateway/upstream.py](../gateway/upstream.py), [gateway/actions.py](../gateway/actions.py), [gateway/accounts.py](../gateway/accounts.py)
- **`UpstreamMCPBridge` (`upstream.py`)**: подключается к `https://mcp.yookassa.ru/hackathon` по Streamable HTTP с заголовком `Authorization: Bearer <UPSTREAM_MCP_TOKEN>`. Инструменты получают `source="upstream_mcp"` и тег `Official MCP`. При коллизии имён с OpenAPI применяется настраиваемый префикс (или приоритетное разрешение).
- **`ToolRegistry` (`registry.py`)**: объединяет `upstream_mcp`, `openapi` и `custom`. Метод `snapshot()` снимает согласованный срез каталога на время выполнения плана, а `for_account(account_id)` изолирует кастомные действия конкретного мерчанта. Включает безопасные ретраи для `GET`, автогенерацию `Idempotence-Key`, усечение сверхкрупных ответов (`MAX_RESPONSE_BYTES`) и **`DuplicateGuard`** (блокировка идентичных мутаций в пределах `DEDUP_WINDOW_SECS`).
- **`ActionStore` (`actions.py`)**: сохраняет кастомные действия в `CUSTOM_ACTIONS_DIR` (переживают перезапуск и обновление OpenAPI), валидирует JSON Schema, `$input`-параметры и отсутствие циклических зависимостей (DFS, `MAX_ACTION_DEPTH = 4`).
- **`AccountRegistry` (`accounts.py`)**: обеспечивает мультиаккаунтность (вход по нику для стенда и разделение по мерчантам в SQLite) — у каждого аккаунта свои кастомные действия, выпущенные агенты и счётчики экономии токенов.

### Гибридный поиск — [gateway/codemode.py](../gateway/codemode.py)
1. **Серверный фильтр (`filter_catalog`)**: принимает `query` (regex с безопасным экранированием), `names`, `tag`, `method`, `include_schemas`, `compact` (сжатая структура для тяжёлых схем вроде `post_payments`) и `include_response_schema`.
2. **Code Mode (`search_catalog`)**: выполняет Python-выражение `code` в изолированном подпроцессе `AsyncMonty` над списком `tools` (без сети, ФС и переменных окружения).

### Процессор планов и режим Dry-Run — [gateway/executor.py](../gateway/executor.py)
`Plan`, `execute_plan_with_stats(...)` и `dry_run_plan(...)` реализуют декларативную оркестрацию:
- предварительная валидация всех шагов, графа ссылок `$ref`, шаблонов `$template`, циклов `for_each`/`$item`, условий `when` (`eq`, `neq`, `in`, `exists`) и политики ошибок `on_error` (`stop`/`continue`);
- **Runtime-проверка RBAC и HITL**: помимо статической проверки плана до запуска, суммы и целевые параметры проверяются **в момент раскрытия динамических выражений (`$ref`, `$item`, `$input`)**, что закрывает обход лимитов через косвенные подстановки;
- **`dry_run_plan`**: реально выполняет только `GET`-шаги (чтобы развернуть `for_each` и вычислить `when`), симулирует зависимые чтения (`simulated_dependent_read`), блокирует любые мутации и возвращает полную сводку последствий (`affected_ids`, `planned_mutations`, `total_amount_minor`, `risky_steps_count`, `would_require_approval`, `step_trace`).

Подробный справочник формата планов — в [docs/PLAN_DSL.md](PLAN_DSL.md).

### Контур подтверждения (HITL) с защитой от гонки — [gateway/policy.py](../gateway/policy.py)
При `REQUIRE_APPROVAL=true` `ApprovalPolicy` анализирует все шаги плана (включая развёрнутые кастомные действия и вычисленные runtime-значения) на три класса рисков:
1. HTTP-метод `DELETE`;
2. финансово-критичные имена/пути (`refund`, `cancel`, `payout`, `delete`, `deactivate`);
3. крупная сумма в `amount` / `body.amount` (число в копейках или объект ЮKassa `{"value": "..."}` ≥ `APPROVAL_AMOUNT_THRESHOLD`).

Жизненный цикл заявки в `ApprovalStore` (с персистентностью в SQLite WAL):
- при обнаружении риска `execute` не делает мутирующих запросов, фиксирует SHA-256 хэш плана (`plan_hash`) и возвращает `{"status": "approval_required", "approval_id": ...}`;
- при подтверждении выполняется **атомарный переход состояния `pending → approved → executing → executed`** (или `failed`) под блокировкой, что исключает гонку (TOCTOU) и двойное исполнение одного `approval_id`;
- при повторном вызове `execute(plan, approval_id=...)` проверяется точное совпадение `plan_hash`, что исключает подмену аргументов после одобрения.

### Мультиагентные роли и SHA-256 токены — [gateway/scopes.py](../gateway/scopes.py)
- Встроенные роли: `analyst` (`GET`/`HEAD`/`OPTIONS` + read-only инструменты Official MCP и read-only кастомные действия, см. [SECURITY.md](SECURITY.md#3-ролевой-контроль-доступа-rbac-и-runtime-проверка-сумм)), `support` (`GET`, создание платежей/счетов/чеков, возвраты/подтверждения до 50 000 коп. с блокировкой тегов `Payouts`, `Webhooks`, `Settings`, `POS links`, `Personal data`) и `admin` (полный доступ + `save_action`), плюс произвольные кастомные роли через `POST /roles`.
- **Хранение токенов**: `AgentRegistry` хранит в SQLite и в оперативном индексе **`_by_token_hash`** исключительно **SHA-256 хэши** выпущенных Bearer-токенов (с кэшем проверки для быстрого доступа на горячем пути `/mcp`). Открытый токен (`yk_mcp_...`) возвращается ровно один раз при создании (`POST /agents`); в списках отображается только маскированный `token_preview`.
- При непустом `AGENT_TOKENS` или создании динамических агентов в защищённом режиме активируется строгая проверка токена (`strict_auth=true`).

### Бизнес-паки и вебхуки — [gateway/packs.py](../gateway/packs.py), [gateway/webhooks.py](../gateway/webhooks.py)
- **`packs.py`**: встроенные 1-клик наборы сценариев, фильтруемые по совместимости с текущим каталогом:
  - `yookassa_hackathon_pro` — 5 сценариев поверх Official MCP `/hackathon` + REST v3: платёж с чеком 54-ФЗ и `save_payment_method`, автоплатёж по `payment_method_id`, аудит платежа (платёж + чеки + возвраты), возврат с чеком (`yk_refund_with_receipt`, всегда HITL), гибридный `capture` ожидающего платежа;
  - `yookassa_pro` — аудит платежа (платёж + чеки + возвраты) и список `waiting_for_capture` поверх OpenAPI REST API v3;
  - `yookassa_sandbox_mcp` и `shop_starter` — наборы для песочницы и локального демо-стенда.
- **`webhooks.py`**: мультиаккаунтные правила подписки на события ЮKassa (например, `payment.waiting_for_capture`, `payment.succeeded`, с изоляцией правил, симуляции и журнала доставок по `account_id`), извлечение аргументов по dot-path (`object.id`) и прогон целевого действия через `ApprovalPolicy` / `dry_run` / `execute`.

### Телеметрия, персистентность и веб-интерфейс — [gateway/metrics.py](../gateway/metrics.py), [gateway/storage.py](../gateway/storage.py), [gateway/main.py](../gateway/main.py), [gateway/ui/index.html](../gateway/ui/index.html)
- **`GatewayMetrics`**: детерминированный расчёт байт/токенов, сэкономленных LLM-раундов и журнал событий с разбивкой по аккаунтам (`account_id`) и ролям агентов.
- **`GatewayStorage`**: SQLite в режиме WAL (`/data/gateway.db`) для агентов (SHA-256 хэши), аккаунтов, HITL-заявок, политики, правил вебхуков, метрик и журнала аудита.
- **HTTP и UI-маршруты (`gateway/main.py`)**:
  - `GET /` (старый адрес `/ui` отдаёт редирект `307` на `/`) — модульный веб-кабинет (`gateway/ui/index.html` + `styles.css` + `app.js`, статика отдаётся через `/assets/*` с path-traversal защитой и SVG sandbox CSP) на дизайн-языке ЛК ЮKassa из **11 разделов**: Главная (`#home`), Подтверждения HITL (`#approvals`), Журнал (`#logs`), Подключение MCP (`#connect`), Инструменты (`#tools`), Сценарии (`#scenarios`), единая split-Песочница (`#sandbox`, включая проверку RBAC через `simulate_role` строго в `dry_run`), Вебхуки (`#webhooks`), Доступ и роли (`#access`), О шлюзе и OpenAPI (`#about`) и встроенная Документация (`#docs`). 1-клик демо — `POST /api/demo/run`, симулятор вебхуков — `POST /webhooks/simulate` (только администратор, все правила принудительно в `dry_run`).
  - `GET /api/dashboard` — единый агрегированный снимок для быстрого рендера UI (статус, метрики, каталог, роли, паки, политика, `demo_mode`, multi-account срез).
  - `GET /ready` и `GET /health` — readiness/liveness пробы (для Dokploy/Docker `HEALTHCHECK`).
  - `GET /skill` и MCP-ресурс `gateway://skill` — скачиваемый [`SKILL.md`](../skills/yookassa-mcp-gateway/SKILL.md).
  - Управляющие маршруты (`/policy`, `/approvals`, `/agents`, `/roles`, `/packs`, `/openapi/custom`, `/webhooks/*`, `/reload`, `/admin/*`), защищённые `X-Admin-Key` и политикой `DEMO_MODE`. Полный справочник: [docs/API_REFERENCE.md](API_REFERENCE.md).

---

## 3. Поток выполнения запроса

```mermaid
sequenceDiagram
    participant U as "Мерчант / Покупатель"
    participant A as "AI-агент (Cursor / Claude / Qwen)"
    participant GW as "YooGate MCP (/mcp)"
    participant SEC as "RBAC + HITL + Dry-Run"
    participant UP as "Official MCP (/hackathon) / REST v3"

    U->>A: Задача (например, сверка чеков или возврат)
    A->>GW: search(query="payment|receipt") [Bearer SHA-256]
    GW-->>A: Компактный список разрешённых ролью инструментов
    A->>GW: execute(plan={...}, dry_run=true)
    GW->>SEC: Проверка роли, лимитов сумм и симуляция мутаций
    SEC-->>A: Сводка последствий (affected_ids, total_amount_minor)
    A->>GW: execute(plan={...}, dry_run=false)
    alt Рискованная операция и HITL включён
        SEC-->>A: approval_required (approval_id + plan_hash)
        U->>GW: POST /approvals/{id}/approve (атомарно approved -> executing)
        GW->>UP: Выполнение плана с авто-Idempotence-Key
        UP-->>GW: JSON-результат
    else Безопасная операция или в рамках лимита
        GW->>UP: Выполнение шагов плана ($ref, for_each, when)
        UP-->>GW: JSON-результат
    end
    GW-->>A: Только шаги из plan.return
    A-->>U: Итоговый ответ
```

---

## 4. Модель безопасности

![Контур безопасности YooGate MCP](assets/security-flow.png)

1. **Изоляция секретов ЮKassa**: учётные данные (`REST_BASIC_AUTH_USER` / `REST_BASIC_AUTH_PASSWORD` (`SecretKey`), `REST_BEARER_TOKEN`, `UPSTREAM_MCP_TOKEN`) подставляются только на исходящих HTTP-запросах шлюза и недоступны LLM, Monty и клиентским API.
2. **Хранение токенов агентов**: в SQLite и памяти хранятся только SHA-256 хэши (`_by_token_hash`), сравнение идёт по хэшу с кэшированием.
3. **Изоляция Code Mode (`search`)**: отдельный процесс `AsyncMonty` (код ≤ 4 КиБ, CPU ≤ 250 мс, RAM ≤ 16 МиБ, вывод ≤ 16 КиБ, без сети и ФС).
4. **Защита от SSRF и инъекций заголовков**: все REST-запросы идут строго на `REST_BASE_URL` с `follow_redirects=False`, поле `servers` из OpenAPI игнорируется, path-параметры экранируются, `BLOCKED_HEADERS` заблокированы для пользовательских аргументов.
5. **Защита периметра (`gateway/security.py`)**: проверка `X-Admin-Key`, секрета и официальных CIDR ЮKassa для `/webhooks/yookassa`, корректное извлечение клиентского IP (крайний правый недоверенный хоп `X-Forwarded-For` и `CF-Connecting-IP` от TCP-пиров из `TRUSTED_PROXIES`), rate-limiter (`RATE_LIMIT_RPM`), симуляция ролей `simulate_role` строго при `dry_run: true`, path-traversal защита `GET /assets/*` + SVG sandbox CSP и безопасный режим `DEMO_MODE`. Uvicorn в образе использует `--no-proxy-headers`, чтобы проверка доверия в шлюзе получала адрес TCP-пира.
6. **Бюджеты выполнения планов**: `MAX_STEPS = 50`, `MAX_FOREACH_ITEMS = 50`, `MAX_TOTAL_CALLS = 100`, `MAX_ACTION_DEPTH = 4`.

Подробная модель угроз и инварианты — в [docs/SECURITY.md](SECURITY.md), практическое руководство по 11 разделам кабинета — в [docs/GUIDE.md](GUIDE.md).
