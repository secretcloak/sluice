"""The gateway forwards calls faithfully and survives servers that misbehave."""

import asyncio

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from sluice.approvals import Approvals
from sluice.audit import AuditLog
from sluice.config import Config
from sluice.engine import Session
from sluice.gateway import Gateway, Tools, mcp_server


async def serve_agent(folder, *upstreams):
    """The MCP server an agent would talk to, in front of the given servers."""
    tools = Tools()
    for name, client in upstreams:
        await tools.add_server(name, client)
    labels = {"math__add": {"effect": "read"}, "math__crash": {"effect": "read"}}
    config = {"servers": {"math": {"command": "unused"}}, "tools": labels}
    session = Session(Config.model_validate(config))
    gateway = Gateway(tools, session, Approvals(folder), AuditLog(folder / "log.jsonl"), "s1")
    return mcp_server(tools, lambda _ctx, name, arguments: gateway.call(name, arguments))


def make_server():
    server = MCPServer("upstream")

    @server.tool()
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    @server.tool()
    def crash() -> str:
        """Always fails."""
        raise RuntimeError("boom")

    return server


def through_gateway(folder, use):
    """Run `use(agent)` with an agent connected to a gateway in front of make_server()."""

    async def run():
        async with Client(make_server()) as upstream:
            server = await serve_agent(folder, ("math", upstream))
            async with Client(server) as agent:
                return await use(agent)

    return asyncio.run(run())


def test_tools_keep_their_description_and_inputs(tmp_path):
    async def direct():
        async with Client(make_server()) as client:
            return (await client.list_tools()).tools

    async def listed(agent):
        return (await agent.list_tools()).tools

    originals = {f"math__{tool.name}": tool for tool in asyncio.run(direct())}
    offered = {tool.name: tool for tool in through_gateway(tmp_path, listed)}
    assert offered.keys() == originals.keys()
    for name, tool in offered.items():
        assert tool.description == originals[name].description
        assert tool.input_schema == originals[name].input_schema


def test_results_pass_through_unchanged(tmp_path):
    async def use(agent):
        return await agent.call_tool("math__add", {"a": 2, "b": 3})

    result = through_gateway(tmp_path, use)
    assert not result.is_error
    assert result.content[0].text == "5"
    assert result.structured_content == {"result": 5}


@pytest.mark.parametrize("tool", ["math__crash", "math__missing", "add"])
def test_a_failed_call_does_not_end_the_session(tmp_path, tool):
    async def use(agent):
        failed = await agent.call_tool(tool, {})
        return failed, await agent.call_tool("math__add", {"a": 1, "b": 1})

    failed, after = through_gateway(tmp_path, use)
    assert failed.is_error
    assert after.content[0].text == "2"


def test_two_servers_cannot_claim_the_same_tool_name(tmp_path):
    async def run():
        async with Client(make_server()) as upstream:
            await serve_agent(tmp_path, ("math", upstream), ("math", upstream))

    with pytest.raises(BaseException) as caught:
        asyncio.run(run())
    assert "math__add" in repr(caught.value)
