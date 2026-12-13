import asyncio
import sqlite3

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from dusk.mcp_gateway import ConnectorIdentity, MCPReadGateway
from dusk.mcp_policy import ReadOnlyToolPolicy, tool_definition_digest
from dusk.permits import issue_permit


def test_durable_admission_and_revocation(tmp_path):
    key = Ed25519PrivateKey.generate()
    identity = ConnectorIdentity("tenant", "agent", "operator", "session")
    definition = {"name": "read", "inputSchema": {"type": "object"}}
    policy = ReadOnlyToolPolicy(
        "https://owned.example/mcp", "read", "synthetic", tool_definition_digest(definition)
    )
    database = tmp_path / "audit.sqlite"
    gateway = MCPReadGateway(policy, identity, key.public_key(), database)
    arrivals = []

    async def dispatch(tool, resource):
        arrivals.append((tool, resource))
        return True

    def permit(tenant="tenant"):
        return issue_permit(
            key,
            tenant_id=tenant,
            agent_id=identity.agent,
            action=policy.bind_action(
                principal=identity.principal,
                session=identity.session,
                tool="read",
                resource="synthetic",
                definition=definition,
            ),
            policy_version="mcp-read-v1",
        )

    def execute(runtime, token, resource="synthetic"):
        return asyncio.run(
            runtime.execute(
                token, tool="read", resource=resource, definition=definition, dispatch=dispatch
            )
        )["outcome"]

    token = permit()
    assert execute(gateway, token, "outside") == "DENIED_POLICY"
    assert execute(gateway, permit("other-tenant")) == "DENIED_POLICY"
    assert execute(gateway, token) == "SUCCEEDED"
    restarted = MCPReadGateway(policy, identity, key.public_key(), database)
    assert execute(restarted, token) == "DENIED_REPLAY"
    restarted.revoke()
    assert execute(gateway, permit()) == "DENIED_REVOKED"
    assert arrivals == [("read", "synthetic")]

    with sqlite3.connect(database) as db:
        decisions = db.execute("SELECT outcome FROM mcp_receipts ORDER BY rowid").fetchall()
    assert decisions == [
        ("DENIED_POLICY",),
        ("DENIED_POLICY",),
        ("SUCCEEDED",),
        ("DENIED_REPLAY",),
        ("DENIED_REVOKED",),
    ]
