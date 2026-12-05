"""Run an OpenAI-compatible chat completion loop over MCP tools."""

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from fastmcp import Client
from fastmcp.exceptions import ToolError
from openai import AsyncOpenAI, OpenAIError

MAX_ROUNDS = 10
SYSTEM = (
    "You are an assistant for a REST API via a programmable MCP gateway. "
    "Always complete the task by calling tools — NEVER write a JSON plan or tool names as plain text instead of calling `execute`.\n"
    "Workflow:\n"
    "1. Discover relevant tools with `search` (works for both OpenAPI REST tools and saved custom actions):\n"
    "   - Fast lookup: `search()` or `search(query=\"payment|receipt\")` or `search(tag=\"Payments\")`.\n"
    "   - Inspect schemas before calling `execute`: `search(names=[\"get_payment\", \"get_receipt\"], include_schemas=True)`.\n"
    "   - For large schemas (like `post_payments`), pass `compact=True`: `search(names=[\"post_payments\"], include_schemas=True, compact=True)`.\n"
    "   - If `search` returns `[]` with a role restriction `_note`, do NOT repeat similar searches — that action is blocked for your role; perform any permitted steps and explain the role limitation.\n"
    "   - Every item in `search(...)` and in Monty `tools` has keys: `name`, `method`, `path`, `tags`, `description`, `required_args`, `source`.\n"
    "   - Use Code Mode `search(code=...)` only when you need custom field projection across many tools.\n"
    "2. Call the `execute` tool with a declarative `plan`:\n"
    "   - Pass `dry_run: true` on `execute` before risky, financial, or batch (`for_each`) mutations if the user wants a preview/impact report — GET calls still run to resolve `for_each`/`when`, while writes are simulated with `affected_ids` and `total_amount_minor`.\n"
    "   - `steps`: list of `{\"id\": \"p\", \"tool\": \"...\", \"arguments\": {...}}`, `return`: list of step IDs.\n"
    "   - Put request body fields inside `arguments.body` when the tool's `input_schema` has a `body` property.\n"
    "   - When Official YooKassa MCP tools (`source: \"upstream_mcp\"`) are present in a fiscalized 54-FZ shop, `yk_create_payment` fails with `Receipt is missing or illegal`; prefer `yk_create_invoice` (with `amount`, `cart`, `expires_at` in ISO UTC) or direct REST `post_payments` (with `body.receipt` and `body.confirmation`).\n"
    "   - Chain steps with `{\"$ref\": \"step.field\"}` (e.g. `\"receipt_id\": {\"$ref\": \"p.receipt_id\"}`).\n"
    "   - Batch over a list (`for_each` is a field on the step calling the real tool, NEVER a `tool` name):\n"
    "     `{\"id\": \"r\", \"tool\": \"get_receipt\", \"for_each\": {\"$ref\": \"payments\"}, \"arguments\": {\"receipt_id\": {\"$item\": \"receipt_id\"}}}` (use `{\"$item\": \"\"}` for scalars).\n"
    "   - Conditional step: `\"when\": {\"ref\": \"step.status\", \"eq\": \"pending\"}` (supports `eq`, `neq`, `in`, `exists`).\n"
    "   - String formatting: `{\"$template\": \"Text {step.field}\"}`.\n"
    "   - Optional `\"on_error\": \"continue\"` (default `\"stop\"`).\n"
    "3. Reusable workflows: when the user asks to create/save a reusable custom action/skill for the merchant, call `save_action` "
    "with `name`, `description`, `input_schema`, and a `plan` using `{\"$input\": \"param\"}` or `{\"$template\": \"{@input.param}\"}`.\n"
    "4. Only after `execute` (or `save_action`) completes, answer the user concisely in the user's language."
)


def _preview(value: Any, limit: int = 240) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 3] + "..."


async def run_agent(
    mcp: Client,
    llm: AsyncOpenAI,
    model: str,
    prompt: str,
    *,
    verbose: bool = False,
    max_rounds: int = MAX_ROUNDS,
    messages: list[dict[str, Any]] | None = None,
) -> str:
    tools = [
        {
            "type": "function",
            "function": {"name": tool.name, "description": tool.description, "parameters": tool.inputSchema},
        }
        for tool in await mcp.list_tools()
    ]
    names = {tool["function"]["name"] for tool in tools}
    if messages is None:
        messages = [{"role": "system", "content": SYSTEM}]
    messages.append({"role": "user", "content": prompt})

    for round_idx in range(1, max_rounds + 1):
        reply = await llm.chat.completions.create(
            model=model, messages=messages, tools=tools, parallel_tool_calls=False
        )
        message = reply.choices[0].message
        if not message.tool_calls:
            answer = message.content or ""
            messages.append({"role": "assistant", "content": answer})
            if verbose:
                print(f"[round {round_idx}] final answer ({len(answer)} chars)", file=sys.stderr)
            return answer

        tool_calls = [call.model_dump() for call in message.tool_calls]
        messages.append(
            {
                "role": "assistant",
                "content": message.content,
                "tool_calls": tool_calls,
            }
        )
        round_results = {}
        for call, history_call in zip(message.tool_calls, tool_calls, strict=True):
            try:
                if call.type != "function":
                    raise ValueError("Unknown MCP tool")
                # Some compatible servers also parse earlier arguments when rendering the next prompt.
                history_call["function"]["arguments"] = "{}"
                if call.function.name not in names:
                    raise ValueError("Unknown MCP tool")
                arguments = json.loads(call.function.arguments)
                if not isinstance(arguments, dict):
                    raise ValueError("Tool arguments must be a JSON object")
                key = call.function.name, json.dumps(arguments, sort_keys=True, allow_nan=False)
                history_call["function"]["arguments"] = key[1]
                if verbose:
                    print(
                        f"[round {round_idx}] call {call.function.name}({_preview(arguments)})",
                        file=sys.stderr,
                    )
                if key not in round_results:
                    result = await mcp.call_tool(call.function.name, arguments, raise_on_error=False)
                    payload = result.structured_content
                    if payload is None or result.is_error:
                        payload = {
                            "is_error": result.is_error,
                            "content": [block.model_dump(mode="json") for block in result.content],
                        }
                    round_results[key] = payload
                payload = round_results[key]
            except (ToolError, ValueError) as exc:
                payload = {"is_error": True, "message": str(exc)}
            if verbose:
                print(f"[round {round_idx}] -> {_preview(payload)}", file=sys.stderr)
            messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": json.dumps(payload, ensure_ascii=False)}
            )
    raise RuntimeError(f"Достигнут лимит раундов LLM ({max_rounds})")


async def _run_single_or_repl(
    prompt: str | None,
    config: dict[str, str],
    *,
    mcp_url: str,
    verbose: bool,
    interactive: bool,
    max_rounds: int,
) -> None:
    async with (
        Client(mcp_url, timeout=30) as mcp,
        AsyncOpenAI(base_url=config["LLM_BASE_URL"], api_key=config["LLM_API_KEY"], timeout=45) as llm,
    ):
        history: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM}]
        if prompt:
            answer = await run_agent(
                mcp,
                llm,
                config["LLM_MODEL"],
                prompt,
                verbose=verbose,
                max_rounds=max_rounds,
                messages=history,
            )
            print(answer)
            if not interactive:
                return

        print("Интерактивный режим CLI-агента. Введите 'exit' или 'quit' для выхода.", file=sys.stderr)
        while True:
            try:
                user_input = await asyncio.to_thread(input, "\n> ")
            except EOFError:
                break
            text = user_input.strip()
            if not text:
                continue
            if text.lower() in {"exit", "quit", "/exit", "/quit"}:
                break
            answer = await run_agent(
                mcp,
                llm,
                config["LLM_MODEL"],
                text,
                verbose=verbose,
                max_rounds=max_rounds,
                messages=history,
            )
            print(answer)


async def chat(
    prompt: str,
    config: dict[str, str],
    *,
    mcp_url: str | None = None,
    verbose: bool = False,
    max_rounds: int = MAX_ROUNDS,
) -> str:
    target_mcp = mcp_url or os.environ.get("MCP_URL", "http://127.0.0.1:8000/mcp")
    async with (
        Client(target_mcp, timeout=30) as mcp,
        AsyncOpenAI(base_url=config["LLM_BASE_URL"], api_key=config["LLM_API_KEY"], timeout=45) as llm,
    ):
        return await run_agent(
            mcp,
            llm,
            config["LLM_MODEL"],
            prompt,
            verbose=verbose,
            max_rounds=max_rounds,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="CLI-агент программируемого MCP-шлюза")
    parser.add_argument("prompt", nargs="?", help="Запрос пользователя (если не указан, запускается REPL)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Печатать шаги LLM и вызовы MCP в stderr")
    parser.add_argument("-i", "--interactive", action="store_true", help="Интерактивный режим (REPL)")
    parser.add_argument(
        "--mcp-url",
        default=os.environ.get("MCP_URL", "http://127.0.0.1:8000/mcp"),
        help="URL Streamable HTTP MCP-сервера",
    )
    parser.add_argument("--max-rounds", type=int, default=MAX_ROUNDS, help="Максимум раундов LLM за один запрос")
    args = parser.parse_args()

    config = {name: os.environ.get(name, "") for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")}
    missing = [name for name, value in config.items() if not value]
    if missing:
        parser.error(f"Укажите переменные окружения: {', '.join(missing)}")

    interactive = args.interactive or not args.prompt
    try:
        asyncio.run(
            _run_single_or_repl(
                args.prompt,
                config,
                mcp_url=args.mcp_url,
                verbose=args.verbose,
                interactive=interactive,
                max_rounds=args.max_rounds,
            )
        )
    except (OpenAIError, RuntimeError) as exc:
        parser.exit(1, f"Ошибка агента: {exc}\n")


if __name__ == "__main__":
    main()
