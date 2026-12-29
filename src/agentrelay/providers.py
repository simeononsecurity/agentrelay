import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import USER_AGENT
from .config import Endpoint
from .controls import BudgetMeter
from .domain import ProbeInfo, RelayError

MAX_RESPONSE_BYTES = 1_000_000


async def failure_signal(response: httpx.Response) -> str | None:
    """Map a bounded error prefix to fixed labels. Never retain provider text."""
    if response.status_code not in (500, 502, 503, 504) or (
        response.headers.get("content-encoding", "identity").lower() != "identity"
    ):
        return None
    data = bytearray()
    try:
        async with asyncio.timeout(0.5):
            if response.is_stream_consumed:
                data.extend(response.content[:4096])
            else:
                async for chunk in response.aiter_raw():
                    data.extend(chunk[: 4096 - len(data)])
                    if len(data) >= 4096:
                        break
    except (TimeoutError, httpx.HTTPError):
        return None
    text = data.decode("utf-8", "ignore").lower()
    if any(term in text for term in ("invalid api key", "unauthorized", "authentication failed")):
        return "authentication"
    if any(
        term in text
        for term in (
            "context length",
            "context_length_exceeded",
            "content_filter",
            "invalid_request",
            "invalid request",
            "content filter",
            "permission denied",
            "quota",
            "rate limit",
        )
    ):
        return None
    if any(
        term in text
        for term in (
            "admission deadline",
            "admission timeout",
            "no available slots",
            "admission rejected",
        )
    ):
        return "admission"
    if any(
        term in text
        for term in (
            "connection refused",
            "connection reset",
            "connecterror",
            "apiconnectionerror",
            "connection error",
            "failed to connect",
            "all connection attempts failed",
            "upstream connect error",
        )
    ):
        return "connectivity"
    if any(
        term in text
        for term in (
            "temporarily unavailable",
            "service unavailable",
            "upstream timeout",
            "backend overloaded",
        )
    ):
        return "transient"
    return None


class ProviderError(RelayError):
    def __init__(
        self,
        message: str,
        *,
        cooldown: bool = False,
        status: int | None = None,
        signal: str | None = None,
    ):
        super().__init__(message)
        self.cooldown = cooldown
        self.status = status
        self.signal = signal


class OutputLimit(ProviderError):
    def __init__(self, partial, counts):
        super().__init__("endpoint stopped at output limit")
        self.partial = partial
        self.counts = counts


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None


@dataclass(frozen=True)
class Turn:
    text: str
    calls: list[ToolCall]
    assistant: dict[str, Any]
    input_tokens: int | None
    output_tokens: int | None
    clean_stop: bool = True


def token_count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


def valid_model_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 160
        and all(32 <= ord(char) < 0xD800 or 0xE000 <= ord(char) for char in value)
    )


def catalog_provider(entry: dict[str, Any]) -> str | None:
    metadata = entry.get("metadata")
    provider = metadata.get("provider") if isinstance(metadata, dict) else None
    prefix = provider.get("id") if isinstance(provider, dict) else None
    if (
        isinstance(prefix, str)
        and 0 < len(prefix) < 160
        and prefix.isprintable()
        and not any(char.isspace() for char in prefix)
        and "/" not in prefix
    ):
        return prefix
    return None


def catalog_ids(payload: dict[str, Any], endpoint: Endpoint) -> set[str]:
    """Prefer the standard list when a server returns both catalog formats."""
    native = "data" not in payload and endpoint.protocol == "openai"
    entries = payload.get("models" if native else "data")
    if not isinstance(entries, list):
        raise ProviderError("endpoint returned an invalid model catalog")
    served = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if native:
            model = entry.get("name") or entry.get("model")
            if valid_model_id(model):
                served.add(model)
            continue

        model = entry.get("id")
        if not isinstance(model, str) or not model:
            continue
        # A long GGUF path may still have a short, configured server alias.
        aliases = entry.get("aliases")
        names = aliases if isinstance(aliases, list) else []
        prefix = catalog_provider(entry)
        for name in (model, *names):
            if not valid_model_id(name):
                continue
            if name == model or name in endpoint.models:
                served.add(name)
            # Resolve each row separately before merging duplicate model names.
            if prefix and not name.startswith(f"{prefix}/"):
                qualified = f"{prefix}/{name}"
                if qualified in endpoint.models:
                    served.add(qualified)
    return served


def endpoint_client(endpoint: Endpoint, transport: httpx.AsyncBaseTransport | None = None):
    limits = httpx.Limits(max_connections=endpoint.capacity)
    if endpoint.unix_socket and transport is None:
        transport = httpx.AsyncHTTPTransport(
            uds=endpoint.unix_socket, trust_env=False, limits=limits
        )
    return httpx.AsyncClient(transport=transport, trust_env=False, limits=limits)


class Provider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        endpoint: Endpoint,
        budget: BudgetMeter | None = None,
    ):
        self.client = client
        self.endpoint = endpoint
        self.budget = budget
        self.latencies: list[int] = []
        self.backend_model: str | None = None

    def settle_budget(self, counts: tuple[int | None, int | None]) -> None:
        if self.budget is not None:
            self.budget.settle(counts)

    def overflow_body(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        # Both runners share this boundary. Do not pass through sandbox routing
        # extensions, plugins, alternate token fields or model fallback lists.
        model = body.get("model")
        if (
            path != "/chat/completions"
            or not isinstance(model, str)
            or self.budget is None
            or self.endpoint.models.get(model) is not self.budget.model
        ):
            raise ProviderError("overflow requires the selected, budgeted chat model")
        fields = {
            "model",
            "messages",
            "tools",
            "tool_choice",
            "temperature",
            "top_p",
            "stop",
            "stream",
            "n",
            self.endpoint.openai_token_field,
        }
        clean = {name: value for name, value in body.items() if name in fields}
        tools = clean.get("tools", [])
        if not isinstance(tools, list) or any(
            not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools
        ):
            raise ProviderError("overflow only supports function tools")
        if isinstance(body.get("parallel_tool_calls"), bool):
            clean["parallel_tool_calls"] = body["parallel_tool_calls"]
        if clean.get("stream") and self.endpoint.openai_stream_usage:
            clean["stream_options"] = {"include_usage": True}
        if self.endpoint.direct_openrouter:
            prices = self.budget.model
            if prices.input_micros_per_million is None or prices.output_micros_per_million is None:
                raise ProviderError("overflow requires both model prices")
            clean["provider"] = {
                "allow_fallbacks": False,
                "data_collection": "deny",
                "require_parameters": True,
                "max_price": {
                    "prompt": prices.input_micros_per_million / 1_000_000,
                    "completion": prices.output_micros_per_million / 1_000_000,
                    "request": 0,
                    "image": 0,
                },
            }
        return clean

    @asynccontextmanager
    async def stream(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        events: bool = False,
    ) -> AsyncIterator[httpx.Response]:
        key = self.endpoint.key()
        if self.endpoint.key_env and not key:
            raise ProviderError("endpoint credential is missing from the worker environment")
        if key and not all(33 <= ord(char) <= 126 for char in key):
            raise ProviderError("endpoint credential contains invalid header characters")
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/event-stream, application/json" if events else "application/json",
            "Accept-Encoding": "identity",
        }
        if self.endpoint.protocol == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
            if key:
                headers["x-api-key"] = key
        elif key:
            headers["Authorization"] = "Bearer " + key

        content = None
        if body is not None:
            if self.endpoint.selection == "overflow":
                body = self.overflow_body(path, body)
            headers["Content-Type"] = "application/json"
            content = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
            if len(content) > self.endpoint.max_request_bytes:
                raise ProviderError("request byte budget exceeded; narrow the task or context")
        if (
            method == "POST"
            and content is not None
            and body is not None
            and self.budget is not None
        ):
            token_field = (
                "max_tokens"
                if self.endpoint.protocol == "anthropic"
                else self.endpoint.openai_token_field
            )
            embedding = path == "/embeddings"
            requested = 0 if embedding else body.get(token_field)
            if (
                type(requested) is not int
                or not (0 if embedding else 1) <= requested <= self.endpoint.max_output_tokens
                or type(body.get("n", 1)) is not int
                or body.get("n", 1) != 1
            ):
                raise ProviderError("request must fit the configured single-response output budget")
            self.budget.reserve(len(content), requested)
        timeout = min(self.endpoint.timeout_s, 10) if method == "GET" else self.endpoint.timeout_s
        started = time.monotonic()
        try:
            async with (
                asyncio.timeout(timeout),
                self.client.stream(
                    method,
                    self.endpoint.base_url.rstrip("/") + path,
                    headers=headers,
                    content=content,
                    timeout=timeout,
                    follow_redirects=False,
                ) as response,
            ):
                if not response.is_success:
                    code = response.status_code
                    signal = await failure_signal(response)
                    detail = signal or "check configuration or provider logs"
                    raise ProviderError(
                        f"endpoint returned HTTP {code}; {detail}",
                        signal=signal,
                        status=code,
                        cooldown=code in {408, 429} or code >= 500,
                    )
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ProviderError("endpoint returned an unsupported content encoding")
                yield response
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderError("endpoint request timed out", cooldown=True) from None
        except httpx.RequestError:
            raise ProviderError("endpoint transport failed", cooldown=True) from None
        finally:
            if method == "POST":
                self.latencies.append(round(1000 * (time.monotonic() - started)))

    async def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = bytearray()
        async with self.stream(method, path, body) as response:
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ProviderError("endpoint response exceeded the size limit")
                data.extend(chunk)
        try:
            payload = json.loads(data)
            if isinstance(payload, dict):
                return payload
        except (UnicodeDecodeError, ValueError, RecursionError):
            pass
        raise ProviderError("endpoint returned an invalid JSON object")

    async def catalog(self) -> dict[str, Any]:
        try:
            return await self.request("GET", "/models")
        except ProviderError as error:
            root = self.endpoint.base_url.rstrip("/")
            # Never forward a key or leave a tenant's configured URL prefix.
            if (
                error.status not in {404, 405}
                or self.endpoint.protocol != "openai"
                or self.endpoint.key_env is not None
                or urlsplit(root).path != "/v1"
            ):
                raise
        native = self.endpoint.model_copy(update={"base_url": root.removesuffix("/v1") + "/api"})
        return await Provider(self.client, native).request("GET", "/tags")

    async def models(self, name: str) -> ProbeInfo:
        started = time.monotonic()
        served, missing, error = [], [], None
        try:
            available = catalog_ids(await self.catalog(), self.endpoint)
            missing = sorted(self.endpoint.models.keys() - available)
            served = sorted(available)
            # Remote callers see only configured IDs. Reserve their slots before
            # truncating a shared catalog (an endpoint config allows at most 100).
            if len(served) > 100:
                served.sort(key=lambda model: model not in self.endpoint.models)
        except ProviderError as failure:
            error = str(failure)
        return ProbeInfo(
            endpoint=name,
            reachable=error is None,
            served_models=sorted(served[:100]),
            missing_models=missing,
            error=error,
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    def payload(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> tuple[str, dict[str, Any]]:
        anthropic = self.endpoint.protocol == "anthropic"
        payload: dict[str, Any] = {"model": self.backend_model or model}
        if anthropic:
            path = "/messages"
            payload.update(
                system=system, messages=messages, max_tokens=self.endpoint.max_output_tokens
            )
            if tools:
                payload["tools"] = [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "input_schema": t["schema"],
                    }
                    for t in tools
                ]
        else:
            path = "/chat/completions"
            payload["messages"] = [{"role": "system", "content": system}, *messages]
            payload[self.endpoint.openai_token_field] = self.endpoint.max_output_tokens
            if tools:
                payload["tools"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": t["schema"],
                        },
                    }
                    for t in tools
                ]
        return path, payload

    def fits(self, model, system, messages, tools):
        from .reliability import estimate

        _, payload = self.payload(model, system, messages, tools)
        if len(json.dumps(payload, separators=(",", ":"))) > self.endpoint.max_request_bytes:
            return False
        config = self.endpoint.models[model]
        if not config.context_tokens:
            return True
        # Avoid treating encoded image bytes as text. Retain the accompanying prompt.
        images = 0
        prompt = []
        for message in messages:
            content = message.get("content")
            if isinstance(content, list):
                text = [
                    part
                    for part in content
                    if not (isinstance(part, dict) and part.get("type") in ("image", "image_url"))
                ]
                images += len(content) - len(text)
                message = dict(message, content=text)
            prompt.append(message)
        size = estimate(json.dumps(dict(payload, messages=prompt), ensure_ascii=False))
        return size + 1024 * images + self.endpoint.max_output_tokens <= config.context_tokens

    async def turn(
        self, model: str, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Turn:
        path, payload = self.payload(model, system, messages, tools)
        result = await self.request("POST", path, payload)
        try:
            turn = (
                self._anthropic_turn(result)
                if self.endpoint.protocol == "anthropic"
                else self._openai_turn(result)
            )
            if (
                len(turn.calls) > 12
                or len({call.id for call in turn.calls}) != len(turn.calls)
                or any(not call.id or len(call.id) > 256 for call in turn.calls)
            ):
                raise ValueError
            # Ensure provider text is safe to persist and later return via MCP.
            turn.text.encode("utf-8")
            return turn
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
            raise ProviderError(
                "endpoint returned an invalid or unsupported model response"
            ) from None

    @staticmethod
    def _openai_turn(result: dict[str, Any]) -> Turn:
        choice = result["choices"][0]
        if choice["finish_reason"] == "content_filter":
            raise ProviderError("endpoint blocked generation by policy")
        if choice["finish_reason"] == "length":
            message = choice.get("message")
            if not isinstance(message, dict):
                raise ValueError
            usage = result.get("usage") or {}
            content = message.get("content")
            partial = None
            if (
                (
                    "content" in message
                    or message.get("reasoning_content")
                    or message.get("reasoning")
                )
                and not message.get("tool_calls")
                and not message.get("function_call")
                and not message.get("refusal")
                and message.get("role", "assistant") == "assistant"
                and (content is None or isinstance(content, str))
                and len(content or "") <= 40000
            ):
                partial = content or ""
                partial.encode("utf-8")
            raise OutputLimit(
                partial,
                (
                    token_count(usage.get("prompt_tokens")),
                    token_count(usage.get("completion_tokens")),
                ),
            )
        message = choice["message"]
        raw_calls = message.get("tool_calls") or []
        calls = []
        for raw in raw_calls:
            function = raw["function"]
            call_id, name, args = raw["id"], function["name"], function["arguments"]
            if not all(isinstance(item, str) for item in (call_id, name, args)):
                raise ValueError
            try:
                arguments = json.loads(args)
            except (ValueError, RecursionError):
                arguments = None
            calls.append(
                ToolCall(call_id, name, arguments if isinstance(arguments, dict) else None)
            )
        text = message.get("content") or ""
        assistant = {"role": "assistant", "content": message.get("content")}
        if raw_calls:
            assistant["tool_calls"] = raw_calls
        usage = result.get("usage") or {}
        return Turn(
            text,
            calls,
            assistant,
            token_count(usage.get("prompt_tokens")),
            token_count(usage.get("completion_tokens")),
            choice["finish_reason"] == "stop"
            and not message.get("refusal")
            and not message.get("function_call"),
        )

    @staticmethod
    def _anthropic_turn(result: dict[str, Any]) -> Turn:
        if result["stop_reason"] == "refusal":
            raise ProviderError("endpoint blocked generation by policy")
        if result["stop_reason"] == "max_tokens":
            raise ProviderError("endpoint stopped at output limit")
        if result["stop_reason"] not in {"end_turn", "tool_use", "stop_sequence"}:
            raise ProviderError("endpoint stopped before completion; check output limits or policy")
        blocks = result["content"]
        calls, text_parts = [], []
        for block in blocks:
            if block["type"] == "text":
                text_parts.append(block["text"])
            elif block["type"] == "tool_use":
                call_id, name, arguments = block["id"], block["name"], block["input"]
                if not isinstance(call_id, str) or not isinstance(name, str):
                    raise ValueError
                calls.append(
                    ToolCall(call_id, name, arguments if isinstance(arguments, dict) else None)
                )
            else:
                raise ValueError
        usage = result.get("usage") or {}
        input_tokens = token_count(usage.get("input_tokens"))
        if input_tokens is not None:
            input_tokens += token_count(usage.get("cache_read_input_tokens")) or 0
            input_tokens += token_count(usage.get("cache_creation_input_tokens")) or 0
        return Turn(
            "".join(text_parts),
            calls,
            {"role": "assistant", "content": blocks},
            input_tokens,
            token_count(usage.get("output_tokens")),
        )

    def append_results(
        self,
        messages: list[dict[str, Any]],
        turn: Turn,
        results: list[tuple[str, bool]],
    ) -> None:
        messages.append(turn.assistant)
        if self.endpoint.protocol == "anthropic":
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": content,
                            "is_error": error,
                        }
                        for call, (content, error) in zip(turn.calls, results, strict=True)
                    ],
                }
            )
        else:
            messages.extend(
                {"role": "tool", "tool_call_id": call.id, "content": content}
                for call, (content, _) in zip(turn.calls, results, strict=True)
            )
