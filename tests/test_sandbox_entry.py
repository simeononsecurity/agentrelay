import base64
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentrelay import sandbox_entry

ENTRY = Path(sandbox_entry.__file__).resolve()


def encode(frame):
    return json.dumps(frame).encode() + b"\n"


def decode(data):
    return [json.loads(line) for line in data.splitlines()]


def check(argv, timeout_s=5):
    process = subprocess.run(
        [sys.executable, str(ENTRY)],
        input=encode({"mode": "check", "argv": argv, "timeout_s": timeout_s}),
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert process.stderr == b""
    return decode(process.stdout)


def test_check_preserves_argv_and_sanitizes_environment(monkeypatch):
    monkeypatch.setenv("AGENTRELAY_TEST_SECRET", "must-stay-outside")
    frames = check(
        [
            sys.executable,
            "-c",
            "import os, sys; print(sys.argv[1]); print('AGENTRELAY_TEST_SECRET' in os.environ); "
            "print('check diagnostic', file=sys.stderr); sys.exit(7)",
            "-literal;echo shell",
        ]
    )
    assert frames[-1] == {"kind": "exit", "code": 7, "timed_out": False}
    output = "".join(frame["text"] for frame in frames[:-1])
    assert output == "-literal;echo shell\nFalse\ncheck diagnostic\n"


def test_check_has_hard_timeout_and_bounded_output():
    frames = check([sys.executable, "-c", "import time; print('started'); time.sleep(30)"], 0.4)
    assert frames[-1] == {"kind": "exit", "code": None, "timed_out": True}
    assert "".join(frame["text"] for frame in frames[:-1]) == "started\n"

    frames = check([sys.executable, "-c", "print('a' * 250_000)"])
    assert frames[-1] == {"kind": "exit", "code": 0, "timed_out": False}
    assert "".join(frame["text"] for frame in frames[:-1]) == "a" * sandbox_entry.MAX_CHECK_OUTPUT


def test_bridge_drains_current_reply_after_client_disconnects():
    response = {"kind": "response", "status": 200, "content_type": "text/event-stream"}
    first = {"kind": "chunk", "data": base64.b64encode(b"first").decode()}
    second = {"kind": "chunk", "data": base64.b64encode(b"second").decode()}
    end = {"kind": "end"}
    source = io.BytesIO(
        b"".join(map(encode, [response, first, second, end, response, second, end]))
    )
    sink = io.BytesIO()

    handler = object.__new__(sandbox_entry.InferenceHandler)
    handler.server = SimpleNamespace(bridge_failed=False, frames=sandbox_entry.Frames(source, sink))
    handler.path = "/v1/chat/completions"
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler.wfile = Mock()
    handler.wfile.write.side_effect = BrokenPipeError

    handler.forward({"test": 1})
    assert not handler.server.bridge_failed
    handler.wfile = io.BytesIO()
    handler.forward({"test": 2})
    assert not handler.server.bridge_failed
    assert handler.wfile.getvalue() == b"second"
    assert decode(sink.getvalue()) == [
        {"kind": "request", "path": handler.path, "body": {"test": 1}},
        {"kind": "request", "path": handler.path, "body": {"test": 2}},
    ]


def test_agent_stdout_drops_tool_output_and_raw_errors():
    raw = b"".join(
        map(
            encode,
            [
                {"type": "text", "part": {"text": "first"}},
                {"type": "tool_use", "part": {"text": "private tool output"}},
                {"type": "error", "error": {"message": "provider details"}},
                {"type": "text", "part": {"text": "second"}},
            ],
        )
    )
    assert sandbox_entry.read_agent_stdout(SimpleNamespace(stdout=io.BytesIO(raw))) == (
        "first\n\nsecond",
        True,
    )


@pytest.mark.parametrize("data", [b'{"infinity": Infinity}', b"", b"[1]", b"\xff", b" " * 262_144])
def test_frames_reject_malformed_or_oversize_data(data):
    frames = sandbox_entry.Frames(io.BytesIO(data + b"\n"), io.BytesIO())
    with pytest.raises(sandbox_entry.ProtocolError):
        frames.read()
