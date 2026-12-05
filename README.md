# Программируемый MCP-шлюз для REST API

Локальный прототип для трека «Интегратор» хакатона ЮKassa. Шлюз строит каталог по OpenAPI и предоставляет его любому клиенту MCP со Streamable HTTP. Демонстрационное API хранит платежи, чеки и статусы возвратов в памяти. Суммы задаются в копейках.

## Архитектура

- **OpenAPI Compiler** читает YAML или JSON из файла или по HTTP и собирает определения операций в памяти. Имя берётся из `operationId`. Если поле отсутствует, имя строится из HTTP-метода и пути, например `get_payments_payment_id`.
- **Tool Registry** хранит схемы входа и успешного JSON-ответа, HTTP-метод, путь и расположение параметров. Он валидирует аргументы и выполняет REST-запросы через HTTPX. Адрес задаётся в `REST_BASE_URL`. Поле `servers` из OpenAPI и HTTP-редиректы не влияют на адрес назначения.
- **`search(code)`** запускает Python в отдельном процессе Pydantic Monty. Переменная `tools` содержит записи с полями `name`, `description`, `input_schema` и `response_schema`. Шлюз возвращает значение последнего выражения в поле `result`. Для поиска действуют лимиты на размер кода (4 КиБ), время исполнения (250 мс), память интерпретатора (16 МиБ) и размер JSON-результата (16 КиБ). Песочнице не передаются доступы к сети, файловой системе, окружению или инструментам исполнения.
- **`execute(plan)`** выполняет до 20 шагов последовательно. `{"$ref":"step.field"}` подставляет значение из предыдущего ответа. Индексы массивов записываются через точку, например `step.items.0.id`. Один вызов описывается планом из одного шага. В ответ попадают только шаги, указанные в `return`.
- **CLI-агент** получает через `tools/list` только `search` и `execute`. Он передаёт их модели с поддержкой function calling и пересылает ей результаты вызовов. Лимит составляет восемь раундов Chat Completions.

## Запуск

Нужны Python 3.12+ и [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
uv sync --locked --python 3.12
uv run --locked uvicorn mock_api.main:app --host 127.0.0.1 --port 8001
```

Во втором терминале запустите шлюз.

```bash
uv run --locked uvicorn gateway.main:app --host 127.0.0.1 --port 8000
```

Демо публикует схему по адресу [http://127.0.0.1:8001/openapi.json](http://127.0.0.1:8001/openapi.json). Внешнему MCP-клиенту передайте URL [http://127.0.0.1:8000/mcp](http://127.0.0.1:8000/mcp) и транспорт Streamable HTTP. Для CLI это URL по умолчанию. Настройки `OPENAPI_SOURCE`, `REST_BASE_URL` и `MCP_URL` можно переопределить через окружение.

## Демо без LLM

Следующий клиент выводит имена операций, получает схему `get_receipt` и выполняет два связанных REST-вызова. В демонстрационном API уже есть платёж `demo-1`.

```bash
uv run --locked python - <<'PY'
import asyncio
from fastmcp import Client

async def main():
    async with Client("http://127.0.0.1:8000/mcp") as client:
        print([tool.name for tool in await client.list_tools()])
        result = await client.call_tool(
            "search", {"code": '[t["name"] for t in tools]'}
        )
        print(result.structured_content)
        result = await client.call_tool(
            "search",
            {"code": '[t["input_schema"] for t in tools if t["name"] == "get_receipt"]'},
        )
        print(result.structured_content)
        result = await client.call_tool("execute", {"plan": {
            "steps": [
                {"id": "p", "tool": "get_payment", "arguments": {"payment_id": "demo-1"}},
                {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
            ],
            "return": ["r"],
        }})
        print(result.structured_content)

asyncio.run(main())
PY
```

Последний вывод содержит только чек `receipt-1` на 15 000 копеек.

## Демо с LLM

Скопируйте `.env.example` в `.env` и заполните `LLM_BASE_URL`, `LLM_API_KEY` и `LLM_MODEL` своими настройками провайдера.

```bash
uv run --locked --env-file .env python -m agent.main +  'Нужен кассовый чек (receipt) по тестовому платежу demo-1. Через search найди схемы чтения платежа и чека. Через execute получи сам чек из API, подставив его идентификатор из записи платежа через объект {"$ref":"step.field"}. Покажи номер чека и сумму в копейках.'
uv run --locked --env-file .env python -m agent.main +  'Через search получи схему операции создания платежа. Вызови функцию execute, чтобы создать тестовый платёж на 4200 копеек с описанием «Проверка CLI». Покажи номер чека из результата API.'
```

Эти два запроса проверены с локальной Qwen3-4B-Instruct-2507 через OpenAI-compatible API llama.cpp. Модель сама подобрала операции из каталога. Первый запрос вернул `receipt-1` на 15 000 копеек, второй создал один платёж и вернул его номер чека. С более короткими запросами эта модель иногда выбирала неверный инструмент или завершала работу до вызова API.

## Обновление каталога

Добавьте маршрут в демонстрационное API и обновите приложение на порту 8001. Затем отправьте запрос на перезагрузку каталога.

```bash
curl -fsS -X POST http://127.0.0.1:8000/reload
```

Новая операция появится в результатах `search` и сможет выполняться через `execute` без перезапуска шлюза. Ответ на перезагрузку содержит количество инструментов и причины пропуска операций. При ошибке загрузки или компиляции сохраняется предыдущий каталог. Планы, начатые до успешной замены, продолжают использовать прежние определения.

## Проверки и границы MVP

```bash
uv run --locked pytest -q
uv run --locked pytest -q tests/test_compiler.py -k yookassa
```

- **ЮKassa.** Локальный файл `specs/yookassa.yaml` содержит 36 операций OpenAPI 3.0.2. Компилятор собрал 21 инструмент. Четырнадцать операций требуют заголовок `Idempotence-Key`, ещё одна использует сериализацию `deepObject`. Эти операции пропущены с диагностикой. Тест использует файл локально и блокирует сетевые обращения.
- **OpenAPI.** Поддерживаются 3.0 и 3.1, локальные `$ref`, скалярные path-параметры, form query со скалярными значениями или массивами скаляров и тела `application/json` в аргументе `body`. Схема первого доступного успешного JSON-ответа используется для обнаружения. Обязательные header/cookie-параметры, специальные стили сериализации и внешние ссылки не поддерживаются.
- **Выполнение.** Шаги останавливаются на первой ошибке. Успешные предыдущие вызовы сохраняют свои эффекты. Приложения рассчитаны на запуск локально, `/reload` доступен по HTTP без отдельной авторизации.
- **CLI.** Одинаковые вызовы в одном ответе модели исполняются один раз. Для повторов между ответами модели или между запусками CLI отдельной идемпотентности нет.
- **Конкурсная версия.** Здесь реализован REST-адаптер и ручная замена каталога. Подключение официального MCP ЮKassa и автоматическое обновление каталога остаются задачами следующего этапа. Официальный MCP использует Streamable HTTP и отдельный токен. Для конкурсной версии это отдельный источник операций наряду с REST. [Требования трека](https://promo.yookassa.ru/mcphackaton) · [Настройка MCP ЮKassa](https://yookassa.ru/developers/payment-acceptance/integration-scenarios/mcp-server/configuration) · [OpenAPI ЮKassa](https://yookassa.ru/developers/using-api/openapi-specification)
