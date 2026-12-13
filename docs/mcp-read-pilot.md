# Operate the DUSK MCP read pilot

Use an operator-owned configuration file with these fields:

- `identity` with `tenant`, `agent`, `principal` and `session` assigned by the trusted host.
- `policy` with `endpoint`, `tool`, `resource` and `definition_digest`. The endpoint is the approved HTTPS MCP URL. The tool must accept a single `resource` string argument.
- `tool_definition` with the approved MCP Tool object, serialized using the SDK's JSON mode and protocol field aliases. Compute `definition_digest` with `dusk.mcp_policy.tool_definition_digest`.
- `verification_key` with the path to an Ed25519 public key in PEM format.
- `audit_database` with the path to the SQLite file shared by pilot processes on the same host. Restrict file and directory access to trusted operators and the service account.

The trusted issuer uses `ReadOnlyToolPolicy.bind_action` and `dusk.permits.issue_permit` with policy version `mcp-read-v1` and the identity from the configuration. Serialize the permit unsigned payload together with its signature. Use a fresh short-lived permit for each intended read. Keep the signing key and permit issuing process outside the agent.

Set `DUSK_MCP_PROVIDER_TOKEN` through the host's secure environment. The provider must enforce read-only access to the approved synthetic resource. Keep both the provider credential and direct connector access outside the agent. Run:

```sh
dusk mcp-read --config pilot.json --permit permit.json
```

The command emits only a receipt ID and outcome. The SQLite receipt table records admission before the approved tool can run. A failed or uncertain outcome does not make a consumed permit reusable. Operators can revoke future reads through `MCPReadGateway.revoke()` for the affected identity. A call already admitted can finish. Each tenant has one in-flight read in this pilot. The gateway bounds the dispatch to ten seconds and uses a thirty-second lease to recover from a dead process. A dispatch timeout produces an uncertain outcome and the permit remains consumed.

The HTTP adapter checks the tool definition again before calling it. The local HTTP fixture exercises the SDK protocol without a hosted provider. Before using a live pilot, verify the provider's read-only credential, HTTPS endpoint and host egress policy separately.
