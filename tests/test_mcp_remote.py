"""Exercise the real SDK client against an owned in-memory HTTP fixture."""

import json

import httpx2
import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from mcp import types

from dusk.cli import main
from dusk.mcp_gateway import ConnectorIdentity
from dusk.mcp_policy import ReadOnlyToolPolicy, tool_definition_digest
from dusk.permits import issue_permit


@pytest.mark.parametrize("scenario", ["approved", "changed_definition", "audit_unavailable"])
def test_remote_read_checks_admission_before_call(monkeypatch, tmp_path, scenario):
    change_definition = scenario == "changed_definition"
    audit_unavailable = scenario == "audit_unavailable"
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
    requests = []
    calls = []

    async def handle(request):
        assert str(request.url) == policy.endpoint
        assert request.headers["authorization"] == "Bearer fixture-read-only"
        message = json.loads(request.content)
        method = message["method"]
        requests.append(method)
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

    public_key = tmp_path / "permit.pub"
    public_key.write_bytes(
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    config = tmp_path / "config.json"
    audit_database = tmp_path / "audit.sqlite"
    if audit_unavailable:
        audit_database.mkdir()
    config.write_text(
        json.dumps(
            {
                "identity": {
                    name: getattr(identity, name)
                    for name in ("tenant", "agent", "principal", "session")
                },
                "policy": {
                    name: getattr(policy, name)
                    for name in ("endpoint", "tool", "resource", "definition_digest")
                },
                "verification_key": str(public_key),
                "audit_database": str(audit_database),
                "tool_definition": approved,
            }
        ),
        encoding="utf-8",
    )
    token = tmp_path / "permit.json"
    token.write_text(
        json.dumps({**permit.unsigned_payload(), "signature": permit.signature}), encoding="utf-8"
    )
    invoked = CliRunner().invoke(
        main,
        ["mcp-read", "--config", str(config), "--permit", str(token)],
        env={"DUSK_MCP_PROVIDER_TOKEN": "fixture-read-only"},
    )
    assert invoked.exit_code == int(change_definition or audit_unavailable), invoked.output
    if audit_unavailable:
        assert "audit state" in invoked.output
        assert "fixture-read-only" not in invoked.output
        assert requests == []
        return
    receipt = json.loads(invoked.output)
    if change_definition:
        assert receipt["outcome"] == "UPSTREAM_ERROR"
        assert calls == []
    else:
        assert receipt["outcome"] == "SUCCEEDED"
        assert len(calls) == 1
        assert calls[0]["name"] == "read_record"
        assert calls[0]["arguments"] == {"resource": "synthetic"}
