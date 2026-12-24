"""Standardized External Collaboration & Meeting Connector Contract (v1).

Pure Python stdlib, zero external dependencies. Defines:
1. Canonical Webhook/Intake event models for Feishu, WeCom, DingTalk, Tencent Meeting,
   Feishu Minutes, DingTalk Flash, and OpenBot frontend bots.
2. HMAC-SHA256 webhook signing & constant-time replay-protected verification.
3. Recursive secret/credential payload guard (Fail-Closed).
4. Deterministic server-side least-privilege ACL mapping (platform scope -> SDK 4-level ACL).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Optional

from ..exceptions import PermissionDeniedError, ValidationError
from ..server.auth import InMemoryReplayStore
from ..storage.sidecar_protocol import assert_safe_sidecar_payload

CONNECTOR_CONTRACT_VERSION = "collaboration-connector-contract/v1"
WEBHOOK_SIGNATURE_VERSION = "v1"
DEFAULT_MAX_SKEW_SECONDS = 300

SUPPORTED_PLATFORMS: tuple[str, ...] = (
    "feishu",
    "feishu_minutes",
    "wecom",
    "dingtalk",
    "dingtalk_flash",
    "tencent_meeting",
    "openbot_chat",
)

PLATFORM_LABELS: dict[str, tuple[str, str]] = {
    "feishu": ("飞书群聊", "Feishu IM"),
    "feishu_minutes": ("飞书妙记", "Feishu Minutes"),
    "wecom": ("企业微信", "WeCom"),
    "dingtalk": ("钉钉协作", "DingTalk"),
    "dingtalk_flash": ("钉钉闪记", "DingTalk Flash"),
    "tencent_meeting": ("腾讯会议", "Tencent Meeting"),
    "openbot_chat": ("OpenBot 对话归档", "OpenBot Chat Archive"),
}

EVENT_TYPES: tuple[str, ...] = (
    "message_archive",
    "meeting_transcript",
    "revocation",
)

CHANNEL_SCOPES: tuple[str, ...] = (
    "direct_message",
    "private_meeting",
    "project_group",
    "department_group",
    "internal_meeting",
    "public_announcement",
)

REVOCATION_REASONS: tuple[str, ...] = (
    "message_recalled",
    "member_removed",
    "employee_offboarded",
    "meeting_access_revoked",
    "channel_archived",
    "account_binding_revoked",
)

ALLOWED_DEEPLINK_SCHEMES: tuple[str, ...] = (
    "feishu://",
    "wecom://",
    "dingtalk://",
    "tmeeting://",
    "openbot://",
    "kb://",
    "https://",
)

FORBIDDEN_CONNECTOR_KEYS: frozenset[str] = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "tenant_access_token",
    "app_secret",
    "appsecret",
    "client_secret",
    "webhook_secret",
    "signing_secret",
    "encrypt_key",
    "aes_key",
    "verification_token",
    "cookie",
    "cookies",
    "password",
    "passwd",
    "secret",
    "private_key",
    "authorization",
    "x-api-key",
    "api_key",
    "apikey",
    "connection_string",
    "jdbc",
    "raw_sql",
    "sql",
    "dsn",
    "open_token",
    "opentoken",
})

SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@-]{1,128}$")
SAFE_ROLE_RE = re.compile(r"^[a-z0-9_:-]{1,48}$")


def assert_safe_connector_payload(obj: Any, *, _path: str = "$") -> None:
    """Recursively rejects forbidden secret/credential/DB fields before any processing."""
    if isinstance(obj, Mapping):
        for raw_key, value in obj.items():
            key = str(raw_key)
            lowered = key.lower().strip()
            if lowered in FORBIDDEN_CONNECTOR_KEYS or any(
                lowered.endswith(suffix)
                for suffix in ("_secret", "_token", "_password", "_cookie", "_api_key")
            ):
                raise ValidationError(f"FORBIDDEN_CONNECTOR_FIELD:{_path}.{key}")
            assert_safe_connector_payload(value, _path=f"{_path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_safe_connector_payload(item, _path=f"{_path}[{idx}]")
    assert_safe_sidecar_payload(obj)


def validate_source_deeplink(deeplink: Optional[str]) -> Optional[str]:
    """Blocks javascript:, data:, vbscript:, file: and untrusted schemes in deeplinks."""
    if deeplink is None or str(deeplink).strip() == "":
        return None
    cleaned = str(deeplink).strip()
    lowered = cleaned.lower()
    if any(lowered.startswith(bad) for bad in ("javascript:", "data:", "vbscript:", "file:", "http://")):
        raise ValidationError("UNSAFE_SOURCE_DEEPLINK_SCHEME")
    if not any(lowered.startswith(ok) for ok in ALLOWED_DEEPLINK_SCHEMES):
        raise ValidationError("UNSUPPORTED_SOURCE_DEEPLINK_SCHEME")
    if len(cleaned) > 512:
        raise ValidationError("SOURCE_DEEPLINK_TOO_LONG")
    return cleaned


def _canonical_webhook_message(timestamp: str, nonce: str, raw_body: bytes) -> bytes:
    body_sha256 = hashlib.sha256(raw_body).hexdigest()
    return f"{WEBHOOK_SIGNATURE_VERSION}:{timestamp}:{nonce}:{body_sha256}".encode("utf-8")


def sign_connector_webhook(
    raw_body: bytes,
    webhook_secret: str,
    *,
    platform: str,
    timestamp: Optional[int] = None,
    nonce: Optional[str] = None,
) -> dict[str, str]:
    """Generates standard HMAC-SHA256 webhook headers for external connector delivery."""
    if not webhook_secret or len(webhook_secret) < 16:
        raise ValidationError("CONNECTOR_WEBHOOK_SECRET_TOO_SHORT")
    if platform not in SUPPORTED_PLATFORMS:
        raise ValidationError(f"UNSUPPORTED_CONNECTOR_PLATFORM:{platform}")
    ts = str(int(time.time() if timestamp is None else timestamp))
    used_nonce = nonce or secrets.token_hex(16)
    msg = _canonical_webhook_message(ts, used_nonce, raw_body)
    digest = hmac.new(webhook_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {
        "X-KB-Connector-Contract": CONNECTOR_CONTRACT_VERSION,
        "X-KB-Connector-Platform": platform,
        "X-KB-Connector-Timestamp": ts,
        "X-KB-Connector-Nonce": used_nonce,
        "X-KB-Connector-Signature": f"{WEBHOOK_SIGNATURE_VERSION}={digest}",
    }


def verify_connector_webhook_signature(
    headers: Mapping[str, str],
    raw_body: bytes,
    webhook_secret: str,
    *,
    replay_store: Optional[InMemoryReplayStore] = None,
    now_ts: Optional[int] = None,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
) -> dict[str, str]:
    """Verifies connector HMAC signature, clock skew, and single-use nonce (Fail-Closed)."""
    if not webhook_secret or len(webhook_secret) < 16:
        raise PermissionDeniedError("CONNECTOR_WEBHOOK_SECRET_UNCONFIGURED")
    lower = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    platform = lower.get("x-kb-connector-platform", "")
    ts_raw = lower.get("x-kb-connector-timestamp", "")
    nonce = lower.get("x-kb-connector-nonce", "")
    sig_header = lower.get("x-kb-connector-signature", "")

    if platform not in SUPPORTED_PLATFORMS:
        raise ValidationError(f"UNSUPPORTED_CONNECTOR_PLATFORM:{platform or 'missing'}")
    if not ts_raw or not nonce or not sig_header:
        raise PermissionDeniedError("MISSING_CONNECTOR_SIGNATURE_HEADERS")
    if not SAFE_TOKEN_RE.match(nonce) or len(nonce) < 8:
        raise ValidationError("INVALID_CONNECTOR_NONCE")
    try:
        ts_val = int(ts_raw)
    except ValueError as exc:
        raise ValidationError("INVALID_CONNECTOR_TIMESTAMP") from exc

    now = int(time.time() if now_ts is None else now_ts)
    if abs(now - ts_val) > max_skew_seconds:
        raise PermissionDeniedError("CONNECTOR_TIMESTAMP_SKEW_EXCEEDED")

    if not sig_header.startswith(f"{WEBHOOK_SIGNATURE_VERSION}="):
        raise PermissionDeniedError("UNSUPPORTED_SIGNATURE_VERSION")
    provided_hex = sig_header.split("=", 1)[1].strip()
    expected_hex = hmac.new(
        webhook_secret.encode("utf-8"),
        _canonical_webhook_message(ts_raw, nonce, raw_body),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(provided_hex, expected_hex):
        raise PermissionDeniedError("INVALID_CONNECTOR_HMAC_SIGNATURE")

    if replay_store is not None:
        replay_key = f"connector:{platform}:{nonce}"
        if not replay_store.check_and_record(replay_key, int(max_skew_seconds), now=now):
            raise PermissionDeniedError("CONNECTOR_WEBHOOK_REPLAY_DETECTED")

    return {
        "platform": platform,
        "timestamp": ts_raw,
        "nonce": nonce,
        "contract_version": lower.get("x-kb-connector-contract") or CONNECTOR_CONTRACT_VERSION,
    }


@dataclass(frozen=True)
class CollaborationACLMapping:
    """Deterministic mapping from external IM/meeting scope to Knowledge SDK 4-level ACL."""

    platform: str
    channel_scope: str
    core_access_level: str  # org_public | department | role_clearance | personal_only
    access_policy_ref: str
    target_space_visibility: str  # personal | department | enterprise_public
    allowed_user_ids: tuple[str, ...] = ()
    allowed_department_ids: tuple[str, ...] = ()
    allowed_roles: tuple[str, ...] = ()
    mapping_rule: str = ""
    escalation_blocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean_ids(values: Optional[list[str] | tuple[str, ...]]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in values or ():
        item = str(raw).strip()
        if item and SAFE_TOKEN_RE.match(item) and item not in cleaned:
            cleaned.append(item)
    return tuple(cleaned)


def _clean_roles(values: Optional[list[str] | tuple[str, ...]]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in values or ():
        item = str(raw).strip().lower()
        if item.startswith("role:"):
            item = item[5:]
        if item and SAFE_ROLE_RE.match(item) and item not in cleaned:
            cleaned.append(item)
    return tuple(cleaned)


def map_collaboration_acl(
    *,
    platform: str,
    channel_scope: str,
    owner_id: str,
    participant_user_ids: Optional[list[str] | tuple[str, ...]] = None,
    department_ids: Optional[list[str] | tuple[str, ...]] = None,
    role_codes: Optional[list[str] | tuple[str, ...]] = None,
    requested_visibility: Optional[str] = None,
    explicit_public_approval_ref: Optional[str] = None,
    submitter_is_governance_admin: bool = False,
) -> CollaborationACLMapping:
    """Deterministically maps external collaboration scope into least-privilege SDK ACL.

    Security invariants:
    - direct_message / private_meeting ALWAYS map to `personal_only` (participants only).
    - department_group maps to `department` (or narrower `role_clearance` if roles supplied).
    - project_group / internal_meeting map to `role_clearance` when verified role_codes exist,
      or `department` when department_ids exist, else narrow to `personal_only` participants.
    - `org_public` / `enterprise_public` is strictly blocked unless channel_scope is
      `public_announcement`, `explicit_public_approval_ref` is present, AND
      `submitter_is_governance_admin=True`.
    """
    if platform not in SUPPORTED_PLATFORMS:
        raise ValidationError(f"UNSUPPORTED_CONNECTOR_PLATFORM:{platform}")
    if channel_scope not in CHANNEL_SCOPES:
        raise ValidationError(f"UNSUPPORTED_CHANNEL_SCOPE:{channel_scope}")
    clean_owner = str(owner_id or "").strip()
    if not clean_owner or not SAFE_TOKEN_RE.match(clean_owner):
        raise ValidationError("INVALID_CONNECTOR_OWNER_ID")

    users = _clean_ids([clean_owner, *(participant_user_ids or ())])
    depts = _clean_ids(department_ids)
    roles = _clean_roles(role_codes)

    wants_public = (
        channel_scope == "public_announcement"
        or str(requested_visibility or "").strip().lower() in ("org_public", "enterprise_public", "public")
    )
    if wants_public:
        if (
            channel_scope == "public_announcement"
            and explicit_public_approval_ref
            and str(explicit_public_approval_ref).strip()
            and submitter_is_governance_admin
        ):
            return CollaborationACLMapping(
                platform=platform,
                channel_scope=channel_scope,
                core_access_level="org_public",
                access_policy_ref="policy:open",
                target_space_visibility="enterprise_public",
                allowed_user_ids=users,
                allowed_department_ids=depts,
                allowed_roles=roles,
                mapping_rule="PUBLIC_ANNOUNCEMENT_GOVERNANCE_APPROVED",
                escalation_blocked=False,
            )
        raise PermissionDeniedError("PUBLIC_ESCALATION_FORBIDDEN_FOR_COLLABORATION")

    # Rule 1: 1v1 Direct messages or Private Meetings -> strictly personal_only
    if channel_scope in ("direct_message", "private_meeting"):
        return CollaborationACLMapping(
            platform=platform,
            channel_scope=channel_scope,
            core_access_level="personal_only",
            access_policy_ref=f"subject:{clean_owner}",
            target_space_visibility="personal",
            allowed_user_ids=users,
            mapping_rule="DM_OR_PRIVATE_MEETING_LEAST_PRIVILEGE",
        )

    # Rule 2: Department group -> department ACL (narrowed to roles if explicit roles given)
    if channel_scope == "department_group":
        if roles:
            return CollaborationACLMapping(
                platform=platform,
                channel_scope=channel_scope,
                core_access_level="role_clearance",
                access_policy_ref=f"role:{','.join(roles)}",
                target_space_visibility="department",
                allowed_user_ids=users,
                allowed_department_ids=depts,
                allowed_roles=roles,
                mapping_rule="DEPARTMENT_GROUP_NARROWED_TO_ROLES",
            )
        if depts:
            return CollaborationACLMapping(
                platform=platform,
                channel_scope=channel_scope,
                core_access_level="department",
                access_policy_ref=f"dept:{depts[0]}",
                target_space_visibility="department",
                allowed_user_ids=users,
                allowed_department_ids=depts,
                mapping_rule="DEPARTMENT_GROUP_BOUND_TO_DEPT",
            )
        return CollaborationACLMapping(
            platform=platform,
            channel_scope=channel_scope,
            core_access_level="personal_only",
            access_policy_ref=f"subject:{clean_owner}",
            target_space_visibility="personal",
            allowed_user_ids=users,
            mapping_rule="MISSING_DEPT_FALLBACK_TO_PARTICIPANTS",
        )

    # Rule 3: project_group / internal_meeting -> role_clearance > department > personal_only
    if roles:
        return CollaborationACLMapping(
            platform=platform,
            channel_scope=channel_scope,
            core_access_level="role_clearance",
            access_policy_ref=f"role:{','.join(roles)}",
            target_space_visibility="department",
            allowed_user_ids=users,
            allowed_department_ids=depts,
            allowed_roles=roles,
            mapping_rule="COLLAB_PROJECT_OR_MEETING_ROLE_SCOPED",
        )
    if depts:
        return CollaborationACLMapping(
            platform=platform,
            channel_scope=channel_scope,
            core_access_level="department",
            access_policy_ref=f"dept:{depts[0]}",
            target_space_visibility="department",
            allowed_user_ids=users,
            allowed_department_ids=depts,
            mapping_rule="COLLAB_PROJECT_OR_MEETING_DEPT_SCOPED",
        )
    return CollaborationACLMapping(
        platform=platform,
        channel_scope=channel_scope,
        core_access_level="personal_only",
        access_policy_ref=f"subject:{clean_owner}",
        target_space_visibility="personal",
        allowed_user_ids=users,
        mapping_rule="COLLAB_FALLBACK_PARTICIPANTS_ONLY",
    )


@dataclass(frozen=True)
class CollaborationSegment:
    """Single message turn or meeting transcript segment with native speaker & time anchor."""

    speaker_id: str
    speaker_name: str
    text: str
    timestamp_label: str = "00:00:00"
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    unit_kind: str = "fact"  # fact | decision_candidate | action_item
    message_id: Optional[str] = None

    def to_ikc_line(self) -> str:
        prefix = ""
        if self.unit_kind == "decision_candidate" and not any(
            k in self.text.lower() for k in ("decision:", "决策", "同意")
        ):
            prefix = "决策: "
        elif self.unit_kind == "action_item" and not any(
            k in self.text.lower() for k in ("action:", "行动项", "跟进", "todo")
        ):
            prefix = "行动项: "
        speaker = self.speaker_name or self.speaker_id
        return f"[{self.timestamp_label}] {speaker}: {prefix}{self.text.strip()}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConnectorReceipt:
    """Machine-readable response returned by Knowledge SDK to external connector / OpenBot."""

    contract_version: str
    event_type: str
    platform: str
    tenant_id: str
    idempotency_key: str
    status: str  # accepted_pending_human_gate | revoked_tombstoned
    job_id: Optional[str] = None
    asset_id: Optional[str] = None
    publication_id: Optional[str] = None
    publication_state: Optional[str] = None
    dedup_relation: Optional[str] = None
    extract_count: int = 0
    anchor_kind: str = "meeting_timestamp"
    mapped_acl: Optional[dict[str, Any]] = None
    related_entity_refs: tuple[str, ...] = ()
    revocation_summary: Optional[dict[str, Any]] = None
    signature_verified: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
