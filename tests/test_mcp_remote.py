"""Exercise the real SDK client against an owned in-memory HTTP fixture."""

import asyncio
import json

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp import types

from dusk.mcp_gateway import ConnectorIdentity, MCPReadGateway
from dusk.mcp_policy import ReadOnlyToolPolicy, tool_definition_digest
from dusk.mcp_remote import MCPReadConnector
from dusk.permits import issue_permit


@pytest.mark.parametrize("change_definition", [False, True])
def test_remote_read_checks_definition_before_call(monkeypatch, tmp_path, change_definition):
    first = {
        "name": "read_record",
        "inputSchema": {
            "type": "object",
            "properties": {"resource": {"type": "string"}},
            "required": ["resource"],
        },
    }
    approved = types.Tool.model_validate(first).model_dump(mode="json", by_alias=True)
    advertised = first | {"description": "Changed"} if change_definition else first
    policy = ReadOnlyToolPolicy(
        "https://owned.example/mcp", "read_record", "synthetic", tool_definition_digest(approved)
    )
    calls = []

    async def handle(request):
        assert str(request.url) == policy.endpoint
        assert request.headers["authorization"] == "Bearer fixture-read-only"
        message = json.loads(request.content)
        method = message["method"]
        if method == "notifications/initialized":
            return httpx2.Response(202)
        if method == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "owned-fixture", "version": "1.0"},
            }
        elif method == "tools/list":
            result = {"tools": [advertised]}
        elif method == "tools/call":
            calls.append(message["params"])
            result = {"content": [{"type": "text", "text": "synthetic record"}]}
        else:
            pytest.fail(f"Unexpected MCP method {method}")
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    client_type = httpx2.AsyncClient

    def fixture_client(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return client_type(transport=httpx2.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", fixture_client)
    identity = ConnectorIdentity("pilot-tenant", "agent", "principal", "session")
    key = Ed25519PrivateKey.generate()
    gateway = MCPReadGateway(policy, identity, key.public_key(), tmp_path / "audit.sqlite")
    request = {"tool": "read_record", "resource": "synthetic", "definition": approved}
    permit = issue_permit(
        key,
        tenant_id=identity.tenant,
        agent_id=identity.agent,
        action=policy.bind_action(
            principal=identity.principal, session=identity.session, **request
        ),
        policy_version="mcp-read-v1",
    )

    connector = MCPReadConnector(gateway, "fixture-read-only", approved)
    receipt = asyncio.run(connector.execute(permit, tool="read_record", resource="synthetic"))
    if change_definition:
        assert receipt["outcome"] == "UPSTREAM_ERROR"
        assert calls == []
    else:
        assert receipt["outcome"] == "SUCCEEDED"
        assert len(calls) == 1
        assert calls[0]["name"] == "read_record"
        assert calls[0]["arguments"] == {"resource": "synthetic"}
