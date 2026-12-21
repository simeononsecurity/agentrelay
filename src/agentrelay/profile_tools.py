"""Worker-only input adapters. No caller-supplied URLs, paths or executable code."""

import asyncio
import base64
import html
import json
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx

from .config import Sandbox, Source
from .domain import RelayError
from .sandbox import Docker, SandboxError, receive, send

SEARCH_URLS = {
    "wikipedia": "https://en.wikipedia.org/w/api.php",
    "crossref": "https://api.crossref.org/works",
}


async def search(source: Source, query: str) -> list[dict[str, str]]:
    params = (
        {"action": "query", "format": "json", "list": "search", "srsearch": query, "srlimit": "5"}
        if source == "wikipedia"
        else {"query.bibliographic": query, "rows": "5", "select": "DOI,title,abstract"}
    )
    try:
        async with (
            asyncio.timeout(15),
            httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=10,
                headers={
                    "User-Agent": "AgentRelay/1.0 (https://github.com/simeononsecurity/agentrelay)",
                    "Accept-Encoding": "identity",
                },
            ) as client,
            client.stream("GET", SEARCH_URLS[source], params=params) as response,
        ):
            if (
                response.status_code != 200
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                raise ValueError
            raw = bytearray()
            async for chunk in response.aiter_raw():
                raw.extend(chunk)
                if len(raw) > 512000:
                    raise ValueError
        payload = json.loads(raw)
        rows = payload["query"]["search"] if source == "wikipedia" else payload["message"]["items"]
        results = []
        for row in rows[:5]:
            if source == "wikipedia":
                title = row["title"]
                url = "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_"), safe="")
                excerpt = row["snippet"]
            else:
                title = (row.get("title") or ["Untitled"])[0]
                url = "https://doi.org/" + quote(row["DOI"], safe="/")
                excerpt = row.get("abstract", "")
            if len(url) > 1024:
                continue
            results.append(
                {
                    "title": title[:300],
                    "url": url,
                    "excerpt": html.unescape(re.sub(r"<[^>]*>", "", excerpt[:4000]))[:1400],
                }
            )
        if not results:
            raise ValueError
        return results
    except (
        TimeoutError,
        httpx.HTTPError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        IndexError,
    ):
        raise RelayError("public search failed or returned no usable records") from None


def validate_image(encoded: str, *, processed: bool = False) -> None:
    """Check envelope only. Decode pixels exclusively inside the pinned container."""
    try:
        raw = base64.b64decode(encoded, validate=True)
        if base64.b64encode(raw).decode("ascii") == encoded:
            if processed:
                if (
                    len(raw) <= 60_000
                    and raw.startswith(b"\xff\xd8\xff")
                    and raw.endswith(b"\xff\xd9")
                ):
                    return
            elif len(raw) <= 2_000_000 and raw.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                return
    except ValueError:
        pass
    if processed:
        raise SandboxError("invalid processed image")
    raise RelayError("supply one raw base64 PNG or JPEG up to 2 MB")


async def process_input(sandbox: Sandbox, directory: Path, frame: dict) -> str | dict:
    docker = await Docker.open(sandbox)
    if docker.image_id != sandbox.image:
        raise SandboxError("profile sandbox image must match the configured digest")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as empty:
        async with (
            asyncio.timeout(25),
            docker.container(
                Path(empty),
                Path(__file__).with_name("profile_entry.py"),
                writable=False,
                frame_limit=400000,
            ) as process,
        ):
            await send(process, frame)
            if process.stdin:
                process.stdin.close()
            output = await anext(receive(process), None)
            if output is None or await process.wait() != 0:
                raise SandboxError("profile processing failed, check input format and limits")
            data = output.get("data")
            if "image_base64" in frame and isinstance(data, str):
                validate_image(data, processed=True)
                return data
            if ("values" in frame and isinstance(data, dict)) or (
                "pdf_base64" in frame and isinstance(data, str) and 0 < len(data) <= 48000
            ):
                return data
            raise SandboxError("unexpected profile processing result")
