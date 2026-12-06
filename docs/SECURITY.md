# Модель угроз и архитектура безопасности YooGate MCP

Документ описывает механизмы защиты **YooGate MCP** от компрометации учётных данных ЮKassa, ошибок и циклов LLM-агентов, обхода лимитов сумм, гонок подтверждения (TOCTOU), спуфинга вебхуков и атак на веб-интерфейс.

<p align="center">
  <img src="assets/security-flow.png" alt="Контур безопасности YooGate MCP: исходящие вызовы агента и входящие вебхуки" width="100%"/>
</p>

## Содержание

1. [Принцип Zero Credential Exposure (изоляция секретов ЮKassa)](#1-принцип-zero-credential-exposure-изоляция-секретов-юkassa)
2. [Аутентификация агентов и SHA-256 хранение токенов](#2-аутентификация-агентов-и-sha-256-хранение-токенов)
3. [Ролевой контроль доступа (RBAC) и runtime-проверка сумм](#3-ролевой-контроль-доступа-rbac-и-runtime-проверка-сумм)
4. [Симуляция ролей (`simulate_role`) строго при `dry_run: true`](#4-симуляция-ролей-simulate_role-строго-при-dry_run-true)
5. [Контур подтверждения человеком (HITL) и защита от TOCTOU](#5-контур-подтверждения-человеком-hitl-и-защита-от-toctou)
6. [Защита от дублей: `DuplicateGuard` и `Idempotence-Key`](#6-защита-от-дублей-duplicateguard-и-idempotence-key)
7. [Изоляция Code Mode (`Pydantic Monty`) и бюджеты планов](#7-изоляция-code-mode-pydantic-monty-и-бюджеты-планов)
8. [Защита от SSRF и инъекций заголовков](#8-защита-от-ssrf-и-инъекций-заголовков)
9. [Периметр, реальный IP за прокси и rate limiting](#9-периметр-реальный-ip-за-прокси-и-rate-limiting)
10. [Безопасность входящих вебхуков и симулятор `/webhooks/simulate`](#10-безопасность-входящих-вебхуков-и-симулятор-webhookssimulate)
11. [Защита веб-ассетов (`GET /assets/*`) и SVG sandbox CSP](#11-защита-веб-ассетов-get-assets-и-svg-sandbox-csp)
12. [Безопасность публичного стенда (`DEMO_MODE`) и контейнера](#12-безопасность-публичного-стенда-demo_mode-и-контейнера)

---

## 1. Принцип Zero Credential Exposure (изоляция секретов ЮKassa)

ИИ-агенты (облачные или локальные LLM), песочница Code Mode и браузерный кабинет **никогда не получают учётные данные магазина ЮKassa**:

- **`REST_BASIC_AUTH_USER` (`shopId`) / `REST_BASIC_AUTH_PASSWORD` (`SecretKey`) / `REST_BEARER_TOKEN`** читаются только при старте шлюза в [`GatewayConfig.build_auth_headers()`](../gateway/config.py) и подставляются на последнем шаге формирования исходящего HTTP-запроса в [`ToolRegistry.call()`](../gateway/registry.py) (`headers.update(self._default_headers)`), поэтому аргументы инструмента не могут их перезаписать.
- **`UPSTREAM_MCP_TOKEN`** передаётся исключительно в `UpstreamMCPBridge` ([`gateway/upstream.py`](../gateway/upstream.py)) для соединения с `https://mcp.yookassa.ru/hackathon`.
- Ни один из этих секретов не возвращается в `/api/dashboard`, `/health`, `/auth/status`, `/catalog`, `/mapping`, журналах аудита или ответах MCP.

---

## 2. Аутентификация агентов и SHA-256 хранение токенов

Реализовано в [`gateway/scopes.py`](../gateway/scopes.py) и [`gateway/storage.py`](../gateway/storage.py):

- **Формат токена:** `yk_mcp_<secrets.token_urlsafe(18)>` (~144 бита энтропии).
- **Хранение только хэша:** при выпуске через `POST /agents` вычисляется `hashlib.sha256(token.encode("utf-8")).hexdigest()`. В SQLite WAL (`gateway.db`) и в оперативном словаре `AgentRegistry._by_token_hash` сохраняется только SHA-256 хэш и маскированный превью (`token_preview`, например `yk_mcp_a...9zQx`).
- **Однократный показ:** открытое значение токена возвращается в ответе `POST /agents` ровно один раз. После перезапуска шлюза восстановить открытый токен из базы невозможно — при утере ключ отзывается (`DELETE /agents/{agent_id}`) и выпускается новый.
- **Строгий режим (`strict_auth`):** активируется автоматически при непустом `AGENT_TOKENS`, наличии выпущенных агентов в SQLite или явном `STRICT_AGENT_AUTH=true`. Вне `DEMO_MODE` запросы без валидного `Authorization: Bearer <token>` отклоняются.
- **Привязка к аккаунту:** каждый токен привязан к конкретному `account_id` (изоляция кастомных действий, метрик, HITL-заявок и вебхуков). Попытка использовать ключ для чужого аккаунта отклоняется с `403` / `ValueError`.
- **Административный доступ:** управляющие маршруты проверяют `X-Admin-Key` или `Authorization: Bearer <ADMIN_API_KEY>` с константным по времени сравнением `hmac.compare_digest` ([`verify_admin_request()`](../gateway/security.py)).

---

## 3. Ролевой контроль доступа (RBAC) и runtime-проверка сумм

### Встроенные и кастомные роли

| Роль | Разрешённые методы | Заблокированные теги / шаблоны | `save_action` | Лимит суммы (`max_amount_minor`) |
| --- | --- | --- | :-: | ---: |
| `analyst` | `GET`, `HEAD`, `OPTIONS` + read-only Official MCP (`get_*`, `list_*`, `search_*`, `find_*`, `fetch_*`) + read-only кастомные действия | Мутирующие операции всех слоёв | Нет | `0` коп. |
| `support` | `GET`, `HEAD`, `OPTIONS`, `POST`, `MCP` | Теги `Payouts`, `Webhooks`, `Settings`, `POS links`, `Personal data`; имена/пути `(payout\|webhook\|pos_link\|personal_data\|delete\|deactivate)` | Нет | `50 000` коп. (`500 ₽`) |
| `admin` | Все HTTP/MCP методы | Нет | Да | Без ограничения |
| Кастомная роль (`POST /roles`) | Настраиваемый набор из `GET/HEAD/OPTIONS/POST/PUT/PATCH/DELETE/MCP` | Произвольные `allowed_tools` / `denied_tools` | Настраивается | Настраивается (`≥ 0` или `null`) |

Дополнительно на конкретный ключ агента (`POST /agents`) можно навесить сужающие переопределения: `allowed_tools`, `denied_tools` и `max_amount_minor`. При расчёте эффективной политики (`effective_agent_policy`) для лимита суммы берётся минимум из лимита роли и лимита ключа (`min(base_role.max_amount_minor, ident.max_amount_minor)`), поэтому переопределение ключа может только ужесточить лимит роли.

### Почему статической проверки недостаточно: двухуровневая проверка сумм

Агент может попытаться обойти статическую проверку лимита, передав сумму не литералом, а через динамическое выражение плана (`{"$ref": "payment.amount"}`, `{"$item": "amount"}`, `{"$input": "amount"}` или `{"$template": "..."}`) либо обернув мутацию в кастомное действие.

YooGate закрывает этот вектор на двух этапах:

1. **До запуска плана (`check_plan_scope` + `ApprovalPolicy.inspect_plan`):**
   - рекурсивно раскрывает все шаги плана и вложенные кастомные действия (с защитой от циклов);
   - фильтрует каталог в `search` через `_scoped_registry(ctx)`, чтобы агент даже не видел запрещённые ролью инструменты;
   - проверяет статические суммы в `arguments.amount` и `arguments.body.amount` (поддерживаются как целые копейки, так и десятичные строки / объекты ЮKassa `{"value": "2500.00", "currency": "RUB"}` с точной арифметикой `Decimal` и округлением вверх `ROUND_UP`, плюс насыщение сверхбольших экспонент до `10^100` против DoS);
   - если сумма задана динамическим выражением (`_amount_is_dynamic`), HITL-инспектор заранее помечает шаг как требующий подтверждения.
2. **В runtime перед каждым вызовом (`_before_call` в `execute_plan_with_stats` и `dry_run_plan`):**
   - выполняется уже **после** подстановки всех `$ref`, `$template`, `$item` и `$input`;
   - вызывает `check_amount_scope(tool, resolved_args, runtime_role, runtime=True)` и `policy.check_runtime_amount(tool, resolved_args, approved=...)`;
   - если сумма превышает лимит роли (или `min(лимит_роли, лимит_заявки)` для одобренного плана) либо значение суммы невалидно/не поддаётся разбору (`_has_invalid_amount`), вызов прерывается до отправки HTTP/MCP-запроса.

---

## 4. Симуляция ролей (`simulate_role`) строго при `dry_run: true`

В песочнице кабинета интегратор и аудитор могут проверить, как сработают ограничения конкретной роли (`analyst`, `support`, `admin` или кастомной роли) на произвольном плане `execute` без выпуска отдельного ключа.

**Жёсткий инвариант безопасности:**

- Параметр `simulate_role` применяется **исключительно совместно с `dry_run: true`**.
- При `dry_run: false` (боевое выполнение) `simulate_role` игнорируется сервером. Выполнение проверяется по фактической роли вызывающего клиента.
- Симуляция роли проходит офлайн, без внешних чтений и мутаций. Ответ показывает решение RBAC и необходимость будущего подтверждения HITL. Заявка HITL на этом этапе не создаётся.

---

## 5. Контур подтверждения человеком (HITL) и защита от TOCTOU

Реализовано в [`gateway/policy.py`](../gateway/policy.py), [`gateway/main.py`](../gateway/main.py) и [`gateway/storage.py`](../gateway/storage.py).

### Какие операции перехватывает HITL

При включённой политике (`APPROVAL_ENABLED=true` / `REQUIRE_APPROVAL=true`):
1. Любой HTTP-метод `DELETE`.
2. Любая мутирующая (не read-only) операция, чьё имя или путь совпадает с `RISKY_NAME_PATTERN` (`refund`, `cancel`, `payout`, `delete`, `deactivate`).
3. Любая мутирующая операция с суммой `≥ APPROVAL_AMOUNT_THRESHOLD` (по умолчанию `100 000` коп. = `1 000 ₽` в Dokploy / `.env.example`, `10 000` коп. по умолчанию в `GatewayConfig`) или с динамически вычисляемой суммой.
4. Сценарий `yk_refund_with_receipt` из пака `yookassa_hackathon_pro` требует подтверждения оператором **всегда** (даже при выключенном глобальном `policy.enabled`).

### Защита от подмены плана и гонки (TOCTOU)

```mermaid
stateDiagram-v2
    [*] --> pending: execute() обнаружил риск\n(фиксируется SHA-256 plan_hash)
    pending --> rejected: POST /approvals/{id}/reject
    pending --> approved: POST /approvals/{id}/approve\n(Lock + SQLite CAS)
    approved --> executing: consume_for_plan()\n(проверка account_id + plan_hash + CAS)
    executing --> executed: План выполнен успешно
    executing --> failed: Ошибка или отмена задачи
```

- **Фиксация хэша плана (`canonical_plan_hash`):** при создании заявки (`apr_...`) вычисляется SHA-256 от канонического JSON плана (`sort_keys=True`). При повторном вызове `execute(plan, approval_id=...)` проверяется точное совпадение `account_id` и `plan_hash` — подменить сумму, `payment_id` или аргументы после одобрения невозможно.
- **Атомарные переходы без TOCTOU:** методы `approve()`, `reject()` и `consume_for_plan()` выполняются под `threading.Lock` и атомарным условным обновлением в SQLite (`WHERE id = ? AND status = ?` в `storage.transition_approval`). Два параллельных запроса с одним `approval_id` не смогут дважды перевести заявку из `approved` в `executing` — второй гарантированно получит `409 Conflict` / `ValueError`.
- **Сохранение лимита исходного агента:** заявка запоминает `max_amount_minor` роли, инициировавшей запрос; при выполнении через администратора применяется `min(ctx.policy.max_amount_minor, approved_item.max_amount_minor)`.

### Частичное выполнение многошаговых планов

Платёжный API ЮKassa не транзакционный: если в плане из нескольких шагов мутация на шаге 2 прошла, а шаг 3 упал, отката «одной кнопкой» нет и быть не может. YooGate делает такой сценарий предсказуемым:

- **`on_error: "stop"` по умолчанию** ([`gateway/executor.py`](../gateway/executor.py)): план останавливается на первом упавшем шаге, последующие мутации не отправляются. Ошибка указывает id и инструмент упавшего шага (`Step <id> (<tool>): ...`), поэтому агент и оператор точно знают, какие шаги уже выполнены. `on_error: "continue"` задаётся только явно на уровне плана или шага.
- **`step_trace` в `dry_run`:** перед рискованной цепочкой агент обязан сделать репетицию — `step_trace` и `planned_mutations` заранее показывают порядок и состав мутаций, `summary` — затронутые `affected_ids` и `total_amount_minor`.
- **`Idempotence-Key`:** авто-UUID для каждой мутирующей REST-операции и `DuplicateGuard` гарантируют, что повторный запуск плана после сбоя не создаст второй платёж или возврат.
- **Компенсация — отдельный шаг через HITL:** если уже проведённую операцию нужно отменить, агент формирует отдельный план (возврат или `cancel`), который по правилам `RISKY_NAME_PATTERN` всегда уходит на подтверждение оператору.

---

## 6. Защита от дублей: `DuplicateGuard` и `Idempotence-Key`

Вероятностные LLM-клиенты склонны повторять один и тот же вызов при задержке или сомнении. Шлюз защищает деньги на двух уровнях ([`gateway/registry.py`](../gateway/registry.py), [`gateway/compiler.py`](../gateway/compiler.py)):

1. **Автоматический `Idempotence-Key`:** компилятор помечает все 14 мутирующих операций `specs/yookassa.yaml`, требующих заголовок `Idempotence-Key`, флагом `auto_idempotence=True`. Если агент не передал ключ явно, шлюз подставляет свежий `str(uuid4())`.
2. **`DuplicateGuard` с `in-flight` блокировкой и скользящим окном (`DEDUP_WINDOW_SECS`):**
   - Для каждого изменяющего вызова (REST `POST/PUT/PATCH/DELETE` и мутирующих инструментов Official MCP) вычисляется SHA-256 отпечаток пары `(tool_name, canonical_arguments)`.
   - Пока запрос выполняется, ключ удерживается в множестве `_in_flight` под `Lock`: одновременный дубль того же вызова блокируется немедленно, даже при `DEDUP_WINDOW_SECS=0`.
   - После завершения отпечаток запоминается на `DEDUP_WINDOW_SECS` секунд (в продакшене рекомендуется `30` с; до 256 записей в памяти). Повторный вызов в этом окне без явного нового `Idempotence-Key` отклоняется с указанием `id` предыдущего результата.
3. **Умные ретраи только для безопасного чтения:** автоматические повторы (2 попытки с задержками `0.15s` и `0.35s` на `502/503/504`, `ConnectError`, `ReadTimeout`) разрешены **только** для `GET` и `HEAD`. Для мутаций ретраи полностью отключены.

---

## 7. Изоляция Code Mode (`Pydantic Monty`) и бюджеты планов

### Песочница `AsyncMonty` ([`gateway/codemode.py`](../gateway/codemode.py))

Выражения `search(code=...)` выполняются в изолированном подпроцессе интерпретатора [Pydantic Monty](https://github.com/pydantic/monty) (Rust-интерпретатор подмножества Python без стандартных I/O-модулей):

| Ограничение | Значение | Где задано |
| --- | --- | --- |
| Максимальный размер кода | `4 096` байт (4 КиБ) | `MAX_CODE_BYTES` (`gateway/codemode.py`) |
| Лимит времени CPU | `0.25` сек (`250 мс`) | `max_duration_secs: 0.25` |
| Лимит памяти | `16` МиБ (`16 * 1024**2` байт) | `max_memory` |
| Лимит приостановок | `16` | `max_suspensions` |
| Максимальный размер результата | `16 384` байт (16 КиБ) | `MAX_RESULT_BYTES` |
| Пул процессов | `1..8` (по умолчанию `2`) | `MONTY_MAX_PROCESSES` |
| Доступ к сети, ФС, env | Полностью отсутствует | Изоляция Monty; передаётся только JSON-снимок `tools` |

### Бюджеты выполнения Plan DSL ([`gateway/executor.py`](../gateway/executor.py))

| Лимит | Значение | Защита от |
| --- | ---: | --- |
| `MAX_STEPS` | `50` шагов | Раздутых планов |
| `MAX_FOREACH_ITEMS` | `50` элементов | Массовых неконтролируемых списаний в цикле |
| `MAX_TOTAL_CALLS` | `100` вызовов на план | Каскадного исчерпания квот через вложенные действия |
| `MAX_ACTION_DEPTH` | `4` уровня вложенности | Рекурсивного разрастания кастомных действий (плюс DFS-проверка ацикличности при `save_action`) |
| `MAX_RESPONSE_BYTES` | `262 144` байт (256 КиБ, мин. `4 096`) | Переполнения памяти и контекста LLM большими ответами API |

---

## 8. Защита от SSRF и инъекций заголовков

Реализовано в [`gateway/compiler.py`](../gateway/compiler.py) и [`gateway/registry.py`](../gateway/registry.py):

- **Строгий `REST_BASE_URL`:** при инициализации `ToolRegistry` проверяется, что `REST_BASE_URL` использует только схему `http`/`https`, имеет хост и не содержит встроенных `userinfo`, `query` или `fragment`. Поле `servers` из внешней OpenAPI-спецификации **игнорируется**, чтобы скомпрометированная спецификация не могла перенаправить трафик и ключи авторизации на сторонний хост.
- **Запрет редиректов и системных прокси:** все исходящие запросы выполняются через `httpx.AsyncClient(trust_env=False)` с `follow_redirects=False` — шлюз не пойдёт по `302` на внутренний адрес облачных метаданных (`169.254.169.254`) и не утечёт заголовком `Authorization`.
- **Блокировка опасных заголовков (`BLOCKED_HEADERS`):** `host`, `authorization`, `proxy-authorization`, `cookie`, `content-length`, `transfer-encoding`, `connection`, `upgrade` отбрасываются на этапе компиляции OpenAPI и не могут передаваться из аргументов инструмента.
- **Защита от CRLF и path traversal в параметрах:** заголовки проверяются на отсутствие `\r` и `\n`; path-параметры запрещают пустые значения, `.`, `..`, `/` и `\` и URL-кодируются через `urllib.parse.quote(segment, safe="")`.

---

## 9. Периметр, реальный IP за прокси и rate limiting

Реализовано в [`gateway/security.py`](../gateway/security.py) и [`Dockerfile`](../Dockerfile):

- **`--no-proxy-headers` в Uvicorn:** контейнер запускает `uvicorn gateway.main:app --host 0.0.0.0 --port 8000 --workers 1 --no-proxy-headers`. Это гарантирует, что в `scope["client"]` шлюз всегда получает реальный IP TCP-пира (например, Traefik / Nginx / Cloudflare Tunnel), а не поддельный заголовок от клиента.
- **Алгоритм извлечения IP (`_client_ip_from_headers`):**
  1. Если `TRUST_PROXY_HEADERS=false` и `TRUSTED_PROXIES` пуст — используется напрямую `client_host` (TCP-пир).
  2. Иначе сначала проверяется, входит ли TCP-пир в `TRUSTED_PROXIES` (или дефолтные приватные подсети `127.0.0.0/8, ::1/128, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16`). Если запрос пришёл не от доверенного прокси, заголовки `X-Forwarded-For` и `CF-Connecting-IP` **игнорируются**.
  3. При получении от доверенного прокси перебирается `X-Forwarded-For` **справа налево** и выбирается первый (крайний правый) хоп, не входящий в доверенные подсети. Тем самым подстановка клиентом «левого» IP в начало `X-Forwarded-For` не способна обмануть CIDR-фильтр или rate-limiter.
  4. Если все хопы `X-Forwarded-For` доверенные (или заголовок пуст), используется `CF-Connecting-IP` (при условии, что ingress очищает/перезаписывает клиентский `CF-Connecting-IP`).
- **Скользящее окно Rate Limiter (`SlidingWindowRateLimiter`, 60 секунд):**
  - Включается при `RATE_LIMIT_RPM > 0` (в Dokploy по умолчанию `120` RPM).
  - Применяется к `/mcp`, `/mcp/*`, `/api/*`, `/webhooks/yookassa`, `/mapping`, `/metrics`, `/accounts/login`.
  - Для `/accounts/login` используется усиленный лимит `min(RATE_LIMIT_RPM, 30)`, для читающих ручек UI (`/mapping`, `/metrics`, `/api/dashboard`) — `max(RATE_LIMIT_RPM, 60)`.
  - При превышении возвращается `HTTP 429` с заголовком `Retry-After` и `X-Request-Id`.
- **Заголовки безопасности в `ProductionMiddleware`:** каждый HTTP-ответ получает `X-Request-Id` (с валидацией входящего ID по `^[a-zA-Z0-9_.:-]{1,64}$`), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` и `Referrer-Policy: no-referrer`.
- **CORS:** управляется явным белым списком `CORS_ALLOW_ORIGINS` (по умолчанию пуст — кросс-доменные запросы браузеров запрещены).

---

## 10. Безопасность входящих вебхуков и симулятор `/webhooks/simulate`

Реализовано в [`gateway/security.py`](../gateway/security.py), [`gateway/webhooks.py`](../gateway/webhooks.py) и [`gateway/main.py`](../gateway/main.py):

### Боевой приёмник `POST /webhooks/yookassa`

1. **Проверка общего секрета (`WEBHOOK_SECRET`):** заголовок `X-Webhook-Secret` или query-параметр `?secret=...` сравнивается через `hmac.compare_digest`.
2. **Белый список IP-подсетей ЮKassa (`WEBHOOK_ALLOWED_CIDRS=yookassa`):** автоматически разворачивается в официальные подсети уведомлений ЮKassa:
   - `185.71.76.0/27`
   - `185.71.77.0/27`
   - `77.75.153.0/25`
   - `77.75.156.11/32`
   - `77.75.156.35/32`
   - `77.75.154.128/25`
   - `2a02:5180::/32`
3. **Защита от незащищённого старта в `DEMO_MODE`:** если в `DEMO_MODE=true` не настроены ни `WEBHOOK_SECRET`, ни `WEBHOOK_ALLOWED_CIDRS`, маршрут требует ключ администратора (`_require_admin`).
4. **Прогон через политику HITL:** сработавшие правила запускают целевое действие через общий конвейер `_run_execute`, поэтому опасные действия (например, возврат по вебхуку) всё равно попадают под `ApprovalPolicy` и HITL.

> ЮKassa не подписывает HTTP-уведомления, поэтому шлюз проверяет источник (CIDR) и общий секрет. Дополнительно, по рекомендации ЮKassa, правило вебхука стоит направлять на сценарий, который первым шагом перепроверяет актуальный статус объекта через `get_payment` и выполняет действие только по условию `when`. Если секрет передаётся в query (`?secret=...`), замаскируйте этот параметр в access-логах Nginx / Cloudflare.

### Безопасный симулятор `POST /webhooks/simulate`

Чтобы тестировать правила вебхуков из кабинета без ослабления CIDR/секрет-проверки на боевом эндпоинте:
- Требует права администратора (`_require_admin`).
- Вызывает `webhooks.process_webhook(..., force_dry_run=True)` — **каждое** сработавшее правило принудительно исполняется в режиме `dry_run: true`, вне зависимости от флага `rule.dry_run`.
- В журнале доставок запись явно помечается `"simulated": true, "dry_run": true`. Через `/webhooks/simulate` невозможно выполнить боевую мутацию или обойти CIDR-проверку.

---

## 11. Защита веб-ассетов (`GET /assets/*`) и SVG sandbox CSP

Реализовано в маршруте `GET /assets/{asset_path:path}` ([`gateway/main.py`](../gateway/main.py)):

- **Многоуровневая защита от Path Traversal:**
  - отклоняются пустые сегменты, сегменты с ведущей точкой (`.`, `..`, `.env`), обратные слэши `\` и нулевые байты `\x00`;
  - путь разрешается через `Path.resolve()` и проверяется через `target.is_relative_to(ui_dir)` (защита от symlink-выхода за пределы `gateway/ui/`);
  - дополнительно проверяется отсутствие скрытых компонентов в относительном пути (`target.relative_to(ui_dir).parts`).
- **Строгий белый список расширений (`ASSET_MEDIA_TYPES`):** отдаются только `.css`, `.js`, `.svg`, `.png`, `.gif`, `.webp`, `.webm`, `.mp4`, `.ico`, `.woff2` при точном совпадении расширения до и после `resolve()`.
- **SVG Sandbox CSP:** для файлов `.svg` принудительно добавляется заголовок `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`, а для всех ассетов — `X-Content-Type-Options: nosniff`. Это исключает хранимый XSS при открытии SVG напрямую в браузере.

---

## 12. Безопасность публичного стенда (`DEMO_MODE`) и контейнера

### Режим публичного стенда (`DEMO_MODE=true`)

Предназначен для открытой демонстрации (например, `https://yookassa.ruka.me/`) без риска модификации боевого состояния:
- Анонимные подключения к `/mcp` получают встроенную роль **`analyst`** (только чтение).
- `POST /api/demo/run` запускает только фиксированный набор предпросмотров (`catalog_search`, `refund_hitl_preview`, `payment_54fz_autopay`, `hybrid_batch_audit`) строго в автономном `dry_run` + `offline=True` (без внешних записей).
- `POST /api/execute` без авторизации допускает только `dry_run: true` (`public_preview=True`).
- Чувствительные GET-маршруты (`/agents`, `/approvals`, `/webhooks/rules`, `/webhooks/log`, `/admin/accounts`) без ключа администратора возвращают пустые списки, скрывая данные чужих аккаунтов и очереди подтверждений.
- Все управляющие мутации (выпуск/отзыв ключей, создание ролей, одобрение HITL, изменение политики, добавление OpenAPI Overlay, `/reload`, `/admin/reset`) по-прежнему требуют `X-Admin-Key`.

### Hardening Docker-контейнера ([`Dockerfile`](../Dockerfile), [`docker-compose.dokploy.yml`](../docker-compose.dokploy.yml))

- Непривилегированный пользователь `appuser` (`uid 10001`, `/usr/sbin/nologin`).
- `read_only: true` для корневой ФС; запись разрешена только в volume `/data` и `tmpfs` (`/tmp`, `/home/appuser/.cache`).
- `cap_drop: [ALL]` и `security_opt: [no-new-privileges:true]`.
- Один процесс Uvicorn (`--workers 1`) обеспечивает консистентность in-memory блокировок `ApprovalStore`, `DuplicateGuard` и `SlidingWindowRateLimiter` без рассогласования состояния между воркерами.
