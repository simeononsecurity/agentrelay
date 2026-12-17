from agentrelay.domain import Usage
from agentrelay.stream_usage import StreamUsage, record_usage


def test_openai_usage_after_split_stream_events():
    usage = StreamUsage("openai")
    for chunk in [
        b'data: {"choices":[{"delta":{"content":"x"}}]}\r\n\r\n',
        b'data: {"usage": {"prompt_tokens": 15,\n',
        b'data: "completion_tokens": 4}}\n\ndata: [DONE]\n\n',
    ]:
        usage.feed(chunk)
    assert usage.totals() == (15, 4)


def test_anthropic_usage_counts_cache_and_final_output_only():
    usage = StreamUsage("anthropic")
    usage.feed(
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":10,'
        b'"cache_creation_input_tokens":9,"cache_read_input_tokens":20,"output_tokens":0}}}\n\n'
    )
    assert usage.totals() == (39, None)
    usage.feed(b'data: {"type":"message_delta","usage":{"output_tokens":11}}\n\n')
    assert usage.totals() == (39, 11)


def test_missing_turn_usage_does_not_read_as_zero_or_partial_total():
    usage = Usage(requests=1)
    record_usage(usage, (10, 4))
    usage.requests += 1
    record_usage(usage, (13, None))
    usage.requests += 1
    record_usage(usage, (0, 3))
    assert usage.input_tokens == 23
    assert usage.output_tokens is None
