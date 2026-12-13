"""Fixed admission policy for the read-only remote MCP pilot."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from dusk.permits import PermitBindingError

_HASH = re.compile(r"[0-9a-f]{64}\Z")


def tool_definition_digest(definition: dict[str, object]) -> str:
    """Fingerprint the complete, JSON-compatible MCP tool definition."""
    encoded = json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class ReadOnlyToolPolicy:
    """Operator-approved endpoint, tool definition, and single resource."""

    endpoint: str
    tool: str
    resource: str
    definition_digest: str

    def __post_init__(self) -> None:
        url = urlsplit(self.endpoint)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or any(character.isspace() or character == "\\" for character in self.endpoint)
        ):
            raise ValueError("MCP endpoint must be an absolute HTTPS URL without credentials")
        if not self.tool or not self.resource or not _HASH.fullmatch(self.definition_digest):
            raise ValueError("MCP policy requires a tool, resource and definition digest")

    def bind_action(
        self,
        *,
        principal: str,
        session: str,
        tool: str,
        resource: str,
        definition: dict[str, object],
    ) -> dict[str, str]:
        """Build the action claims for DUSK's existing signed permit verifier."""
        if not principal or not session or tool != self.tool or resource != self.resource:
            raise PermitBindingError("MCP request outside approved scope")
        self.verify_definition(definition)
        return {
            "type": "mcp.read",
            "principal": principal,
            "session": session,
            "server": self.endpoint,
            "tool": self.tool,
            "resource": self.resource,
            "definition_digest": self.definition_digest,
        }

    def verify_definition(self, definition: dict[str, object]) -> None:
        if definition.get("name") != self.tool or not hmac.compare_digest(
            self.definition_digest, tool_definition_digest(definition)
        ):
            raise PermitBindingError("MCP tool definition requires operator review")
