"""Operator entry point for the governed MCP read pilot."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import click
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from dusk.mcp_gateway import ConnectorIdentity, MCPReadGateway
from dusk.mcp_policy import ReadOnlyToolPolicy
from dusk.permits import ActionPermit

_FILE = click.Path(exists=True, dir_okay=False, path_type=Path)


def _read_object(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        raw = stream.read(128 * 1024 + 1)
    if len(raw) > 128 * 1024:
        raise ValueError("pilot input is too large")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("pilot input must be a JSON object")
    return value


@click.command("mcp-read", help="Run one configured MCP read using an operator-issued permit.")
@click.option("--config", required=True, type=_FILE)
@click.option("--permit", "permit_path", required=True, type=_FILE)
def mcp_read(config: Path, permit_path: Path) -> None:
    from dusk.mcp_remote import MCPReadConnector

    try:
        settings = _read_object(config)
        identity = ConnectorIdentity(**settings["identity"])
        policy = ReadOnlyToolPolicy(**settings["policy"])
        key = load_pem_public_key(Path(settings["verification_key"]).read_bytes())
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("Ed25519 verification key required")
        permit_fields = _read_object(permit_path)
        for field in ("issued_at", "expires_at"):
            permit_fields[field] = datetime.fromisoformat(permit_fields[field])
        permit = ActionPermit(**permit_fields)
        gateway = MCPReadGateway(policy, identity, key, Path(settings["audit_database"]))
        connector = MCPReadConnector(
            gateway, os.environ["DUSK_MCP_PROVIDER_TOKEN"], settings["tool_definition"]
        )
        result = asyncio.run(connector.execute(permit, tool=policy.tool, resource=policy.resource))
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        raise click.ClickException(
            "MCP pilot failed to load configuration or audit state"
        ) from None
    click.echo(json.dumps(result))
    if result["outcome"] != "SUCCEEDED":
        raise click.exceptions.Exit(1)
