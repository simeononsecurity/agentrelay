"""Exercise the published example arguments against an isolated MCP queue, without inference."""

import asyncio
import json
from pathlib import Path

from test_tool_access import settings

from agentrelay.config import Settings
from agentrelay.mcp_server import create_server
from agentrelay.service import Relay
from agentrelay.store import Store

ROOT = Path(__file__).resolve().parents[1]


def example(path):
    return json.loads(path.read_text().split("```json\n", 1)[1].split("```", 1)[0])


def test_example_skill_calls_and_skip_receipt(tmp_path):
    cfg = settings(tmp_path)
    cfg["profiles"]["guide"] = {"role": "researcher"}
    cfg["mcp_tools"]["find_manual"] = cfg["mcp_tools"]["read_docs"]
    cfg["workspaces"]["reference"] = {
        "text_only": True,
        "endpoints": ["alpha"],
        "profiles": ["guide"],
        "retention_days": 1,
        "mcp": {"profiles": {"guide": ["find_manual"]}, "models": {"alpha": ["fixture"]}},
    }
    relay = Relay(Settings.model_validate(cfg), Store(tmp_path / "state"))
    server = create_server(relay)

    async def verify():
        for skill, tool in [
            ("inspect", "submit_workspace_job"),
            ("analyze", "submit_text_completion"),
            ("research", "submit_tool_enabled_job"),
            ("audit", "get_delegation_report"),
        ]:
            args = example(ROOT / "examples" / "skills" / f"agentrelay-{skill}" / "SKILL.md")
            _, response = await server.call_tool(tool, args)
            if skill == "audit":
                assert response["work_jobs"] == 1 and not response["test_jobs"]
            else:
                assert response["status"] == "queued"
                _, retry = await server.call_tool(tool, args)
                assert retry["id"] == response["id"]
        args = example(ROOT / "docs" / "service-operations.md")
        _, first = await server.call_tool("record_delegation_skip", args)
        _, resume = await server.call_tool("record_delegation_skip", dict(args, request_id="retry"))
        assert first["recorded"] and not resume["recorded"]

    asyncio.run(verify())
