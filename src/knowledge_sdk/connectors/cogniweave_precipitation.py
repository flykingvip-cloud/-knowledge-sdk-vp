from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

PRECIPITATION_EVENT_TYPE = "memory.knowledge.precipitation.ready"
DEFAULT_POLL_LIMIT = 50
MIN_POLL_INTERVAL_MS = 60_000


def _deterministic_doc_id(tenant_id: str, workspace_id: str, external_id: str) -> str:
    raw = f"{tenant_id}\n{workspace_id}\n{external_id}".encode("utf-8")
    return f"cw_{hashlib.sha256(raw).hexdigest()[:24]}"


def _format_precipitation_content(event: Dict[str, Any], external_id: str) -> str:
    payload = event.get("payload") or {}
    scope = payload.get("scope") or {}
    statement = str(payload.get("statement") or "").strip()
    atom_type = str(payload.get("atomType") or "knowledge")
    claim_type = str(payload.get("claimType") or "semantic")
    confidence = payload.get("confidence")
    tags = payload.get("contextTags") or []
    evidence_refs = payload.get("evidenceRefs") or []
    lines = [
        f"# {statement[:120] if statement else external_id}",
        "",
        statement,
        "",
        "## Provenance",
        f"- externalId: `{external_id}`",
        f"- atomType: `{atom_type}`",
        f"- claimType: `{claim_type}`",
        f"- confidence: `{confidence}`",
        f"- scope: `{scope.get('workspaceId', '')}/{scope.get('projectId', '')}/{scope.get('agentId', '')}`",
    ]
    if tags:
        lines.append(f"- contextTags: {', '.join(str(t) for t in tags)}")
    if evidence_refs:
        lines.append(f"- evidenceRefs: {', '.join(str(e) for e in evidence_refs)}")
    return "\n".join(lines).strip() + "\n"


@dataclass
class PollResult:
    pulled: int = 0
    ingested: int = 0
    acked: int = 0
    failed: int = 0
    skipped_busy: bool = False


class CogniWeavePrecipitationConsumer:
    """Lightweight, fail-safe Outbox poller for CogniWeave -> Knowledge SDK precipitation (D-009)."""

    def __init__(
        self,
        *,
        base_url: str,
        service_token: str,
        tenant_id: str,
        workspace_id: str,
        client: Any = None,
        actor: Any = None,
        kb_id: Optional[str] = None,
        ingest_fn: Optional[Callable[[Dict[str, Any], str, str], str]] = None,
        batch_limit: int = DEFAULT_POLL_LIMIT,
        poll_interval_ms: Optional[int] = None,
        timeout_s: float = 15.0,
        allow_fast_poll_for_test: bool = False,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("base_url is required")
        if not service_token or not service_token.strip():
            raise ValueError("service_token is required")
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id is required")
        if not workspace_id or not workspace_id.strip():
            raise ValueError("workspace_id is required")
        if ingest_fn is None and (client is None or actor is None or not kb_id):
            raise ValueError("Provide either ingest_fn or (client, actor, kb_id)")

        self.base_url = base_url.rstrip("/")
        self.service_token = service_token.strip()
        self.tenant_id = tenant_id.strip()
        self.workspace_id = workspace_id.strip()
        self.client = client
        self.actor = actor
        self.kb_id = kb_id
        self.ingest_fn = ingest_fn
        self.batch_limit = max(1, min(int(batch_limit), 200))
        self.timeout_s = float(timeout_s)

        if poll_interval_ms is None:
            env_val = os.environ.get("KNOWLEDGE_PRECIPITATION_POLL_MS", "").strip()
            poll_interval_ms = int(env_val) if env_val else 0
        if poll_interval_ms > 0 and not allow_fast_poll_for_test:
            poll_interval_ms = max(MIN_POLL_INTERVAL_MS, poll_interval_ms)
        self.poll_interval_ms = max(0, int(poll_interval_ms))

        self._poll_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _headers(self) -> Dict[str, str]:
        return {
            "authorization": f"Bearer {self.service_token}",
            "x-cogniweave-tenant-id": self.tenant_id,
            "x-cogniweave-workspace-id": self.workspace_id,
            "content-type": "application/json",
        }

    def _request_json(
        self, method: str, path: str, body: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=self._headers(),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"CogniWeave HTTP {method} {path} failed ({exc.code}): {err_body}"
            ) from exc

    def _default_ingest(self, event: Dict[str, Any], external_id: str, doc_id: str) -> str:
        payload = event.get("payload") or {}
        scope = payload.get("scope") or {}
        statement = str(payload.get("statement") or "").strip()
        content = _format_precipitation_content(event, external_id)
        metadata = {
            "external_id": external_id,
            "source": "cogniweave",
            "event_id": event.get("eventId"),
            "atom_id": payload.get("atomId"),
            "atom_type": payload.get("atomType"),
            "claim_type": payload.get("claimType"),
            "confidence": payload.get("confidence"),
            "context_tags": list(payload.get("contextTags") or []),
            "evidence_refs": list(payload.get("evidenceRefs") or []),
            "retention_class": payload.get("retentionClass"),
            "resource_id": event.get("resourceId"),
            "aggregate_version": event.get("aggregateVersion"),
            "occurred_at": event.get("occurredAt"),
            "cogniweave_scope": scope,
            "cogniweave_tenant_id": event.get("tenantId") or self.tenant_id,
        }
        title = statement[:80] if statement else external_id
        version = self.client.ingest(
            self.actor,
            self.kb_id,
            content,
            filename=f"{doc_id}.md",
            title=title,
            doc_id=doc_id,
            metadata=metadata,
        )
        return str(getattr(version, "doc_id", doc_id))

    def poll_once(self) -> PollResult:
        if not self._poll_lock.acquire(blocking=False):
            return PollResult(skipped_busy=True)
        try:
            query = urllib.parse.urlencode(
                {"eventType": PRECIPITATION_EVENT_TYPE, "limit": str(self.batch_limit)}
            )
            res = self._request_json("GET", f"/v1/memory-resources/outbox/events?{query}")
            events: List[Dict[str, Any]] = list(res.get("events") or [])
            result = PollResult(pulled=len(events))
            if not events:
                return result

            acked_ids: List[str] = []
            refs_by_event_id: Dict[str, str] = {}

            for event in events:
                event_id = str(event.get("eventId") or "").strip()
                payload = event.get("payload") or {}
                atom_id = str(payload.get("atomId") or "").strip()
                if not event_id or not atom_id:
                    result.failed += 1
                    continue

                scope = payload.get("scope") or {}
                scope_ws = str(scope.get("workspaceId") or self.workspace_id)
                external_id = f"cogniweave:{atom_id}"
                doc_id = _deterministic_doc_id(self.tenant_id, scope_ws, external_id)

                try:
                    if self.ingest_fn is not None:
                        ingested_doc_id = self.ingest_fn(event, external_id, doc_id)
                    else:
                        ingested_doc_id = self._default_ingest(event, external_id, doc_id)
                    acked_ids.append(event_id)
                    refs_by_event_id[event_id] = str(ingested_doc_id or doc_id)
                    result.ingested += 1
                except Exception as exc:
                    result.failed += 1
                    logger.warning(
                        "knowledge_precipitation_ingest_failed event_id=%s atom_id=%s error=%s",
                        event_id,
                        atom_id,
                        exc,
                    )

            if acked_ids:
                ack_res = self._request_json(
                    "POST",
                    "/v1/memory-resources/outbox/ack",
                    {"eventIds": acked_ids, "knowledgeRefsByEventId": refs_by_event_id},
                )
                result.acked = int(ack_res.get("acknowledged", 0))

            logger.info(
                "knowledge_precipitation_poll pulled=%d ingested=%d acked=%d failed=%d",
                result.pulled,
                result.ingested,
                result.acked,
                result.failed,
            )
            return result
        finally:
            self._poll_lock.release()

    def start(self) -> None:
        if self.poll_interval_ms <= 0:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            interval_s = self.poll_interval_ms / 1000.0
            while not self._stop_event.is_set():
                try:
                    self.poll_once()
                except Exception as exc:
                    logger.warning("knowledge_precipitation_poll_error error=%s", exc)
                if self._stop_event.wait(interval_s):
                    break

        self._thread = threading.Thread(
            target=_loop, name="knowledge-precipitation-consumer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

    def install_signal_handlers(self) -> None:
        def _handler(_signum: int, _frame: Any) -> None:
            self.stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass
