"""Probe operator-defined backend health endpoints independently of inference."""

import asyncio
import hashlib
import json
import os
import stat
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import httpx

from . import USER_AGENT

TTL = 15


async def probe(client, url):
    try:
        async with (
            asyncio.timeout(2),
            client.stream(
                "GET",
                url,
                follow_redirects=False,
                headers={"Accept-Encoding": "identity", "User-Agent": USER_AGENT},
            ) as response,
        ):
            if response.status_code not in (200, 503):
                return "down"
            data = bytearray()
            async for chunk in response.aiter_raw():
                data.extend(chunk)
                if len(data) > 8192:
                    return "down"
            fields = json.loads(data)
            if (
                not isinstance(fields, dict)
                or any(
                    fields.get(k, False) is not False
                    for k in (
                        "maintenance",
                        "recovery_required",
                        "recovery_storage_failed",
                        "native_recovery_required",
                    )
                )
                or fields.get("upstream_healthy", True) is not True
            ):
                return "down"
            if fields.get("request_busy", False) is not False:
                return "busy"
            if response.status_code == 200 and (
                fields.get("status") in ("ok", "healthy", "ready", "idle-ready")
                or ("status" not in fields and fields.get("upstream_healthy") is True)
            ):
                return "ready"
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
        pass
    return "down"


def cache_file(directory: Path, url: str) -> Path:
    return directory / ("broker-" + hashlib.sha256(url.encode()).hexdigest() + ".json")


async def refresh(directory, url, transport=None):
    # A separate client prevents credential, environment proxy and cookie inheritance.
    async with httpx.AsyncClient(trust_env=False, transport=transport) as client:
        state = await probe(client, url)
    path = cache_file(directory, url)
    tmp = directory / ("broker-" + uuid4().hex + ".tmp")
    try:
        with tmp.open("x") as stream:
            json.dump([time.time(), state], stream)
        os.replace(tmp, path)
    except OSError:
        # A stale snapshot never authorizes inference.
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


async def monitor(urls, directory, transport=None):
    limit = asyncio.Semaphore(8)

    async def watch(url):
        while True:
            async with limit:
                await refresh(directory, url, transport)
            await asyncio.sleep(5)

    async with asyncio.TaskGroup() as group:
        for url in urls:
            group.create_task(watch(url))


def read(directory, url):
    try:
        fd = os.open(cache_file(directory, url), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o022
                or info.st_size > 128
            ):
                return "unknown"
            payload = json.loads(stream.read(129))
            if not isinstance(payload, list) or len(payload) != 2:
                return "unknown"
            at, state = payload
        if (
            type(at) in (float, int)
            and 0 <= time.time() - at <= TTL
            and state in ("ready", "busy", "down")
        ):
            return state
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        pass
    return "unknown"


def snapshot(settings, directory):
    return {
        name: {alias: read(directory, url) for alias, url in config.broker_health_urls.items()}
        for name, config in settings.endpoints.items()
        if config.broker_health_urls
    }


def unavailable(states):
    return {name for name, group in states.items() if group and "ready" not in group.values()}
