"""Connectors package: controlled filesystem, webhook sync, CogniWeave precipitation, and collaboration intake."""
from __future__ import annotations

from .base import BaseConnector, ConnectorSyncRunner
from .cogniweave_precipitation import CogniWeavePrecipitationConsumer
from .contract import (
    ALLOWED_DEEPLINK_SCHEMES,
    CHANNEL_SCOPES,
    CONNECTOR_CONTRACT_VERSION,
    DEFAULT_MAX_SKEW_SECONDS,
    EVENT_TYPES,
    FORBIDDEN_CONNECTOR_KEYS,
    PLATFORM_LABELS,
    REVOCATION_REASONS,
    SUPPORTED_PLATFORMS,
    WEBHOOK_SIGNATURE_VERSION,
    CollaborationACLMapping,
    CollaborationSegment,
    ConnectorReceipt,
    assert_safe_connector_payload,
    map_collaboration_acl,
    sign_connector_webhook,
    validate_source_deeplink,
    verify_connector_webhook_signature,
)
from .filesystem import ControlledFilesystemConnector
from .intake import CollaborationConnectorService
from .webhook_sync import WebhookSyncConnector, sign_sync

__all__ = [
    "ALLOWED_DEEPLINK_SCHEMES",
    "BaseConnector",
    "CHANNEL_SCOPES",
    "CONNECTOR_CONTRACT_VERSION",
    "CogniWeavePrecipitationConsumer",
    "CollaborationACLMapping",
    "CollaborationConnectorService",
    "CollaborationSegment",
    "ConnectorReceipt",
    "ConnectorSyncRunner",
    "ControlledFilesystemConnector",
    "DEFAULT_MAX_SKEW_SECONDS",
    "EVENT_TYPES",
    "FORBIDDEN_CONNECTOR_KEYS",
    "PLATFORM_LABELS",
    "REVOCATION_REASONS",
    "SUPPORTED_PLATFORMS",
    "WEBHOOK_SIGNATURE_VERSION",
    "WebhookSyncConnector",
    "assert_safe_connector_payload",
    "map_collaboration_acl",
    "sign_connector_webhook",
    "sign_sync",
    "validate_source_deeplink",
    "verify_connector_webhook_signature",
]
