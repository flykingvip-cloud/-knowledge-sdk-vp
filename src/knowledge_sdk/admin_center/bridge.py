"""M3/M4 EDEI Bridge Adapter & Logical Revocation Barrier (POST /v2/bridge:tombstone).

Implements:
- HMAC-SHA256 signature verification, clock skew (+/-300s), and nonce replay protection
- Cross-tenant forgery detection (X-Tenant-Id vs payload tenant_id)
- Monotonic policy_generation guard (out-of-order / stale generation rejected; duplicate event_id idempotent)
- Logical Revocation Barrier FIRST (tombstone + policy_generation++ + downstream derived cascade)
- Async index/cache purge queue decoupled from logical barrier (barrier blocks even while cache is unpurged)
- Sensitive field leak guard (blocks raw confidential_smiles / secrets from storage or audit logs)
- Memory write-back guard (`sensitive_evidence_blocked`) cooperating with OpenBot cogniweave-agent-adapter
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from typing import Any, Optional

from ..exceptions import PermissionDeniedError, ValidationError
from .models import (
    BRIDGE_CONTRACT_VERSION,
    assert_no_sensitive_fields,
    assert_valid_tenant_id,
    utc_now,
)

BRIDGE_SIG_VERSION = "v1"
DEFAULT_BRIDGE_SKEW_SECONDS = 300

VALID_TARGET_KINDS = frozenset({"asset_id", "projection_id", "account_binding_ref", "pointer_ref"})
VALID_REASON_CODES = frozenset({
    "UPSTREAM_ACCOUNT_REVOKED",
    "PERMISSION_DOWNGRADED",
    "SOURCE_RECORD_DELETED",
    "POLICY_GENERATION_ROTATED",
    "SENSITIVE_POINTER_EXPIRED",
    "MANUAL_SECURITY_REVOKE",
})


def _canonical_bridge_message(timestamp: str, nonce: str, raw_body: bytes) -> bytes:
    return f"{timestamp}\n{nonce}\n".encode("utf-8") + raw_body


def sign_bridge_tombstone(
    raw_body: bytes,
    bridge_secret: str,
    *,
    tenant_id: str,
    timestamp: Optional[int] = None,
    nonce: Optional[str] = None,
) -> dict[str, str]:
    if not bridge_secret or len(bridge_secret) < 16:
        raise ValidationError("BRIDGE_SECRET_TOO_SHORT")
    ts_str = str(int(time.time() if timestamp is None else timestamp))
    nonce_str = nonce or secrets.token_hex(16)
    digest = hmac.new(
        bridge_secret.encode("utf-8"),
        _canonical_bridge_message(ts_str, nonce_str, raw_body),
        hashlib.sha256,
    ).hexdigest()
    return {
        "Content-Type": "application/json; charset=utf-8",
        "X-Bridge-Contract": BRIDGE_CONTRACT_VERSION,
        "X-Tenant-Id": assert_valid_tenant_id(tenant_id),
        "X-Bridge-Timestamp": ts_str,
        "X-Bridge-Nonce": nonce_str,
        "X-Bridge-Signature": f"{BRIDGE_SIG_VERSION}={digest}",
    }


def verify_bridge_tombstone_signature(
    raw_body: bytes,
    headers: dict[str, str],
    bridge_secret: str,
    *,
    replay_store: Any = None,
    max_skew_seconds: int = DEFAULT_BRIDGE_SKEW_SECONDS,
    now_ts: Optional[int] = None,
) -> dict[str, str]:
    if not bridge_secret or len(bridge_secret) < 16:
        raise PermissionDeniedError("BRIDGE_SECRET_NOT_CONFIGURED")
    lower = {k.lower(): v for k, v in headers.items()}
    ts_raw = str(lower.get("x-bridge-timestamp") or "").strip()
    nonce = str(lower.get("x-bridge-nonce") or "").strip()
    sig = str(lower.get("x-bridge-signature") or "").strip()
    header_tenant = str(lower.get("x-tenant-id") or "").strip()

    if not ts_raw or not nonce or not sig or not header_tenant:
        raise PermissionDeniedError("AUTH_SIGNATURE_INVALID")
    if len(nonce) < 16 or len(nonce) > 128:
        raise PermissionDeniedError("AUTH_SIGNATURE_INVALID")
    try:
        ts_val = int(ts_raw)
    except ValueError as exc:
        raise PermissionDeniedError("AUTH_TIMESTAMP_SKEW") from exc

    now = int(time.time() if now_ts is None else now_ts)
    if abs(now - ts_val) > max_skew_seconds:
        raise PermissionDeniedError("AUTH_TIMESTAMP_SKEW")

    if not sig.startswith(f"{BRIDGE_SIG_VERSION}="):
        raise PermissionDeniedError("AUTH_SIGNATURE_INVALID")
    provided = sig.split("=", 1)[1].strip()
    expected = hmac.new(
        bridge_secret.encode("utf-8"),
        _canonical_bridge_message(ts_raw, nonce, raw_body),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(provided, expected):
        raise PermissionDeniedError("AUTH_SIGNATURE_INVALID")

    if replay_store is not None:
        replay_key = f"bridge_tombstone:{header_tenant}:{nonce}"
        if not replay_store.check_and_record(replay_key, int(max_skew_seconds), now=now):
            raise PermissionDeniedError("AUTH_REPLAY_DETECTED")

    return {
        "tenant_id": header_tenant,
        "timestamp": ts_raw,
        "nonce": nonce,
        "contract": lower.get("x-bridge-contract") or BRIDGE_CONTRACT_VERSION,
    }


class EDEIBridgeAdapter:
    """Decoupled Bridge Adapter handling OpenBot EDEI Mode C Sink A/B Tombstone events."""

    def __init__(self, sidecar: Any, ekf_service: Any = None) -> None:
        self.sidecar = sidecar
        self.ekf = ekf_service
        self._bridge_unavailable_simulated = False

    def set_simulated_unavailable(self, unavailable: bool) -> None:
        self._bridge_unavailable_simulated = bool(unavailable)

    def handle_tombstone_webhook(
        self,
        *,
        raw_body: bytes,
        headers: dict[str, str],
        bridge_secret: str,
        replay_store: Any = None,
        now_ts: Optional[int] = None,
        auto_drain_purge: bool = False,
    ) -> dict[str, Any]:
        if self._bridge_unavailable_simulated:
            raise PermissionDeniedError("BRIDGE_VERIFIER_UNAVAILABLE_FAIL_CLOSED")

        sig_meta = verify_bridge_tombstone_signature(
            raw_body,
            headers,
            bridge_secret,
            replay_store=replay_store,
            now_ts=now_ts,
        )
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("BRIDGE_INVALID_JSON_BODY") from exc
        if not isinstance(payload, dict):
            raise ValidationError("BRIDGE_PAYLOAD_MUST_BE_OBJECT")

        # Sensitive field leak check BEFORE logging or persisting anything.
        assert_no_sensitive_fields(payload)

        if payload.get("contract_version") != BRIDGE_CONTRACT_VERSION:
            raise ValidationError("BRIDGE_UNSUPPORTED_CONTRACT_VERSION")

        tenant_id = assert_valid_tenant_id(str(payload.get("tenant_id") or ""))
        if tenant_id != sig_meta["tenant_id"]:
            raise PermissionDeniedError("TENANT_ISOLATION_VIOLATION")

        event_id = str(payload.get("event_id") or "").strip()
        source_system_id = str(payload.get("source_system_id") or "").strip()
        target_kind = str(payload.get("target_kind") or "").strip()
        target_ref = str(payload.get("target_ref") or "").strip()
        reason_code = str(payload.get("reason_code") or "").strip()
        emitted_at = str(payload.get("emitted_at") or "").strip()
        raw_gen = payload.get("policy_generation")

        if not event_id or not source_system_id or not target_ref or not emitted_at:
            raise ValidationError("BRIDGE_MISSING_REQUIRED_FIELDS")
        if target_kind not in VALID_TARGET_KINDS:
            raise ValidationError(f"BRIDGE_INVALID_TARGET_KIND:{target_kind}")
        if reason_code not in VALID_REASON_CODES:
            raise ValidationError(f"BRIDGE_INVALID_REASON_CODE:{reason_code}")
        if type(raw_gen) is not int or raw_gen < 1:
            raise ValidationError("BRIDGE_INVALID_POLICY_GENERATION")
        incoming_gen = raw_gen

        # 1. Idempotent duplicate event check
        existing_evt = self.sidecar.get_record("admin_tombstones", tenant_id, event_id)
        if existing_evt is not None:
            return {
                "accepted": True,
                "idempotent_duplicate": True,
                "event_id": event_id,
                "tenant_id": tenant_id,
                "logical_barrier_active": True,
                "applied_policy_generation": existing_evt.get("applied_policy_generation", incoming_gen),
                "tombstoned_asset_ids": existing_evt.get("tombstoned_asset_ids", []),
                "derived_asset_ids": existing_evt.get("derived_asset_ids", []),
                "purge_job_id": existing_evt.get("purge_job_id"),
                "purge_status": existing_evt.get("purge_status", "queued"),
            }

        # 2. Match target assets in tenant ONLY (strict tenant isolation)
        all_assets = self.sidecar.list_records("admin_assets", tenant_id, limit=2000)
        by_id = {a["asset_id"]: a for a in all_assets}

        matched_ids: set[str] = set()
        for asset in all_assets:
            if target_kind == "asset_id" and asset.get("asset_id") == target_ref:
                matched_ids.add(asset["asset_id"])
            elif target_kind == "pointer_ref" and asset.get("pointer_ref") == target_ref:
                matched_ids.add(asset["asset_id"])
            elif target_kind == "projection_id" and asset.get("projection_id") == target_ref:
                matched_ids.add(asset["asset_id"])
            elif target_kind == "account_binding_ref" and asset.get("account_binding_ref") == target_ref:
                matched_ids.add(asset["asset_id"])

        # 3. Monotonic policy_generation guard (reject stale/out-of-order generation)
        max_existing_gen = 0
        for aid in matched_ids:
            cur_gen = int(by_id[aid].get("policy_generation", 1))
            if cur_gen > max_existing_gen:
                max_existing_gen = cur_gen
            if incoming_gen < cur_gen:
                raise PermissionDeniedError(
                    f"BRIDGE_STALE_POLICY_GENERATION:incoming={incoming_gen}<current={cur_gen}"
                )

        # Also check prior tombstone watermarks for the same target_ref
        prior_tombstones = self.sidecar.list_records("admin_tombstones", tenant_id, limit=500)
        for prev in prior_tombstones:
            if prev.get("target_ref") == target_ref and prev.get("target_kind") == target_kind:
                prev_gen = int(prev.get("incoming_policy_generation", 0))
                if incoming_gen < prev_gen:
                    raise PermissionDeniedError(
                        f"BRIDGE_STALE_POLICY_GENERATION:incoming={incoming_gen}<previous_tombstone={prev_gen}"
                    )

        # 4. Transitive cascade to downstream derived assets
        tombstoned_set = set(matched_ids)
        derived_ids: set[str] = set()
        changed = True
        while changed:
            changed = False
            for asset in all_assets:
                aid = asset["asset_id"]
                if aid in tombstoned_set:
                    continue
                upstreams = set(asset.get("upstream_asset_ids") or ())
                if upstreams & tombstoned_set:
                    tombstoned_set.add(aid)
                    derived_ids.add(aid)
                    changed = True

        # 5. LOGICAL REVOCATION BARRIER FIRST (policy_generation++ and tombstoned=True)
        applied_gen = max(incoming_gen, max_existing_gen) + 1
        now_iso = utc_now()
        for aid in sorted(tombstoned_set):
            rec = dict(by_id[aid])
            rec.pop("_sidecar_revision", None)
            rec["tombstoned"] = True
            rec["logical_revocation_barrier"] = True
            rec["tombstone_reason"] = reason_code
            rec["tombstoned_at"] = now_iso
            rec["policy_generation"] = max(int(rec.get("policy_generation", 1)) + 1, applied_gen)
            rec["freshness_state"] = "expired"
            rec["cache_purged"] = False
            rec["updated_at"] = now_iso
            self.sidecar.put_record(
                "admin_assets",
                tenant_id,
                aid,
                rec,
                kind=rec.get("asset_kind", ""),
                status="tombstoned",
                search_text="",
            )

        # Propagate into EKF resource registry if linked
        ekf_cascade: dict[str, Any] = {}
        if self.ekf is not None and target_kind in ("account_binding_ref", "projection_id"):
            try:
                kwargs = {
                    "tenant_id": tenant_id,
                    "reason": f"BRIDGE_{reason_code}",
                    "tombstone": True,
                }
                if target_kind == "account_binding_ref":
                    kwargs["account_binding_ref"] = target_ref
                else:
                    kwargs["projection_id"] = target_ref
                ekf_cascade = self.ekf.propagate_resource_revocation(**kwargs)
            except Exception:
                ekf_cascade = {}

        # 6. Enqueue async index/cache physical purge job AFTER logical barrier is active
        purge_job_id = f"prg_{uuid.uuid4().hex[:14]}"
        purge_record = {
            "purge_job_id": purge_job_id,
            "tenant_id": tenant_id,
            "event_id": event_id,
            "target_kind": target_kind,
            "target_ref": target_ref,
            "asset_ids": sorted(tombstoned_set),
            "status": "queued",
            "created_at": now_iso,
            "completed_at": None,
        }
        self.sidecar.put_record(
            "admin_purge_queue",
            tenant_id,
            purge_job_id,
            purge_record,
            kind="index_cache_purge",
            status="queued",
        )

        # 7. Persist immutable tombstone record (sanitized, zero sensitive values)
        tomb_record = {
            "event_id": event_id,
            "tenant_id": tenant_id,
            "source_system_id": source_system_id,
            "target_kind": target_kind,
            "target_ref": target_ref,
            "reason_code": reason_code,
            "incoming_policy_generation": incoming_gen,
            "applied_policy_generation": applied_gen,
            "tombstoned_asset_ids": sorted(tombstoned_set),
            "derived_asset_ids": sorted(derived_ids),
            "logical_barrier_active": True,
            "purge_job_id": purge_job_id,
            "purge_status": "queued",
            "emitted_at": emitted_at,
            "received_at": now_iso,
            "ekf_revoked_resources": ekf_cascade.get("revoked_resource_ids", []),
        }
        self.sidecar.put_record(
            "admin_tombstones",
            tenant_id,
            event_id,
            tomb_record,
            kind=target_kind,
            status="tombstoned",
        )

        # Append sanitized audit log entry
        audit_id = f"aud_{uuid.uuid4().hex[:14]}"
        self.sidecar.put_record(
            "admin_audit_logs",
            tenant_id,
            audit_id,
            {
                "audit_id": audit_id,
                "tenant_id": tenant_id,
                "action": "bridge.tombstone.applied",
                "actor_principal_id": "prn_bridge_edei_sys",
                "target_ref": target_ref,
                "reason_code": reason_code,
                "policy_generation": applied_gen,
                "affected_count": len(tombstoned_set),
                "recorded_at": now_iso,
            },
            kind="bridge_tombstone",
            status="applied",
        )

        if auto_drain_purge:
            self.drain_purge_queue(tenant_id)
            purge_status = "purged"
        else:
            purge_status = "queued"

        return {
            "accepted": True,
            "idempotent_duplicate": False,
            "event_id": event_id,
            "tenant_id": tenant_id,
            "logical_barrier_active": True,
            "applied_policy_generation": applied_gen,
            "tombstoned_asset_ids": sorted(tombstoned_set),
            "derived_asset_ids": sorted(derived_ids),
            "purge_job_id": purge_job_id,
            "purge_status": purge_status,
        }

    def drain_purge_queue(self, tenant_id: str) -> dict[str, Any]:
        """Executes async physical index/cache purge jobs after the logical barrier is already active."""
        tid = assert_valid_tenant_id(tenant_id)
        jobs = self.sidecar.list_records("admin_purge_queue", tid, limit=200)
        purged_jobs: list[str] = []
        purged_assets: list[str] = []
        now_iso = utc_now()
        for job in jobs:
            if job.get("status") != "queued":
                continue
            updated_job = dict(job)
            updated_job.pop("_sidecar_revision", None)
            updated_job["status"] = "purged"
            updated_job["completed_at"] = now_iso
            self.sidecar.put_record(
                "admin_purge_queue",
                tid,
                updated_job["purge_job_id"],
                updated_job,
                kind="index_cache_purge",
                status="purged",
            )
            purged_jobs.append(updated_job["purge_job_id"])
            for aid in updated_job.get("asset_ids") or ():
                asset = self.sidecar.get_record("admin_assets", tid, aid)
                if asset:
                    upd = dict(asset)
                    upd.pop("_sidecar_revision", None)
                    upd["cache_purged"] = True
                    upd["updated_at"] = now_iso
                    self.sidecar.put_record(
                        "admin_assets",
                        tid,
                        aid,
                        upd,
                        kind=upd.get("asset_kind", ""),
                        status="tombstoned",
                        search_text="",
                    )
                    purged_assets.append(aid)
            tomb = self.sidecar.get_record("admin_tombstones", tid, updated_job["event_id"])
            if tomb:
                upd_t = dict(tomb)
                upd_t.pop("_sidecar_revision", None)
                upd_t["purge_status"] = "purged"
                self.sidecar.put_record(
                    "admin_tombstones",
                    tid,
                    updated_job["event_id"],
                    upd_t,
                    kind=upd_t.get("target_kind", ""),
                    status="tombstoned",
                )
        return {
            "tenant_id": tid,
            "purged_job_count": len(purged_jobs),
            "purged_job_ids": purged_jobs,
            "purged_asset_ids": sorted(set(purged_assets)),
        }

    def check_memory_writeback_allowed(self, tenant_id: str, asset_id: str) -> dict[str, Any]:
        """Cooperates with OpenBot cogniweave-agent-adapter to block sensitive/revoked memory write-back."""
        tid = assert_valid_tenant_id(tenant_id)
        if self._bridge_unavailable_simulated:
            return {
                "allowed": False,
                "reason_code": "sensitive_evidence_blocked",
                "detail": "BRIDGE_VERIFIER_UNAVAILABLE_FAIL_CLOSED",
            }
        asset = self.sidecar.get_record("admin_assets", tid, asset_id)
        if asset is None:
            return {
                "allowed": False,
                "reason_code": "sensitive_evidence_blocked",
                "detail": "ASSET_NOT_FOUND_OR_TENANT_ISOLATED",
            }
        if asset.get("tombstoned") or asset.get("logical_revocation_barrier"):
            return {
                "allowed": False,
                "reason_code": "sensitive_evidence_blocked",
                "detail": "BRIDGE_TOMBSTONE_BARRIER_ACTIVE",
                "policy_generation": asset.get("policy_generation", 1),
            }
        if asset.get("asset_kind") == "sensitive_pointer" or asset.get("sink_mode") == "sink_b_openbot_pointer":
            return {
                "allowed": False,
                "reason_code": "sensitive_evidence_blocked",
                "detail": "SINK_B_HIGH_SENSITIVITY_POINTER_FORBIDDEN_IN_MEMORY",
                "policy_generation": asset.get("policy_generation", 1),
            }
        if asset.get("publication_state") != "published":
            return {
                "allowed": False,
                "reason_code": "sensitive_evidence_blocked",
                "detail": "UNPUBLISHED_CANDIDATE_FORBIDDEN_IN_MEMORY",
            }
        return {
            "allowed": True,
            "reason_code": "OK",
            "policy_generation": asset.get("policy_generation", 1),
        }
