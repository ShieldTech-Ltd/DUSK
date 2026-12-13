"""Durable admission and audit for an operator-bound MCP connector."""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from time import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from dusk.mcp_policy import ReadOnlyToolPolicy
from dusk.permits import ActionPermit, PermitError, verify_permit

_DISPATCH_TIMEOUT_SECONDS = 10
_LEASE_SECONDS = 30


@dataclass(frozen=True, slots=True)
class ConnectorIdentity:
    """Identity supplied by the authenticated host integration."""

    tenant: str
    agent: str
    principal: str
    session: str


class MCPReadGateway:
    """Verify a permit and record admission before dispatching a fixed read."""

    def __init__(
        self,
        policy: ReadOnlyToolPolicy,
        identity: ConnectorIdentity,
        key: Ed25519PublicKey,
        database: Path,
        *,
        tenant_reads_per_minute: int = 60,
        agent_reads_per_minute: int = 15,
    ) -> None:
        if not 1 <= agent_reads_per_minute <= tenant_reads_per_minute:
            raise ValueError("MCP quotas require 1 <= agent limit <= tenant limit")
        self.tenant_reads_per_minute = tenant_reads_per_minute
        self.agent_reads_per_minute = agent_reads_per_minute
        self.policy = policy
        self.identity = identity
        self.key = key
        self.database = database
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS mcp_receipts (
                id TEXT PRIMARY KEY, permit_id TEXT UNIQUE, outcome TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS mcp_receipt_scope (
                receipt TEXT PRIMARY KEY REFERENCES mcp_receipts(id),
                tenant TEXT NOT NULL, agent TEXT NOT NULL, principal TEXT NOT NULL,
                session TEXT NOT NULL, definition_digest TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS mcp_revoked_sessions (
                tenant TEXT NOT NULL, agent TEXT NOT NULL, principal TEXT NOT NULL,
                session TEXT NOT NULL, PRIMARY KEY (tenant, agent, principal, session)
            )""")

            db.execute("""CREATE TABLE IF NOT EXISTS mcp_rate_limits (
                tenant TEXT NOT NULL, scope TEXT NOT NULL, agent TEXT NOT NULL,
                minute INTEGER NOT NULL, reads INTEGER NOT NULL,
                PRIMARY KEY (tenant, scope, agent)
            )""")

            db.execute("""CREATE TABLE IF NOT EXISTS mcp_active_reads (
                tenant TEXT PRIMARY KEY, receipt TEXT NOT NULL, expires_at INTEGER NOT NULL
            )""")

    def _has_active_read(self, db: sqlite3.Connection) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM mcp_active_reads WHERE tenant=? AND expires_at>?",
                (self.identity.tenant, int(time())),
            ).fetchone()
            is not None
        )

    def _take_quota(self, db: sqlite3.Connection) -> bool:
        minute = int(time()) // 60
        tenant = self.identity.tenant
        limits = (
            ("tenant", "", self.tenant_reads_per_minute),
            ("agent", self.identity.agent, self.agent_reads_per_minute),
        )
        for scope, agent, maximum in limits:
            row = db.execute(
                """SELECT reads FROM mcp_rate_limits
                WHERE tenant=? AND scope=? AND agent=? AND minute=?""",
                (tenant, scope, agent, minute),
            ).fetchone()
            if row and row[0] >= maximum:
                return False
        for scope, agent, _ in limits:
            db.execute(
                """INSERT INTO mcp_rate_limits VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(tenant, scope, agent) DO UPDATE SET
                    reads=CASE WHEN minute=excluded.minute THEN reads+1 ELSE 1 END,
                    minute=excluded.minute""",
                (tenant, scope, agent, minute),
            )
        return True

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database, timeout=5)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def _identity_values(self) -> tuple[str, str, str, str]:
        identity = self.identity
        return identity.tenant, identity.agent, identity.principal, identity.session

    def revoke(self) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO mcp_revoked_sessions VALUES (?, ?, ?, ?)",
                self._identity_values(),
            )

    def _record_scope(self, db: sqlite3.Connection, receipt: str) -> None:
        db.execute(
            "INSERT INTO mcp_receipt_scope VALUES (?, ?, ?, ?, ?, ?)",
            (receipt, *self._identity_values(), self.policy.definition_digest),
        )

    def _admit(
        self,
        receipt: str,
        permit: ActionPermit,
        tool: str,
        resource: str,
        definition: dict[str, object],
    ) -> str:
        with self._transaction() as db:
            try:
                action = self.policy.bind_action(
                    principal=self.identity.principal,
                    session=self.identity.session,
                    tool=tool,
                    resource=resource,
                    definition=definition,
                )
                if permit.expires_at - permit.issued_at > timedelta(seconds=30):
                    raise PermitError("MCP pilot permit exceeds the 30-second lifetime")
                verify_permit(
                    permit,
                    self.key,
                    tenant_id=self.identity.tenant,
                    agent_id=self.identity.agent,
                    action=action,
                    policy_version="mcp-read-v1",
                )
            except (PermitError, ValueError, TypeError):
                outcome = "DENIED_POLICY"
            else:
                revoked = db.execute(
                    """SELECT 1 FROM mcp_revoked_sessions
                    WHERE tenant=? AND agent=? AND principal=? AND session=?""",
                    self._identity_values(),
                ).fetchone()
                replayed = db.execute(
                    "SELECT 1 FROM mcp_receipts WHERE permit_id=?", (permit.permit_id,)
                ).fetchone()
                if revoked:
                    outcome = "DENIED_REVOKED"
                elif replayed:
                    outcome = "DENIED_REPLAY"
                elif self._has_active_read(db):
                    outcome = "DENIED_CONCURRENCY"
                elif not self._take_quota(db):
                    outcome = "DENIED_QUOTA"
                else:
                    db.execute(
                        """INSERT INTO mcp_receipts (id, permit_id, outcome)
                        VALUES (?, ?, 'ADMITTED')""",
                        (receipt, permit.permit_id),
                    )
                    db.execute(
                        """INSERT INTO mcp_active_reads VALUES (?, ?, ?)
                        ON CONFLICT(tenant) DO UPDATE SET
                            receipt=excluded.receipt, expires_at=excluded.expires_at""",
                        (self.identity.tenant, receipt, int(time()) + _LEASE_SECONDS),
                    )
                    self._record_scope(db, receipt)
                    return "ADMITTED"
            db.execute("INSERT INTO mcp_receipts (id, outcome) VALUES (?, ?)", (receipt, outcome))
            self._record_scope(db, receipt)
            return outcome

    async def execute(
        self,
        permit: ActionPermit,
        *,
        tool: str,
        resource: str,
        definition: dict[str, object],
        dispatch: Callable[[str, str], Awaitable[bool]],
    ) -> dict[str, str]:
        """Return a receipt and status. Connector output stays outside the receipt."""
        receipt = str(uuid.uuid4())
        outcome = self._admit(receipt, permit, tool, resource, definition)
        if outcome == "ADMITTED":
            outcome = "UPSTREAM_UNCERTAIN"
            try:
                async with asyncio.timeout(_DISPATCH_TIMEOUT_SECONDS):
                    outcome = "SUCCEEDED" if await dispatch(tool, resource) else "UPSTREAM_ERROR"
            except TimeoutError:
                outcome = "UPSTREAM_UNCERTAIN"
            except Exception:
                outcome = "UPSTREAM_ERROR"
            finally:
                with self._transaction() as db:
                    db.execute("UPDATE mcp_receipts SET outcome=? WHERE id=?", (outcome, receipt))
                    db.execute(
                        "DELETE FROM mcp_active_reads WHERE tenant=? AND receipt=?",
                        (self.identity.tenant, receipt),
                    )
        return {"receipt_id": receipt, "outcome": outcome}
