"""Opt-in OpenCode and Docker integration using two simulated inference routes."""

import asyncio
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agentrelay import USER_AGENT

pytestmark = pytest.mark.skipif(
    os.environ.get("AGENTRELAY_DOCKER_SMOKE") != "1",
    reason="requires the local pinned AgentRelay Docker image",
)

SUMMARY = "Updated the fixture."
CHANGE = {"path": "/workspace/src/app.py", "content": "value = 2\n"}


def openai_events(body):
    tool_turn = body.get("tools") and not any(
        message["role"] == "tool" for message in body["messages"]
    )
    if tool_turn:
        assert any(tool["function"]["name"] == "write" for tool in body["tools"])
        delta = {
            "role": "assistant",
            "tool_calls": [
                {
                    "index": 0,
                    "id": "write-fixture",
                    "type": "function",
                    "function": {"name": "write", "arguments": json.dumps(CHANGE)},
                }
            ],
        }
    else:
        delta = {"role": "assistant", "content": SUMMARY}
    for piece, stop in [(delta, None), ({}, "tool_calls" if tool_turn else "stop")]:
        data = {
            "id": "fixture",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "fixture-openai",
            "choices": [
                {
                    "index": 0,
                    "delta": piece,
                    "finish_reason": stop,
                }
            ],
        }
        yield "data: " + json.dumps(data) + "\n\n"
    reported = {
        "id": "fixture",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "fixture-openai",
        "choices": [],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }
    yield "data: " + json.dumps(reported) + "\n\n"
    yield "data: [DONE]\n\n"


def anthropic_events(body):
    tool_turn = body.get("tools") and not any(
        block.get("type") == "tool_result"
        for message in body["messages"]
        for block in (message["content"] if isinstance(message["content"], list) else [])
    )
    if tool_turn:
        assert any(tool["name"] == "write" for tool in body["tools"])
        block = {"type": "tool_use", "name": "write", "id": "write-fixture", "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(CHANGE)}
    else:
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": SUMMARY}
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "fixture",
                "type": "message",
                "role": "assistant",
                "model": "fixture-anthropic",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": "tool_use" if tool_turn else "end_turn",
                "stop_sequence": None,
            },
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    for event in events:
        yield "event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n"


class InferenceFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        assert self.headers.get_all("User-Agent") == [USER_AGENT]
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["stream"] is True
        if self.path == "/openai/v1/chat/completions":
            assert self.headers["Authorization"] == "Bearer fixture-openai-key"
            assert body["model"] == "fixture-openai"
            assert body["stream_options"]["include_usage"] is True
            events = openai_events(body)
        else:
            assert self.path == "/anthropic/v1/messages"
            assert self.headers["x-api-key"] == "fixture-anthropic-key"
            assert body["model"] == "fixture-anthropic"
            events = anthropic_events(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(event.encode())
            self.wfile.flush()


@pytest.mark.parametrize("protected", [False, True])
def test_mcp_runs_open_code_and_attaches_isolated_check_results(tmp_path, monkeypatch, protected):
    image = "agentrelay-sandbox:2.6.4"
    if protected:
        image = os.environ.get("AGENTRELAY_PROTECTED_SMOKE_IMAGE")
        if not image:
            pytest.skip("build and select the protected-check Docker fixture")

    repo = tmp_path / "source"
    repo.mkdir()
    (repo / "src").mkdir()
    source = repo / "src" / "app.py"
    source.write_text("value = 1\n")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    git("add", "src/app.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "Base")
    commit = git("rev-parse", "HEAD")
    source.write_text("value = 999\n")
    monkeypatch.setenv("AGENTRELAY_SMOKE_OPENAI", "fixture-openai-key")
    monkeypatch.setenv("AGENTRELAY_SMOKE_ANTHROPIC", "fixture-anthropic-key")

    server = ThreadingHTTPServer(("127.0.0.1", 0), InferenceFixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = tmp_path / "agentrelay.toml"
    config.write_text(f"""
max_active = 2
max_runtime_s = 90
[sandbox]
image = {json.dumps(image)}
[endpoints.openai]
base_url = "http://127.0.0.1:{server.server_port}/openai/v1"
key_env = "AGENTRELAY_SMOKE_OPENAI"
openai_stream_usage = true
[endpoints.openai.models.fixture-openai]
context_tokens = 32768
[endpoints.anthropic]
base_url = "http://127.0.0.1:{server.server_port}/anthropic/v1"
protocol = "anthropic"
key_env = "AGENTRELAY_SMOKE_ANTHROPIC"
[endpoints.anthropic.models.fixture-anthropic]
context_tokens = 32768
[workspaces.pass]
path = "./source"
endpoints = ["openai"]
include = ["src/*"]
writable = true
opencode = true
[[workspaces.pass.checks]]
name = "sandbox-proof"
argv = ["python", "-c", '''
import os
import socket
from pathlib import Path
assert os.geteuid() != 0
assert not any(key.startswith("AGENTRELAY_SMOKE") for key in os.environ)
assert not Path("/proc/net/route").read_text().splitlines()[1:]
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
    try:
        probe.connect(("192.0.2.1", 9))
    except OSError:
        pass
    else:
        raise RuntimeError("an external route is available")

assert Path("src/app.py").read_text().strip() == "value = 2"
try:
    Path("must-stay-read-only").write_text("blocked")
except OSError:
    print("verified isolated snapshot")
else:
    raise RuntimeError("check workspace was writable")
''']
[workspaces.fail]
path = "./source"
endpoints = ["anthropic"]
include = ["src/*"]
writable = true
opencode = true
[[workspaces.fail.checks]]
name = "expected-failure"
argv = ["python", "-c", 'print("fixture failed"); raise SystemExit(7)']
""")
    if protected:
        with config.open("a") as stream:
            for workspace, expected in (("pass", "2"), ("fail", "1")):
                stream.write(f"""
[[workspaces.{workspace}.protected_checks]]
name = "protected-value"
executable = "/opt/agentrelay-checks/verify-value"
args = ["{expected}"]
""")
    args = ["-m", "agentrelay.cli", "--config", str(config)]

    async def case():
        params = StdioServerParameters(command=sys.executable, args=[*args, "mcp"])
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as mcp,
        ):
            await mcp.initialize()
            ids = []
            for alias in ("pass", "fail"):
                queued = await mcp.call_tool(
                    "run_agent",
                    arguments={
                        "task": "Change the value in src/app.py to 2.",
                        "workspace": alias,
                        "runner": "opencode",
                        "mode": "propose",
                    },
                )
                assert not queued.isError, queued.content
                ids.append(queued.structuredContent["id"])
            statuses = []
            for job_id in ids:
                for _ in range(5):
                    status = await mcp.call_tool("wait_job", {"job_id": job_id, "timeout_s": 18})
                    job = status.structuredContent
                    if job["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
                        break
                statuses.append(job)
            summaries = [(job["status"], job["error"], job["checks"]) for job in statuses]
            assert [job["status"] for job in statuses] == ["succeeded", "failed"], summaries
            assert statuses[0]["checks"][0]["output"].strip() == "verified isolated snapshot"
            assert statuses[1]["checks"][0]["exit_code"] == 7
            if protected:
                fixed = statuses[0]["protected_checks"][0]
                regression = statuses[1]["protected_checks"][0]
                assert fixed["comparison"] == "fixed"
                assert fixed["image_id"].startswith("sha256:")
                assert fixed["image_id"] == regression["image_id"]
                assert fixed["base"]["output"].strip() == "value = 1"
                assert fixed["candidate"]["output"].strip() == "value = 2"
                assert regression["comparison"] == "regression"
                assert regression["base"]["outcome"] == "passed"
                assert regression["candidate"]["outcome"] == "failed"
            for job in statuses:
                assert job["usage"]["input_tokens"] > 0
                assert job["usage"]["output_tokens"] > 0
                patch = await mcp.call_tool("get_patch", {"job_id": job["id"]})
                assert not patch.isError, patch.content
                artifact = patch.structuredContent
                assert artifact["commit"] == commit and artifact["checks"] == job["checks"]
                assert artifact["protected_checks"] == job["protected_checks"]
                assert "+value = 2" in artifact["patch"]
                proposal = tmp_path / "proposal.patch"
                proposal.write_text(artifact["patch"])
                assert source.read_text() == "value = 999\n"
                check = tmp_path / f"review-{job['id']}"
                subprocess.run(["git", "clone", "-q", str(repo), str(check)], check=True)
                subprocess.run(
                    ["git", "-C", str(check), "apply", "--check", "-p2", str(proposal)],
                    check=True,
                )
                assert not (repo / "must-stay-read-only").exists()

            facts = await mcp.call_tool("endpoint_scorecards", {})
            cards = {route["endpoint"]: route for route in facts.structuredContent["routes"]}
            assert cards["openai"]["input_token_samples"] == 1
            assert cards["anthropic"]["output_token_samples"] == 1
            if protected:
                assert cards["openai"]["protected_checks"]["pass_rate"] == 1
                assert cards["anthropic"]["protected_checks"]["regression_jobs"] == 1

    try:
        with subprocess.Popen([sys.executable, *args, "worker"]) as worker:
            try:
                asyncio.run(asyncio.wait_for(case(), timeout=110))
            finally:
                worker.terminate()
                assert worker.wait(timeout=15) == 0
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
