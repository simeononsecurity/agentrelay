import json
from typing import Any, Literal

from .domain import Usage
from .providers import token_count

MAX_EVENT = 262_144
ANTHROPIC_INPUT = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
TokenTotals = tuple[int | None, int | None]


def record_usage(usage: Usage, counts: TokenTotals) -> None:
    for field, count in zip(("input_tokens", "output_tokens"), counts, strict=True):
        previous = getattr(usage, field)
        if count is not None and (usage.requests == 1 or previous is not None):
            setattr(usage, field, (previous or 0) + count)
        else:
            setattr(usage, field, None)


class StreamUsage:
    """Read usage events without delaying or changing the relayed SSE response."""

    def __init__(self, protocol: Literal["openai", "anthropic"]):
        self.protocol = protocol
        self.pending = b""
        self.data = bytearray()
        self.skip_event = False
        self.skip_line = False
        self.provider_usage: dict[str, int] = {}

    def feed(self, chunk: bytes) -> None:
        lines = (self.pending + chunk).split(b"\n")
        self.pending = lines.pop()
        for line in lines:
            if self.skip_line:
                self.skip_line = False
                continue
            self.consume(line.rstrip(b"\r"))
        if self.skip_line or len(self.pending) > MAX_EVENT:
            self.pending = b""
            self.skip_line = True
            self.skip_event = True

    def consume(self, line: bytes) -> None:
        if not line:
            if self.data and not self.skip_event:
                self.event()
            self.data.clear()
            self.skip_event = False
        elif line.startswith(b"data:") and not self.skip_event:
            if len(line) + len(self.data) > MAX_EVENT:
                self.skip_event = True
            else:
                self.data.extend(line[5:].removeprefix(b" "))
                self.data.append(10)

    def event(self) -> None:
        try:
            event = json.loads(self.data)
        except (ValueError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        if self.protocol == "anthropic":
            if event.get("type") == "message_start" and isinstance(event.get("message"), dict):
                self.read_counters(event["message"].get("usage"), ANTHROPIC_INPUT)
            elif event.get("type") == "message_delta":
                self.read_counters(event.get("usage"), (*ANTHROPIC_INPUT, "output_tokens"))
        else:
            self.read_counters(event.get("usage"), ("prompt_tokens", "completion_tokens"))

    def read_counters(self, reported: Any, keys: tuple[str, ...]) -> None:
        if isinstance(reported, dict):
            for key in keys:
                if (count := token_count(reported.get(key))) is not None:
                    self.provider_usage[key] = count

    def totals(self) -> TokenTotals:
        if self.protocol == "openai":
            return (
                token_count(self.provider_usage.get("prompt_tokens")),
                token_count(self.provider_usage.get("completion_tokens")),
            )
        input_tokens = token_count(self.provider_usage.get("input_tokens"))
        if input_tokens is not None:
            input_tokens += token_count(self.provider_usage.get("cache_read_input_tokens")) or 0
            input_tokens += token_count(self.provider_usage.get("cache_creation_input_tokens")) or 0
        return input_tokens, token_count(self.provider_usage.get("output_tokens"))
