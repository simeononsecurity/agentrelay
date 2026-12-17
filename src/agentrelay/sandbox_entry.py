"""Entrypoint for an isolated job container. Expects the host relay protocol on stdin."""

import base64
import codecs
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO

PORT = 8765
MAX_FRAME = 262_144
MAX_EVENT = 1_000_000
MAX_AGENT_OUTPUT = 8_000_000
MAX_TASK = 20_000
MAX_TEXT = 40_000
MAX_CHECK_OUTPUT = 24_000
TIMEOUT_EXIT = 124
POST_PATHS = {"/v1/chat/completions", "/v1/messages"}
PROTECTED_CHECK_DIRECTORY = Path("/opt/agentrelay-checks")


class ProtocolError(ValueError):
    """The host or local inference transport sent an invalid frame."""


def reject_constant(_: str) -> None:
    raise ProtocolError


def parse_object(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=reject_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolError from None
    if not isinstance(value, dict):
        raise ProtocolError
    return value


class Frames:
    def __init__(self, source: BinaryIO, sink: BinaryIO):
        self.source = source
        self.sink = sink
        self.write_lock = threading.Lock()

    def read(self) -> dict[str, Any]:
        line = self.source.readline(MAX_FRAME + 1)
        if not line.endswith(b"\n") or len(line) > MAX_FRAME:
            raise ProtocolError
        return parse_object(line)

    def send(self, kind: str, **fields: Any) -> None:
        data = (
            json.dumps({"kind": kind, **fields}, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode()
        with self.write_lock:
            self.sink.write(data)
            self.sink.flush()


class InferenceServer(ThreadingHTTPServer):
    def __init__(self, frames: Frames, max_request_bytes: int):
        self.frames = frames
        self.max_request_bytes = max_request_bytes
        self.request_lock = threading.Lock()
        self.bridge_failed = False
        super().__init__(("127.0.0.1", PORT), InferenceHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Never pass request data or tracebacks to the worker.
        pass


class InferenceHandler(BaseHTTPRequestHandler):
    server: InferenceServer

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        self.close_connection = True
        if self.path not in POST_PATHS:
            self.send_error(404)
            return
        try:
            self.connection.settimeout(15)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= self.server.max_request_bytes or "Transfer-Encoding" in self.headers:
                self.send_error(413)
                return
            body = self.rfile.read(size)
            if len(body) != size:
                raise ProtocolError
            request = parse_object(body)
        except (ValueError, OSError):
            with suppress(OSError):
                self.send_error(400)
            return

        with self.server.request_lock:
            if self.server.bridge_failed:
                self.send_error(502)
                return
            self.forward(request)

    def forward(self, request: dict[str, Any]) -> None:
        frames = self.server.frames
        sent_headers = False
        try:
            frames.send("request", path=self.path, body=request)
            response = frames.read()
            status = response.get("status")
            content_type = response.get("content_type")
            if (
                response.get("kind") != "response"
                or type(status) is not int
                or not 200 <= status <= 599
                or not isinstance(content_type, str)
                or not 1 <= len(content_type) <= 128
                or not all(32 <= ord(char) <= 126 for char in content_type)
            ):
                raise ProtocolError
            sent_headers = True
            connected = True
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Connection", "close")
                self.end_headers()
            except OSError:
                connected = False
            while True:
                frame = frames.read()
                if frame.get("kind") == "end":
                    return
                if frame.get("kind") != "chunk" or not isinstance(frame.get("data"), str):
                    raise ProtocolError
                chunk = base64.b64decode(frame["data"], validate=True)
                if connected:
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except OSError:
                        # Keep draining the current response so another POST starts on a frame.
                        connected = False
        except (OSError, ValueError):
            self.server.bridge_failed = True
            if not sent_headers:
                with suppress(OSError):
                    self.send_error(502)


def isolated_env(home: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": home,
        "XDG_DATA_HOME": str(Path(home, "data")),
        "XDG_STATE_HOME": str(Path(home, "state")),
        "XDG_CONFIG_HOME": str(Path(home, "config")),
        "XDG_CACHE_HOME": str(Path(home, "cache")),
        "XDG_RUNTIME_DIR": str(Path(home, "runtime")),
        "TMPDIR": str(Path(home, "tmp")),
        "LANG": "C.UTF-8",
        "CI": "true",
        "NO_COLOR": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }


@contextmanager
def child(
    argv: list[str],
    env: dict[str, str],
    timeout: float,
    *,
    merge_stderr: bool,
) -> Iterator[tuple[subprocess.Popen[bytes], threading.Event]]:
    for name in ("XDG_RUNTIME_DIR", "TMPDIR"):
        Path(env[name]).mkdir(mode=0o700)
    process = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    timed_out = threading.Event()

    def kill_group() -> None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)

    def expire() -> None:
        timed_out.set()
        kill_group()

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    try:
        yield process, timed_out
    finally:
        timer.cancel()
        kill_group()
        process.wait()
        if process.stdout is not None:
            process.stdout.close()


def run_agent(
    frames: Frames,
    task: str,
    config: dict[str, Any],
    timeout: float,
    max_request_bytes: int,
) -> None:
    result = ""
    agent_error = False
    server = InferenceServer(frames, max_request_bytes)
    loop = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    loop.start()
    try:
        with tempfile.TemporaryDirectory(prefix="agentrelay-", dir="/tmp") as home:
            env = isolated_env(home)
            env.update(
                {
                    "OPENCODE_CONFIG_CONTENT": json.dumps(config, allow_nan=False),
                    "OPENCODE_CONFIG_PROJECT_DISABLE": "true",
                    "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
                    "OPENCODE_DISABLE_AUTOUPDATE": "true",
                    "OPENCODE_DISABLE_FILEWATCHER": "true",
                    "OPENCODE_DISABLE_MODELS_FETCH": "true",
                }
            )
            argv = [
                "opencode",
                "run",
                "--standalone",
                "--format",
                "json",
                "--model",
                "relay/delegate",
                "--",
                task,
            ]
            with child(argv, env, timeout, merge_stderr=False) as (process, timed_out):
                result, agent_error = read_agent_stdout(process)
                child_code = process.wait()
                code = TIMEOUT_EXIT if timed_out.is_set() else child_code
    except (OSError, ValueError):
        # The underlying error may contain paths or payloads.
        code = 1
        agent_error = True
    finally:
        server.shutdown()
        server.server_close()
        loop.join()
    if agent_error or server.bridge_failed:
        frames.send("agent_error")
        if code == 0:
            code = 1
    if result:
        for i in range(0, len(result), 4_000):
            frames.send("text", text=result[i : i + 4_000])
    frames.send("exit", code=code)


def read_agent_stdout(process: subprocess.Popen[bytes]) -> tuple[str, bool]:
    assert process.stdout is not None
    output = ""
    seen = 0
    agent_error = False
    while line := process.stdout.readline(MAX_EVENT + 1):
        seen += len(line)
        if len(line) > MAX_EVENT or seen > MAX_AGENT_OUTPUT:
            raise ProtocolError
        try:
            event = parse_object(line)
        except ProtocolError:
            continue
        if event.get("type") == "error":
            agent_error = True
        if event.get("type") == "text":
            part = event.get("part")
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text = part["text"].encode("utf-8", "replace").decode()
                output = (output + "\n\n" + text).lstrip()[-MAX_TEXT:]
    return output, agent_error


def protected_argv(argv: list[str]) -> list[str]:
    directory = PROTECTED_CHECK_DIRECTORY
    requested = Path(argv[0])
    if not requested.is_relative_to(directory) or directory.resolve(strict=True) != directory:
        raise PermissionError("protected check path escapes the image directory")
    resolved = requested.resolve(strict=True)
    if not resolved.is_relative_to(directory) or not resolved.is_file():
        raise PermissionError("protected check path escapes the image directory")
    return [str(resolved), *argv[1:]]


def run_check(frames: Frames, argv: list[str], timeout: float, *, protected: bool = False) -> None:
    try:
        if protected:
            argv = protected_argv(argv)
        with tempfile.TemporaryDirectory(prefix="agentrelay-", dir="/tmp") as home:
            env = isolated_env(home)
            if protected:
                env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
            with child(argv, env, timeout, merge_stderr=True) as (process, expired):
                stream_check_output(frames, process)
                code = process.wait()
                timed_out = expired.is_set()
    except FileNotFoundError:
        frames.send("output", text="Check executable is unavailable in the sandbox image.\n")
        frames.send("exit", code=None if protected else 127, timed_out=False, unavailable=True)
        return
    except PermissionError:
        frames.send("output", text="Check executable is inaccessible in the sandbox image.\n")
        frames.send("exit", code=None if protected else 126, timed_out=False, unavailable=True)
        return
    except (OSError, RuntimeError):
        frames.send("output", text="Check executable could not be started in the sandbox image.\n")
        frames.send("exit", code=None, timed_out=False, unavailable=True)
        return
    frames.send("exit", code=None if timed_out else code, timed_out=timed_out)


def stream_check_output(frames: Frames, process: subprocess.Popen[bytes]) -> None:
    assert process.stdout is not None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    remaining = MAX_CHECK_OUTPUT
    while chunk := process.stdout.read1(4_096):
        if remaining:
            content = chunk[:remaining]
            remaining -= len(content)
            frames.send("output", text=decoder.decode(content))
    tail = decoder.decode(b"", final=True)
    if tail:
        frames.send("output", text=tail)


def read_timeout(value: Any) -> float:
    if type(value) not in {int, float} or not math.isfinite(value) or not 0 < value <= 3600:
        raise ProtocolError
    return float(value)


def main() -> None:
    frames = Frames(sys.stdin.buffer, sys.stdout.buffer)
    try:
        job = frames.read()
        timeout = read_timeout(job.get("timeout_s"))
        if job.get("mode") == "agent":
            task, config = job.get("task"), job.get("config")
            limit = job.get("max_request_bytes")
            if (
                not isinstance(task, str)
                or not 1 <= len(task) <= MAX_TASK
                or "\0" in task
                or not isinstance(config, dict)
                or type(limit) is not int
                or not 1 <= limit <= 1_000_000
            ):
                raise ProtocolError
            run_agent(frames, task, config, timeout, limit)
        elif job.get("mode") == "check":
            argv = job.get("argv")
            protected = job.get("protected", False)
            if (
                not isinstance(argv, list)
                or not 1 <= len(argv) <= 64
                or type(protected) is not bool
                or not all(
                    isinstance(arg, str) and len(arg) <= 8192 and "\0" not in arg for arg in argv
                )
            ):
                raise ProtocolError
            run_check(frames, argv, timeout, protected=protected)
        else:
            raise ProtocolError
    except (OSError, ValueError, OverflowError):
        with suppress(OSError):
            frames.send("exit", code=1)


if __name__ == "__main__":
    main()
