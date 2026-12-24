"""Core domain models and invariant validators for KnowledgeOS Enterprise Admin Center (v2.0)."""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..exceptions import PermissionDeniedError, ValidationError

ADMIN_CENTER_CONTRACT_VERSION = "enterprise-admin-center-contract/v1"
BRIDGE_CONTRACT_VERSION = "v21-reuse-v1"

ASSET_KINDS = frozenset({
    "uploaded_document",
    "sop",
    "edei_projection_summary",
    "sensitive_pointer",
    "agent_candidate",
})

SPACE_TYPES = frozenset({"enterprise", "team", "personal"})
PUBLICATION_STATES = frozenset({"draft", "reviewing", "published", "archived"})
FRESHNESS_STATES = frozenset({"fresh", "stale", "expired"})
USAGE_PURPOSES = frozenset({"agent_rag", "human_search", "analytics_export", "model_training"})
PRIVILEGE_DOMAINS = frozenset({"governance", "audit", "content_read"})

ACCESS_LEVEL_RANK = {
    "personal_only": 1,
    "role_clearance": 2,
    "department": 3,
    "org_public": 4,
}

CLEARANCE_RANK = {
    "public": 1,
    "internal": 2,
    "confidential": 3,
    "restricted": 4,
}

FORBIDDEN_SENSITIVE_BRIDGE_KEYS = frozenset({
    "confidential_smiles",
    "raw_smiles",
    "smiles_secret",
    "api_key",
    "app_secret",
    "client_secret",
    "access_token",
    "refresh_token",
    "password",
    "passwd",
    "cookie",
    "authorization",
    "private_key",
    "session_secret",
    "raw_secret",
})

PRINCIPAL_ID_RE = re.compile(r"^prn_[a-z0-9_.-]{2,64}$")
TENANT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,63}$")
ASSET_ID_RE = re.compile(r"^ast_[a-z0-9_.-]{3,96}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def assert_immutable_principal_id(principal_id: str) -> str:
    pid = str(principal_id or "").strip()
    if "@" in pid or not PRINCIPAL_ID_RE.match(pid):
        raise ValidationError("MUTABLE_PRINCIPAL_ID_FORBIDDEN")
    return pid


def assert_valid_tenant_id(tenant_id: str) -> str:
    tid = str(tenant_id or "").strip()
    if not TENANT_ID_RE.match(tid):
        raise ValidationError("INVALID_TENANT_ID")
    return tid


def assert_no_sensitive_fields(payload: Any, path: str = "$") -> None:
    """Recursively blocks sensitive secrets or raw confidential pharma payloads from storage or logs."""
    if isinstance(payload, dict):
        for k, v in payload.items():
            key_lower = str(k).strip().lower()
            if key_lower in FORBIDDEN_SENSITIVE_BRIDGE_KEYS:
                # Never echo the secret value itself; only report the safe field path.
                raise ValidationError(f"BRIDGE_SENSITIVE_FIELD_LEAK_BLOCKED:{path}.{k}")
            assert_no_sensitive_fields(v, f"{path}.{k}")
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            assert_no_sensitive_fields(item, f"{path}[{idx}]")


def normalize_usage_purposes(
    purposes: Optional[list[str] | tuple[str, ...]],
    *,
    is_sensitive_pointer: bool = False,
) -> tuple[str, ...]:
    if not purposes:
        return ("agent_rag",)
    cleaned = tuple(dict.fromkeys(str(p).strip() for p in purposes if str(p).strip()))
    if not cleaned:
        return ("agent_rag",)
    for p in cleaned:
        if p not in USAGE_PURPOSES:
            raise ValidationError(f"INVALID_USAGE_PURPOSE:{p}")
    if is_sensitive_pointer and "model_training" in cleaned:
        raise PermissionDeniedError("SENSITIVE_POINTER_MODEL_TRAINING_FORBIDDEN")
    return cleaned


def evaluate_orthogonal_freshness(
    *,
    review_cycle_days: Optional[int],
    next_review_at: Optional[str],
    now: Optional[datetime] = None,
    explicit_state: Optional[str] = None,
) -> str:
    """Computes orthogonal freshness_state (fresh / stale / expired) independently of publication_state."""
    if explicit_state in FRESHNESS_STATES and not next_review_at:
        return explicit_state
    if not next_review_at:
        return "fresh"
    now_dt = now or datetime.now(timezone.utc)
    try:
        due = datetime.fromisoformat(next_review_at.replace("Z", "+00:00"))
    except ValueError:
        return "stale"
    if now_dt >= due + timedelta(days=30):
        return "expired"
    if now_dt >= due:
        return "stale"
    return "fresh"


@dataclass(frozen=True)
class AdminPrincipalContext:
    """Immutable subject context enforcing three-way separation of duties (governance / audit / content_read)."""

    tenant_id: str
    principal_id: str
    privileges: tuple[str, ...]
    department_ids: tuple[str, ...] = ()
    role_codes: tuple[str, ...] = ()
    clearance_level: str = "internal"
    agent_id: Optional[str] = None
    policy_generation: int = 1
    embed_mode: bool = False

    def __post_init__(self) -> None:
        assert_valid_tenant_id(self.tenant_id)
        assert_immutable_principal_id(self.principal_id)
        for priv in self.privileges:
            if priv not in PRIVILEGE_DOMAINS:
                raise ValidationError(f"INVALID_PRIVILEGE_DOMAIN:{priv}")
        if self.clearance_level not in CLEARANCE_RANK:
            raise ValidationError(f"INVALID_CLEARANCE_LEVEL:{self.clearance_level}")

    @property
    def has_governance(self) -> bool:
        return "governance" in self.privileges

    @property
    def has_audit(self) -> bool:
        return "audit" in self.privileges

    @property
    def has_content_read(self) -> bool:
        return "content_read" in self.privileges

    def require_privilege(self, domain: str) -> None:
        if domain not in self.privileges:
            raise PermissionDeniedError(f"PRIVILEGE_SEPARATION_DENIED:{domain}_required")

    def assert_tenant(self, target_tenant_id: str) -> None:
        if str(target_tenant_id or "").strip() != self.tenant_id:
            raise PermissionDeniedError("TENANT_ISOLATION_VIOLATION")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_acl_update(
    current_acl: dict[str, Any],
    proposed_acl: dict[str, Any],
    *,
    is_governance_admin: bool,
    elevation_approval_ref: Optional[str] = None,
) -> dict[str, Any]:
    """Enforces Contract 4: Space ACL defaults to shrink-only; widening requires explicit authorization."""
    cur_level = str(current_acl.get("access_level") or "department")
    new_level = str(proposed_acl.get("access_level") or cur_level)
    if new_level not in ACCESS_LEVEL_RANK:
        raise ValidationError(f"INVALID_ACCESS_LEVEL:{new_level}")

    cur_clr = str(current_acl.get("required_clearance") or "internal")
    new_clr = str(proposed_acl.get("required_clearance") or cur_clr)
    if new_clr not in CLEARANCE_RANK:
        raise ValidationError(f"INVALID_CLEARANCE_LEVEL:{new_clr}")

    cur_purposes = set(current_acl.get("usage_purposes") or ("agent_rag",))
    new_purposes = set(normalize_usage_purposes(proposed_acl.get("usage_purposes") or list(cur_purposes)))

    widening_reasons: list[str] = []
    if ACCESS_LEVEL_RANK[new_level] > ACCESS_LEVEL_RANK[cur_level]:
        widening_reasons.append(f"access_level:{cur_level}->{new_level}")
    if CLEARANCE_RANK[new_clr] < CLEARANCE_RANK[cur_clr]:
        widening_reasons.append(f"clearance:{cur_clr}->{new_clr}")
    if "model_training" in new_purposes and "model_training" not in cur_purposes:
        widening_reasons.append("usage_purpose:enable_model_training")

    cur_depts = set(current_acl.get("allowed_department_ids") or ())
    new_depts = set(proposed_acl.get("allowed_department_ids") or cur_depts)
    if cur_depts and (new_depts - cur_depts):
        widening_reasons.append("departments_expanded")

    cur_roles = set(current_acl.get("allowed_role_codes") or ())
    new_roles = set(proposed_acl.get("allowed_role_codes") or cur_roles)
    if cur_roles and (new_roles - cur_roles):
        widening_reasons.append("roles_expanded")

    if widening_reasons:
        if not is_governance_admin or not (elevation_approval_ref and str(elevation_approval_ref).strip()):
            raise PermissionDeniedError(
                f"ACL_ELEVATION_UNAUTHORIZED:{','.join(widening_reasons)}"
            )
        inherit_mode = "explicit_elevation_authorized"
    else:
        inherit_mode = "shrink_only"

    allowed_principals = [
        assert_immutable_principal_id(p)
        for p in (proposed_acl.get("allowed_principal_ids") or current_acl.get("allowed_principal_ids") or ())
    ]
    next_gen = int(current_acl.get("policy_generation", 1)) + 1
    return {
        "access_level": new_level,
        "inherit_mode": inherit_mode,
        "allowed_department_ids": sorted(new_depts),
        "allowed_role_codes": sorted(new_roles),
        "allowed_principal_ids": sorted(set(allowed_principals)),
        "required_clearance": new_clr,
        "usage_purposes": list(normalize_usage_purposes(list(new_purposes))),
        "policy_generation": next_gen,
        "elevation_approval_ref": str(elevation_approval_ref).strip() if widening_reasons else None,
        "widening_reasons": widening_reasons,
    }


def make_stable_principal_id(raw_user_id: str) -> str:
    """Maps legacy Workbench demo user_id cleanly to an immutable prn_* subject identifier."""
    cleaned = str(raw_user_id or "guest").strip().lower()
    if PRINCIPAL_ID_RE.match(cleaned):
        return cleaned
    mapping = {
        "admin": "prn_admin_001",
        "eng-lead": "prn_steward_eng_01",
        "engineer": "prn_emp_eng_02",
        "marketer": "prn_emp_mkt_01",
        "visitor": "prn_guest_001",
        "auditor": "prn_auditor_sec_01",
        "gov-admin": "prn_gov_only_01",
    }
    if cleaned in mapping:
        return mapping[cleaned]
    slug = re.sub(r"[^a-z0-9_.-]+", "_", cleaned).strip("_")[:40] or "user"
    return f"prn_{slug}"
