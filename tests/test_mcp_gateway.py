import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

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

    def permit(tenant="tenant", *, now=None, ttl=30):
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
            now=now,
            ttl_seconds=ttl,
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
    assert execute(gateway, permit(ttl=31)) == "DENIED_POLICY"
    expired = permit(now=datetime.now(UTC) - timedelta(minutes=1))
    assert execute(gateway, expired) == "DENIED_POLICY"
    restarted = MCPReadGateway(policy, identity, key.public_key(), database)

    async def race():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def wait_in_connector(tool, resource):
            await dispatch(tool, resource)
            entered.set()
            await release.wait()
            return True

        args = {"tool": "read", "resource": "synthetic", "definition": definition}
        async with asyncio.timeout(5):
            winner = asyncio.create_task(gateway.execute(token, dispatch=wait_in_connector, **args))
            await entered.wait()
            try:
                duplicate = await restarted.execute(token, dispatch=dispatch, **args)
                assert duplicate["outcome"] == "DENIED_REPLAY"
                competing = await restarted.execute(permit(), dispatch=dispatch, **args)
                assert competing["outcome"] == "DENIED_CONCURRENCY"
            finally:
                release.set()
                assert (await winner)["outcome"] == "SUCCEEDED"

    asyncio.run(race())
    assert execute(restarted, token) == "DENIED_REPLAY"
    restarted.revoke()
    assert execute(gateway, permit()) == "DENIED_REVOKED"
    assert arrivals == [("read", "synthetic")]

    with sqlite3.connect(database) as db:
        decisions = db.execute("SELECT outcome FROM mcp_receipts ORDER BY rowid").fetchall()
        scopes = db.execute(
            """SELECT scope.tenant, scope.agent, scope.principal, scope.session,
                      scope.definition_digest
               FROM mcp_receipts AS receipt
               JOIN mcp_receipt_scope AS scope ON scope.receipt = receipt.id"""
        ).fetchall()
    assert scopes == [
        (
            identity.tenant,
            identity.agent,
            identity.principal,
            identity.session,
            policy.definition_digest,
        )
    ] * len(decisions)
    assert decisions == [
        ("DENIED_POLICY",),
        ("DENIED_POLICY",),
        ("DENIED_POLICY",),
        ("DENIED_POLICY",),
        ("SUCCEEDED",),
        ("DENIED_REPLAY",),
        ("DENIED_CONCURRENCY",),
        ("DENIED_REPLAY",),
        ("DENIED_REVOKED",),
    ]


def test_quota_survives_session_rotation_and_isolates_tenants(tmp_path, monkeypatch):
    import dusk.mcp_gateway as module

    clock = [120]
    monkeypatch.setattr(module, "time", lambda: clock[0])
    key = Ed25519PrivateKey.generate()
    definition = {"name": "read", "inputSchema": {"type": "object"}}
    policy = ReadOnlyToolPolicy(
        "https://owned.example/mcp", "read", "synthetic", tool_definition_digest(definition)
    )
    database = tmp_path / "shared.sqlite"
    arrivals = []

    def read(tenant, agent, session):
        identity = ConnectorIdentity(tenant, agent, "principal", session)
        gateway = MCPReadGateway(
            policy,
            identity,
            key.public_key(),
            database,
            agent_reads_per_minute=1,
            tenant_reads_per_minute=2,
        )
        request = {"tool": "read", "resource": "synthetic", "definition": definition}
        permit = issue_permit(
            key,
            tenant_id=tenant,
            agent_id=agent,
            policy_version="mcp-read-v1",
            action=policy.bind_action(principal="principal", session=session, **request),
        )

        async def dispatch(tool, resource):
            arrivals.append((tenant, agent, session))
            return True

        return asyncio.run(gateway.execute(permit, dispatch=dispatch, **request))["outcome"]

    assert read("a", "one", "original") == "SUCCEEDED"
    for number in range(12):
        assert read("a", "one", f"rotated-{number}") == "DENIED_QUOTA"
    assert read("a", "two", "original") == "SUCCEEDED"
    assert read("a", "three", "original") == "DENIED_QUOTA"
    assert read("b", "one", "original") == "SUCCEEDED"
    clock[0] = 180
    assert read("a", "one", "renewed") == "SUCCEEDED"
    assert arrivals == [
        ("a", "one", "original"),
        ("a", "two", "original"),
        ("b", "one", "original"),
        ("a", "one", "renewed"),
    ]
