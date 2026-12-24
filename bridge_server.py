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
from knowledge_sdk.ui.ekf_demo import EKFWorkbenchController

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
ADMIN_SPACE_ACL_RE = re.compile(r"^/v2/admin/spaces/([^/]+)/acl$")
ADMIN_ASSET_CONTENT_RE = re.compile(r"^/v2/admin/assets/([^/]+)/content$")
ADMIN_BATCH_RETRY_RE = re.compile(r"^/v2/admin/ingest/batches/([^/]+)/retry$")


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
    sidecar_db_path = os.environ.get("KNOWLEDGE_SIDECAR_DB_PATH", "/tmp/knowledge_sdk_ekf_sidecar_demo.db")
    auth_secret = os.environ.get("KNOWLEDGE_AUTH_SECRET", "")
    if len(auth_secret) < 32:
        auth_secret = secrets.token_hex(32)
    connector_secret = os.environ.get("KNOWLEDGE_CONNECTOR_WEBHOOK_SECRET", "")
    if len(connector_secret) < 16:
        connector_secret = auth_secret
    bridge_secret = os.environ.get("KNOWLEDGE_BRIDGE_WEBHOOK_SECRET", "")
    if len(bridge_secret) < 16:
        bridge_secret = auth_secret
    store = SQLiteStore(db_path)
    client = LocalKnowledgeClient(store)
    seed_demo(client)
    ekf_controller = EKFWorkbenchController(client, sidecar_db_path)
    ekf_controller._connector_webhook_secret = connector_secret
    ekf_controller._bridge_webhook_secret = bridge_secret
    replay_store = InMemoryReplayStore()
    return client, auth_secret, replay_store, ekf_controller


def make_handler(
    client: LocalKnowledgeClient,
    auth_secret: str,
    replay_store: InMemoryReplayStore,
    ekf_controller: EKFWorkbenchController | None = None,
):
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
                        "ekf_enabled": ekf_controller is not None,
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

            if path.startswith("/ui/ekf/"):
                if ekf_controller is None:
                    self._send_json(404, {"error": "NotFoundError", "message": "EKF demo unavailable"})
                    return
                headers = self._headers_dict()
                if headers.get("x-kb-demo") != "1":
                    self._send_json(403, {"error": "PermissionDeniedError", "message": "Missing demo header"})
                    return
                try:
                    payload = json.loads(body.decode("utf-8")) if body else {}
                    if not isinstance(payload, dict):
                        raise ValidationError("Expected JSON object payload")
                    actor_payload = payload.get("actor")
                    if method == "POST" and path == "/ui/ekf/overview":
                        self._send_json(200, ekf_controller.get_overview_summary(actor_payload))
                        return
                    if method == "POST" and path == "/ui/ekf/core-doc-sync":
                        self._send_json(
                            200,
                            ekf_controller.sync_core_document(
                                actor_payload,
                                doc_id=str(payload.get("doc_id") or ""),
                                title=str(payload.get("title") or ""),
                                access_level=str(payload.get("access_level") or "org_public"),
                                version=int(payload.get("version") or 1),
                                excerpt=str(payload.get("excerpt") or ""),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/semantics":
                        self._send_json(200, ekf_controller.get_semantics_view(actor_payload))
                        return
                    if method == "POST" and path == "/ui/ekf/mappings/transition":
                        self._send_json(
                            200,
                            ekf_controller.transition_mapping(
                                actor_payload,
                                str(payload.get("mapping_id") or ""),
                                str(payload.get("new_state") or "approved"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/packs/action":
                        self._send_json(
                            200,
                            ekf_controller.domain_pack_action(
                                actor_payload,
                                str(payload.get("action") or ""),
                                str(payload.get("pack_id") or ""),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/resources":
                        self._send_json(
                            200,
                            ekf_controller.discover_and_graph(
                                actor_payload,
                                query=str(payload.get("query") or "ABC"),
                                view_mode=str(payload.get("view_mode") or "agent"),
                                seed_resource_id=str(payload.get("seed_resource_id") or "c360_customer_abc"),
                                max_hops=int(payload.get("max_hops") or 2),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/revoke":
                        self._send_json(
                            200,
                            ekf_controller.trigger_revocation_cascade(
                                actor_payload,
                                account_binding_ref=str(payload.get("account_binding_ref") or "acct_bind_erp_abc"),
                                reason=str(payload.get("reason") or "OPENBOT_ACCOUNT_BINDING_REVOKED"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/reset":
                        self._send_json(200, ekf_controller.reset_demo())
                        return
                    if method == "POST" and path == "/ui/ekf/ikc":
                        self._send_json(200, ekf_controller.get_ikc_view(actor_payload))
                        return
                    if method == "POST" and path == "/ui/ekf/ikc/publish":
                        self._send_json(
                            200,
                            ekf_controller.publish_gate_action(
                                actor_payload,
                                target_kind=str(payload.get("target_kind") or "publication"),
                                target_id=str(payload.get("target_id") or ""),
                                reason=str(payload.get("reason") or "Human reviewer confirmed"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/ikc/submit-sample":
                        self._send_json(
                            200,
                            ekf_controller.submit_sample_ikc_job(
                                actor_payload,
                                sample_kind=str(payload.get("sample_kind") or "collaboration"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/connectors/presets":
                        self._send_json(200, ekf_controller.get_connector_presets(actor_payload))
                        return
                    if method == "POST" and path == "/ui/ekf/connectors/test":
                        self._send_json(
                            200,
                            ekf_controller.test_connector_webhook(
                                actor_payload,
                                raw_event=payload.get("raw_event", {}),
                                signature_mode=str(payload.get("signature_mode") or "valid"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/governance":
                        self._send_json(200, ekf_controller.get_governance_view(actor_payload))
                        return
                    if method == "POST" and path == "/ui/ekf/evidence/verify":
                        self._send_json(
                            200,
                            ekf_controller.verify_joint_pack_live(
                                actor_payload,
                                pack_id=str(payload.get("pack_id") or "pack_c360_abc_q3"),
                                openbot_mode=str(payload.get("openbot_mode") or "active"),
                            ),
                        )
                        return
                    # View 09 Enterprise Knowledge Management Center demo routes (backed by real EnterpriseAdminCenterService)
                    if method == "POST" and path == "/ui/ekf/admin/dashboard":
                        self._send_json(
                            200,
                            ekf_controller.get_admin_dashboard(
                                actor_payload,
                                window_days=int(payload.get("window_days") or 30),
                                privilege_override=payload.get("privilege_override"),
                                embed_mode=bool(payload.get("embed_mode", False)),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/space/acl":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.update_space_acl(
                                prn,
                                str(payload.get("space_id") or ""),
                                proposed_acl=payload.get("proposed_acl") or {},
                                elevation_approval_ref=payload.get("elevation_approval_ref"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/asset/content":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.get_asset_content(
                                prn,
                                str(payload.get("asset_id") or ""),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/asset/decide":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.decide_asset_publication(
                                prn,
                                asset_id=str(payload.get("asset_id") or ""),
                                action=str(payload.get("action") or "approve_publish"),
                                reason=str(payload.get("reason") or ""),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/asset/rollback":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.diff_and_rollback_asset(
                                prn,
                                asset_id=str(payload.get("asset_id") or ""),
                                target_version=payload.get("target_version"),
                                execute_rollback=bool(payload.get("execute_rollback", False)),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/batch/submit":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.submit_batch_ingest(
                                prn,
                                space_id=str(payload.get("space_id") or "spc_team_customer360"),
                                idempotency_key=str(payload.get("idempotency_key") or ""),
                                files=payload.get("files") or [],
                                submitter_kind=str(payload.get("submitter_kind") or "human"),
                                requested_publication_state=str(payload.get("requested_publication_state") or "draft"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/batch/retry":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.retry_batch_file(
                                prn,
                                batch_id=str(payload.get("batch_id") or ""),
                                file_id=str(payload.get("file_id") or ""),
                                patched_content=payload.get("patched_content"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/feedback":
                        prn = ekf_controller.actor_to_admin_principal(actor_payload)
                        self._send_json(
                            200,
                            ekf_controller.admin_center.record_learning_feedback(
                                prn,
                                asset_id=str(payload.get("asset_id") or "ast_sop_credit_2026"),
                                outcome=str(payload.get("outcome") or "adopted"),
                                task_id=payload.get("task_id"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/handover":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.offboard_principal_handover(
                                prn,
                                departing_principal_id=str(payload.get("departing_principal_id") or ""),
                                target_principal_id=str(payload.get("target_principal_id") or ""),
                                revoke_access=bool(payload.get("revoke_access", True)),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/migration":
                        prn = ekf_controller.actor_to_admin_principal(
                            actor_payload,
                            privilege_override=payload.get("privilege_override"),
                        )
                        self._send_json(
                            200,
                            ekf_controller.admin_center.preview_or_execute_space_migration(
                                prn,
                                asset_id=str(payload.get("asset_id") or ""),
                                target_space_id=str(payload.get("target_space_id") or ""),
                                execute=bool(payload.get("execute", False)),
                                elevation_approval_ref=payload.get("elevation_approval_ref"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/ui/ekf/admin/bridge/fault":
                        self._send_json(
                            200,
                            ekf_controller.run_bridge_fault_scenario(
                                actor_payload,
                                scenario=str(payload.get("scenario") or "valid_tombstone_barrier"),
                            ),
                        )
                        return
                    self._send_json(404, {"error": "NotFoundError", "message": "Unknown EKF endpoint"})
                except KnowledgeSDKError as exc:
                    self._send_json(status_for_error(exc), {"error": type(exc).__name__, "message": str(exc)})
                except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": "ValidationError", "message": f"Invalid EKF request: {exc}"})
                return

            # Standard authenticated external collaboration & meeting connector webhook (HMAC-SHA256 + replay protected)
            if method == "POST" and path == "/v1/connectors/collaboration/webhook":
                if ekf_controller is None:
                    self._send_json(404, {"error": "NotFoundError", "message": "Connector intake unavailable"})
                    return
                headers = self._headers_dict()
                webhook_secret = getattr(ekf_controller, "_connector_webhook_secret", auth_secret)
                try:
                    receipt = ekf_controller.connectors.handle_webhook(
                        raw_body=body,
                        headers=headers,
                        webhook_secret=webhook_secret,
                        replay_store=replay_store,
                    )
                    self._send_json(200, receipt.to_dict())
                except KnowledgeSDKError as exc:
                    self._send_json(status_for_error(exc), {"error": type(exc).__name__, "message": str(exc)})
                except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": "ValidationError", "message": f"Invalid connector webhook: {exc}"})
                return

            # M3/M4 EDEI Bridge Tombstone webhook (HMAC-SHA256 + replay + tenant check + logical barrier)
            if method == "POST" and path == "/v2/bridge:tombstone":
                if ekf_controller is None:
                    self._send_json(404, {"error": "NotFoundError", "message": "Bridge adapter unavailable"})
                    return
                headers = self._headers_dict()
                bridge_secret = getattr(ekf_controller, "_bridge_webhook_secret", auth_secret)
                try:
                    receipt = ekf_controller.admin_center.bridge.handle_tombstone_webhook(
                        raw_body=body,
                        headers=headers,
                        bridge_secret=bridge_secret,
                        replay_store=replay_store,
                    )
                    self._send_json(200, receipt)
                except KnowledgeSDKError as exc:
                    self._send_json(status_for_error(exc), {"error": type(exc).__name__, "message": str(exc)})
                except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": "ValidationError", "message": f"Invalid bridge tombstone: {exc}"})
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

                # Authenticated M1/M2/M3 Enterprise Admin Center & Learning Feedback HTTP API (/v2/admin/* & /v2/learning:feedback)
                if ekf_controller is not None and (path.startswith("/v2/admin/") or path == "/v2/learning:feedback"):
                    actor_dict = {
                        "org_id": actor.org_id,
                        "user_id": actor.user_id,
                        "org_roles": list(actor.org_roles),
                        "roles": list(actor.roles),
                        "department_ids": list(actor.department_ids),
                        "clearance_level": actor.clearance_level,
                    }
                    prn = ekf_controller.actor_to_admin_principal(actor_dict)
                    qs = parse_qs(parsed.query, keep_blank_values=True)
                    body_obj = json.loads(body.decode("utf-8")) if body else {}
                    if body and not isinstance(body_obj, dict):
                        raise ValidationError("Expected JSON object body")

                    if method == "GET" and path == "/v2/admin/overview":
                        self._send_json(200, ekf_controller.admin_center.get_overview(prn))
                        return
                    if method == "GET" and path == "/v2/admin/spaces":
                        self._send_json(200, {"spaces": ekf_controller.admin_center.list_spaces(prn)})
                        return
                    if method == "POST" and path == "/v2/admin/spaces":
                        self._send_json(
                            200,
                            ekf_controller.admin_center.create_space(
                                prn,
                                name=str(body_obj.get("name") or ""),
                                space_type=str(body_obj.get("space_type") or "team"),
                                steward_principal_ids=body_obj.get("steward_principal_ids") or [prn.principal_id],
                                owner_department_id=body_obj.get("owner_department_id"),
                                access_level=str(body_obj.get("access_level") or "department"),
                                usage_purposes=body_obj.get("usage_purposes"),
                                quota_bytes=int(body_obj.get("quota_bytes") or 20 * 1024 * 1024),
                            ),
                        )
                        return
                    if method == "PUT":
                        m = ADMIN_SPACE_ACL_RE.match(path)
                        if m:
                            self._send_json(
                                200,
                                ekf_controller.admin_center.update_space_acl(
                                    prn,
                                    m.group(1),
                                    proposed_acl=body_obj.get("acl") or body_obj,
                                    elevation_approval_ref=body_obj.get("elevation_approval_ref"),
                                    expected_policy_generation=body_obj.get("expected_policy_generation"),
                                ),
                            )
                            return
                    if method == "GET" and path == "/v2/admin/assets":
                        self._send_json(
                            200,
                            {
                                "assets": ekf_controller.admin_center.list_assets(
                                    prn,
                                    space_id=(qs.get("space_id") or [None])[0],
                                    publication_state=(qs.get("publication_state") or [None])[0],
                                    freshness_state=(qs.get("freshness_state") or [None])[0],
                                )
                            },
                        )
                        return
                    if method == "GET":
                        m = ADMIN_ASSET_CONTENT_RE.match(path)
                        if m:
                            self._send_json(200, ekf_controller.admin_center.get_asset_content(prn, m.group(1)))
                            return
                    if method == "POST" and path == "/v2/admin/ingest/batches":
                        idem = headers.get("idempotency-key") or str(body_obj.get("idempotency_key") or "")
                        self._send_json(
                            200,
                            ekf_controller.admin_center.submit_batch_ingest(
                                prn,
                                space_id=str(body_obj.get("space_id") or "spc_team_customer360"),
                                idempotency_key=idem,
                                files=body_obj.get("files") or [],
                                submitter_kind=str(body_obj.get("submitter_kind") or "human"),
                                requested_publication_state=str(body_obj.get("requested_publication_state") or "draft"),
                            ),
                        )
                        return
                    if method == "POST":
                        m = ADMIN_BATCH_RETRY_RE.match(path)
                        if m:
                            self._send_json(
                                200,
                                ekf_controller.admin_center.retry_batch_file(
                                    prn,
                                    batch_id=m.group(1),
                                    file_id=str(body_obj.get("file_id") or ""),
                                    patched_content=body_obj.get("patched_content"),
                                ),
                            )
                            return
                    if method == "GET" and path == "/v2/admin/capacity":
                        self._send_json(200, ekf_controller.admin_center.get_capacity(prn))
                        return
                    if method == "GET" and path == "/v2/admin/metrics/growth":
                        days = int((qs.get("days") or ["30"])[0])
                        self._send_json(200, ekf_controller.admin_center.get_growth_metrics(prn, window_days=days))
                        return
                    if method == "GET" and path == "/v2/admin/audit/logs":
                        self._send_json(200, {"audit_logs": ekf_controller.admin_center.list_audit_logs(prn)})
                        return
                    if method == "GET" and path == "/v2/admin/bridge/memory-guard":
                        aid = str((qs.get("asset_id") or [""])[0])
                        self._send_json(200, ekf_controller.admin_center.bridge.check_memory_writeback_allowed(prn.tenant_id, aid))
                        return
                    if method == "POST" and path == "/v2/admin/governance/handover":
                        self._send_json(
                            200,
                            ekf_controller.admin_center.offboard_principal_handover(
                                prn,
                                departing_principal_id=str(body_obj.get("departing_principal_id") or ""),
                                target_principal_id=str(body_obj.get("target_principal_id") or ""),
                                revoke_access=bool(body_obj.get("revoke_access", True)),
                            ),
                        )
                        return
                    if method == "POST" and path == "/v2/admin/governance/migration":
                        self._send_json(
                            200,
                            ekf_controller.admin_center.preview_or_execute_space_migration(
                                prn,
                                asset_id=str(body_obj.get("asset_id") or ""),
                                target_space_id=str(body_obj.get("target_space_id") or ""),
                                execute=bool(body_obj.get("execute", False)),
                                elevation_approval_ref=body_obj.get("elevation_approval_ref"),
                            ),
                        )
                        return
                    if method == "POST" and path == "/v2/learning:feedback":
                        self._send_json(
                            200,
                            ekf_controller.admin_center.record_learning_feedback(
                                prn,
                                asset_id=str(body_obj.get("asset_id") or ""),
                                outcome=str(body_obj.get("outcome") or "adopted"),
                                task_id=body_obj.get("task_id"),
                            ),
                        )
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
    client, auth_secret, replay_store, ekf_controller = create_bridge_state()
    handler = make_handler(client, auth_secret, replay_store, ekf_controller)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual_port = server.server_address[1]
    print(f"READY {actual_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        ekf_controller.close()
        client.store.close()


if __name__ == "__main__":
    main()
