"""Verify the pilot over a private loopback TLS connection."""

import asyncio
import json
import ssl
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from threading import Thread

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from mcp import types

from dusk.mcp_policy import ReadOnlyToolPolicy, tool_definition_digest
from dusk.mcp_remote import RemoteMCPRead


def test_remote_read_requires_trusted_tls_and_provider_credential(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    host = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "owned MCP fixture")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(host)
        .issuer_name(host)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=5))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]), False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "fixture-cert.pem"
    key_path = tmp_path / "fixture-key.pem"
    cert_path.write_bytes(cert.public_bytes(Encoding.PEM))
    key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert_path, key_path)

    definition = {
        "name": "read_record",
        "inputSchema": {
            "type": "object",
            "properties": {"resource": {"type": "string"}},
            "required": ["resource"],
        },
    }
    approved = types.Tool.model_validate(definition).model_dump(mode="json", by_alias=True)
    arrivals = []

    class OwnedFixture(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer fixture-synthetic-read":
                self.send_error(401)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                result = {
                    "protocolVersion": request["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "owned-fixture", "version": "1.0"},
                }
            elif method == "tools/list":
                result = {"tools": [definition]}
            elif method == "tools/call" and request["params"] == {
                "name": "read_record",
                "arguments": {"resource": "synthetic"},
            }:
                arrivals.append("synthetic")
                result = {"content": [{"type": "text", "text": "synthetic fixture"}]}
            else:
                self.send_error(403)
                return
            body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), OwnedFixture) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            policy = ReadOnlyToolPolicy(
                f"https://127.0.0.1:{server.server_port}/mcp",
                "read_record",
                "synthetic",
                tool_definition_digest(approved),
            )
            with pytest.raises(ExceptionGroup) as rejected_tls:
                asyncio.run(
                    RemoteMCPRead(policy, "fixture-synthetic-read")("read_record", "synthetic")
                )
            assert rejected_tls.value.subgroup(httpx2.ConnectError)
            assert arrivals == []
            client_type = httpx2.AsyncClient
            trust = ssl.create_default_context(cafile=str(cert_path))
            trust.minimum_version = ssl.TLSVersion.TLSv1_2
            monkeypatch.setattr(httpx2, "AsyncClient", lambda **kw: client_type(verify=trust, **kw))
            assert asyncio.run(
                RemoteMCPRead(policy, "fixture-synthetic-read")("read_record", "synthetic")
            )
            with pytest.raises(ExceptionGroup):
                asyncio.run(RemoteMCPRead(policy, "wrong-credential")("read_record", "synthetic"))
            assert arrivals == ["synthetic"]
        finally:
            server.shutdown()
            thread.join(timeout=5)
