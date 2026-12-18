import asyncio

import httpx
import pytest
from test_integration import response

from agentrelay.config import Endpoint
from agentrelay.providers import Provider


def probe(handler, models, *, root="https://models.invalid/v1", **kwargs):
    endpoint = Endpoint(base_url=root, models={name: {} for name in models}, **kwargs)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await Provider(client, endpoint).models("local")

    return asyncio.run(run())


def test_llama_and_strata_catalog_aliases_are_exact_and_scoped():
    def handler(request):
        assert request.url.path == "/v1/models"
        return response(
            {
                "data": [
                    {
                        "id": "weights.gguf",
                        "aliases": ["chat", "unused", None, {}, "chat"],
                        "tags": ["tag"],
                        "metadata": {"provider": {"id": "west"}},
                    },
                    {"id": "unloaded", "status": {"value": "unloaded"}, "aliases": ["fast"]},
                    {"id": "fast", "alias_of": "unloaded", "aliases": ["fast"]},
                    {"id": "other", "aliases": "wrong"},
                    {"id": "x" * 170, "aliases": ["short"]},
                ],
                "models": [{"name": "legacy"}],
            },
        )

    report = probe(
        handler,
        ["chat", "Chat", "west/chat", "east/chat", "fast", "tag", "legacy", "wrong", "short"],
    )
    assert report.reachable
    assert report.missing_models == ["Chat", "east/chat", "legacy", "tag", "wrong"]
    assert report.served_models == [
        "chat",
        "fast",
        "other",
        "short",
        "unloaded",
        "weights.gguf",
        "west/chat",
    ]


@pytest.mark.parametrize("status", [404, 405])
def test_ollama_native_fallback_only_for_missing_models_endpoint(status):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        assert request.url.host == "models.invalid"
        assert "authorization" not in request.headers
        if request.url.path == "/v1/models":
            return httpx.Response(status)
        return response(
            {
                "models": [
                    {"name": "example:4b", "model": "other"},
                    {"model": "org/example:latest"},
                    {"name": "fixed"},
                    {},
                    None,
                ]
            },
        )

    report = probe(handler, ["example:4b", "org/example:latest", "fixed", "other", "example"])
    assert paths == ["/v1/models", "/api/tags"]
    assert report.reachable
    assert report.served_models == ["example:4b", "fixed", "org/example:latest"]
    assert report.missing_models == ["example", "other"]


@pytest.mark.parametrize(
    ("status", "path", "options"),
    [
        (401, "/v1", {}),
        (403, "/v1", {}),
        (429, "/v1", {}),
        (503, "/v1", {}),
        (404, "/tenant/v1", {}),
        (404, "/v1", {"protocol": "anthropic"}),
        (404, "/v1", {"key_env": "TEST_MODEL_TOKEN"}),
    ],
)
def test_catalog_fallback_boundaries(monkeypatch, status, path, options):
    monkeypatch.setenv("TEST_MODEL_TOKEN", "test-token")
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(status)

    report = probe(handler, ["chat"], root=f"https://models.invalid{path}", **options)
    assert not report.reachable
    assert str(status) in report.error
    assert paths == [f"{path}/models"]


def test_native_catalog_and_standard_empty_catalog_are_distinct():
    native = {"models": [{"model": "coder:latest"}]}
    report = probe(lambda _: response(native), ["coder:latest"])
    assert report.reachable and report.served_models == ["coder:latest"]
    mixed = {**native, "data": []}
    report = probe(lambda _: response(mixed), ["coder:latest"])
    assert report.reachable and report.missing_models == ["coder:latest"]


@pytest.mark.parametrize("payload", [{"data": None, "models": []}, {"models": {}}, {}])
def test_invalid_catalog_does_not_trigger_a_second_request(payload):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return response(payload)

    report = probe(handler, ["chat"])
    assert not report.reachable
    assert paths == ["/v1/models"]
