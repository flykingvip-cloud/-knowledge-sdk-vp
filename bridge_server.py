#!/usr/bin/env python3
"""Dependency-free stdlib HTTP bridge for knowledge-sdk.

Runs the real LocalKnowledgeClient + SQLiteStore + HMAC auth + Workbench config
and demo signer without requiring FastAPI or uvicorn.
"""
from __future__ import annotations

import base64
import inspect
import json
import os
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import knowledge_sdk
from knowledge_sdk import Actor, LocalKnowledgeClient, SQLiteStore
from knowledge_sdk.client.http_client import OPERATIONS
from knowledge_sdk.contracts.models import DocumentACL, decode, encode
from knowledge_sdk.contracts.policy import AgentIdentity, Purpose
from knowledge_sdk.exceptions import (
    ConflictError,
    KnowledgeSDKError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from knowledge_sdk.server.auth import (
    InMemoryReplayStore,
    _decode_object,
    extension_claims,
    signed_headers,
    verify_headers,
)
from knowledge_sdk.ui.demo import seed_demo

MAX_BODY_BYTES = 48 * 1024 * 1024

ROUTE_TO_OPERATION: dict[tuple[str, str], str] = {
    (verb.upper(), path): name for name, (verb, path) in OPERATIONS.items()
}
ROUTE_TO_OPERATION[("POST", "/v1/outbox/drain")] = "drain_outbox"
ALLOWED_DEMO_ROUTES: set[tuple[str, str]] = {
    (verb.upper(), path) for verb, path in OPERATIONS.values()
}

DOC_VERSION_RE = re.compile(r"^/v1/documents/([^/]+)/versions/(\d+)$")
DOC_ACTION_RE = re.compile(r"^/v1/documents/([^/]+)/(archive|restore|acl)$")


def status_for_error(exc: KnowledgeSDKError) -> int:
    if isinstance(exc, PermissionDeniedError):
        return 403
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, ConflictError):
        return 409
    return 400


def create_bridge_state():
    db_path = os.environ.get("KNOWLEDGE_DB_PATH", "/tmp/knowledge_sdk_demo.db")
    auth_secret = os.environ.get("KNOWLEDGE_AUTH_SECRET", "")
    if len(auth_secret) < 32:
        auth_secret = secrets.token_hex(32)
    store = SQLiteStore(db_path)
    client = LocalKnowledgeClient(store)
    seed_demo(client)
    replay_store = InMemoryReplayStore()
    return client, auth_secret, replay_store


def make_handler(client: LocalKnowledgeClient, auth_secret: str, replay_store: InMemoryReplayStore):
    class KnowledgeBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            # Keep stdout clean for the READY <port> handshake; log errors to stderr if needed.
            pass

        def _send_json(self, status: int, payload, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Pragma", "no-cache")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> bytes | None:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return b""
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(400, {"error": "ValidationError", "message": "Invalid Content-Length"})
                return None
            if length < 0 or length > MAX_BODY_BYTES:
                self._send_json(413, {"error": "ValidationError", "message": "Request too large"})
                return None
            return self.rfile.read(length) if length else b""

        def _headers_dict(self) -> dict[str, str]:
            return {k.lower(): v for k, v in self.headers.items()}

        def _authenticate(self, method: str, target: str, body: bytes):
            headers = self._headers_dict()
            try:
                encoded_agent = headers.get("x-kb-agent")
                typed_agent = (
                    AgentIdentity.from_dict(_decode_object(encoded_agent, 8192))
                    if encoded_agent is not None
                    else None
                )
                actor = verify_headers(
                    headers,
                    auth_secret,
                    method,
                    target,
                    body,
                    dev_insecure=False,
                    replay_store=replay_store,
                )
                client._check_principal(actor)
                _, purpose = extension_claims(headers, actor)
                return actor, typed_agent, Purpose(purpose), headers
            except (ValidationError, PermissionDeniedError, ValueError, TypeError, UnicodeError):
                return None

        def _handle_request(self, method: str) -> None:
            target = self.path
            parsed = urlsplit(target)
            path = parsed.path

            if method == "GET" and path in ("/v1/health", "/v1/ready"):
                self._send_json(200, client.health())
                return

            if method == "GET" and path == "/ui/config":
                self._send_json(
                    200,
                    {
                        "demo_enabled": True,
                        "operations": OPERATIONS,
                        "vector_available": getattr(client, "vector_index", None) is not None,
                        "auth": "hmac-gateway",
                        "version": knowledge_sdk.__version__,
                        "ui_base": "/ui",
                        "api_base": "",
                        "signature_base": "",
                    },
                )
                return

            body = self._read_body()
            if body is None:
                return

            if method == "POST" and path == "/ui/demo/sign":
                headers = self._headers_dict()
                if headers.get("x-kb-demo") != "1":
                    self._send_json(403, {"error": "PermissionDeniedError", "message": "Missing demo header"})
                    return
                try:
                    data = json.loads(body.decode("utf-8"))
                    actor = Actor(**data["actor"])
                    req_method = str(data["method"]).upper()
                    req_target = data["target"]
                    req_payload = data.get("body", "")
                    if not isinstance(req_target, str) or not isinstance(req_payload, str):
                        raise ValueError("Invalid target or body")
                    req_url = urlsplit(req_target)
                    if (
                        req_url.scheme
                        or req_url.netloc
                        or req_url.fragment
                        or (req_method, req_url.path) not in ALLOWED_DEMO_ROUTES
                        or (req_method == "GET" and req_payload)
                    ):
                        raise ValueError("Route not allowed")
                    sig_headers = signed_headers(
                        actor,
                        auth_secret,
                        req_method,
                        req_target,
                        req_payload.encode("utf-8"),
                    )
                    self._send_json(200, {"headers": sig_headers})
                except (KeyError, TypeError, ValueError, ValidationError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": "ValidationError", "message": f"Invalid demo signing request: {exc}"})
                return

            auth_result = self._authenticate(method, target, body)
            if auth_result is None:
                self._send_json(
                    401,
                    {"error": "PermissionDeniedError", "message": "Invalid request authentication"},
                )
                return
            actor, agent, purpose, headers = auth_result

            try:
                operation = ROUTE_TO_OPERATION.get((method, path))
                if operation is not None:
                    if method == "GET":
                        qs = parse_qs(parsed.query, keep_blank_values=True)
                        raw_params = qs.get("params", ["{}"])[0]
                        params = decode(json.loads(raw_params))
                    else:
                        envelope = json.loads(body.decode("utf-8")) if body else {}
                        if not isinstance(envelope, dict):
                            raise ValidationError("Expected request object")
                        params = decode(envelope.get("params", {}))

                    if not isinstance(params, dict) or (
                        set(params) & {"actor", "self", "agent", "purpose", "policy_context"}
                    ):
                        raise ValidationError("Invalid parameters")
                    if operation in ("search", "create_context_snapshot") and (
                        set(params) & {"reranker", "calibrator", "reranker_registry", "calibrator_registry"}
                    ):
                        raise ValidationError("HTTP strategies must use registered names")
                    if operation == "export_evidence_pack" and params.get("output_path") is not None:
                        raise ValidationError("Remote output_path is forbidden")
                    if operation == "ingest" and "content_b64" in params:
                        params["content"] = base64.b64decode(params.pop("content_b64"), validate=True)
                    if operation == "ask":
                        if "generator" in params:
                            raise ValidationError("Generators must be configured server-side")
                        params["generator"] = None

                    fn = getattr(client, operation)
                    sig = inspect.signature(fn)
                    if "agent" in sig.parameters:
                        params["agent"] = agent
                    if "purpose" in sig.parameters and (operation != "ask" or "x-kb-purpose" in headers):
                        is_pack_op = operation in (
                            "create_evidence_pack",
                            "get_evidence_pack",
                            "list_evidence_packs",
                            "verify_evidence_pack",
                            "export_evidence_pack",
                        )
                        params["purpose"] = (
                            Purpose.EXPORT if (is_pack_op and "x-kb-purpose" not in headers) else purpose
                        )
                    try:
                        sig.bind(actor=actor, **params)
                    except TypeError as exc:
                        raise ValidationError("Invalid request parameters") from exc

                    result = fn(actor=actor, **params)
                    self._send_json(200, encode(result))
                    return

                # Resource-oriented aliases matching server/app.py
                if method == "GET":
                    match = DOC_VERSION_RE.match(path)
                    if match:
                        doc_id, version = match.group(1), int(match.group(2))
                        result = client.get_document(actor, doc_id, version, agent=agent, purpose=purpose)
                        self._send_json(200, encode(result))
                        return
                elif method == "POST":
                    match = DOC_ACTION_RE.match(path)
                    if match:
                        doc_id, action = match.group(1), match.group(2)
                        if action == "archive":
                            result = client.archive(actor, doc_id, agent=agent, purpose=purpose)
                            self._send_json(200, encode(result))
                            return
                        if action == "restore":
                            result = client.restore(actor, doc_id, agent=agent, purpose=purpose)
                            self._send_json(200, encode(result))
                            return
                        if action == "acl":
                            payload_obj = json.loads(body.decode("utf-8")) if body else {}
                            if not isinstance(payload_obj, dict) or (
                                set(payload_obj) & {"actor", "self", "agent", "purpose", "policy_context"}
                            ):
                                raise ValidationError("Invalid parameters")
                            value = decode(payload_obj.get("acl", payload_obj))
                            if isinstance(value, dict):
                                value = DocumentACL(**value)
                            result = client.set_document_acl(actor, doc_id, value, agent=agent, purpose=purpose)
                            self._send_json(200, encode(result))
                            return

                self._send_json(404, {"error": "NotFoundError", "message": "Not found"})
            except KnowledgeSDKError as exc:
                self._send_json(status_for_error(exc), {"error": type(exc).__name__, "message": str(exc)})
            except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": "ValidationError", "message": f"Invalid request: {exc}"})
            except Exception as exc:
                sys.stderr.write(f"[knowledge-bridge] unexpected error on {method} {path}: {exc}\n")
                sys.stderr.flush()
                self._send_json(500, {"error": "InternalError", "message": "Internal server error"})

        def do_GET(self) -> None:
            self._handle_request("GET")

        def do_POST(self) -> None:
            self._handle_request("POST")

        def do_PUT(self) -> None:
            self._handle_request("PUT")

        def do_DELETE(self) -> None:
            self._handle_request("DELETE")

    return KnowledgeBridgeHandler


def main() -> None:
    port = int(os.environ.get("KNOWLEDGE_BRIDGE_PORT", "0"))
    client, auth_secret, replay_store = create_bridge_state()
    handler = make_handler(client, auth_secret, replay_store)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual_port = server.server_address[1]
    print(f"READY {actual_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        client.store.close()


if __name__ == "__main__":
    main()
