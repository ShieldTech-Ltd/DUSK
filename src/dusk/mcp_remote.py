"""Streamable HTTP adapter for the single approved MCP read."""

from __future__ import annotations

import asyncio
from copy import deepcopy

import httpx2
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from dusk.mcp_gateway import MCPReadGateway
from dusk.mcp_policy import ReadOnlyToolPolicy
from dusk.permits import ActionPermit


class RemoteMCPRead:
    """Use an operator-provided, provider-enforced read-only credential."""

    def __init__(self, policy: ReadOnlyToolPolicy, credential: str) -> None:
        if not credential:
            raise ValueError("MCP provider credential is required")
        self.policy = policy
        self._credential = credential

    async def __call__(self, tool: str, resource: str) -> bool:
        if tool != self.policy.tool or resource != self.policy.resource:
            return False
        async with (
            asyncio.timeout(10),
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {self._credential}"},
                follow_redirects=False,
                trust_env=False,
            ) as client,
            streamable_http_client(
                self.policy.endpoint, http_client=client, max_sse_event_size=65536
            ) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            page = await session.list_tools()
            matching = [entry for entry in page.tools if entry.name == tool]
            if page.next_cursor or len(matching) != 1:
                return False
            self.policy.verify_definition(matching[0].model_dump(mode="json", by_alias=True))
            result = await session.call_tool(tool, arguments={"resource": resource})
            return isinstance(result, types.CallToolResult) and not result.is_error


class MCPReadConnector:
    """Host entry point for an authenticated identity and approved remote read."""

    def __init__(
        self,
        gateway: MCPReadGateway,
        credential: str,
        approved_definition: dict[str, object],
    ) -> None:
        gateway.policy.verify_definition(approved_definition)
        self._gateway = gateway
        self._remote = RemoteMCPRead(gateway.policy, credential)
        self._definition = deepcopy(approved_definition)

    async def execute(self, permit: ActionPermit, *, tool: str, resource: str) -> dict[str, str]:
        """Dispatch through the configured adapter after durable admission."""
        return await self._gateway.execute(
            permit,
            tool=tool,
            resource=resource,
            definition=self._definition,
            dispatch=self._remote,
        )
