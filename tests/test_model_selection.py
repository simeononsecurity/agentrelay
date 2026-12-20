import asyncio

from test_release_controls import settings_for

from agentrelay.config import Settings
from agentrelay.domain import JobRequest
from agentrelay.mcp_server import create_server
from agentrelay.service import Relay
from agentrelay.store import Store


def test_guidance_is_advisory_and_explicit_routes_require_endpoint(tmp_path):
    data = settings_for(tmp_path)
    settings = Settings.model_validate(data)
    baseline = settings.fingerprint()
    beta = data["endpoints"]["beta"]
    beta["models"]["fixture"]["guidance"] = "Long context only"
    assert Settings.model_validate(data).fingerprint() == baseline
    beta.update(priority=1000, selection="explicit")
    settings = Settings.model_validate(data)
    assert settings.fingerprint() != baseline
    relay = Relay(settings, Store(tmp_path / "state"))
    server = create_server(relay)
    _, listing = asyncio.run(server.call_tool("list_inference_models", {"endpoint": "beta"}))
    (route,) = listing["result"]
    assert route["guidance"] == "Long context only"
    assert route["selection"] == "explicit" and route["priority"] == 1000
    for request in (
        JobRequest(workspace="demo", task="review"),
        JobRequest(workspace="demo", task="review", model="fixture"),
        JobRequest(task="hello", mode="complete"),
    ):
        assert [r.endpoint for r in relay.routes(request)] == ["alpha"]
        pinned = request.model_copy(update={"endpoint": "beta"})
        assert [r.endpoint for r in relay.routes(pinned)] == ["beta"]
