#!/usr/bin/env python3
"""Zero-dependency validator for contracts/enterprise-admin-center-contract/v1."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCHEMA = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))
VECTORS = json.loads((ROOT / "vectors.json").read_text(encoding="utf-8"))

FORBIDDEN_SENSITIVE_KEYS = frozenset({
    "confidential_smiles",
    "raw_smiles",
    "api_key",
    "app_secret",
    "access_token",
    "refresh_token",
    "password",
    "cookie",
    "private_key",
})


def _validate_vector(def_name: str, payload: dict) -> list[str]:
    errors: list[str] = []
    defn = SCHEMA["$defs"][def_name]
    for key in payload:
        if key.lower() in FORBIDDEN_SENSITIVE_KEYS:
            errors.append(f"BRIDGE_SENSITIVE_FIELD_LEAK_BLOCKED:{key}")
    if defn.get("additionalProperties") is False:
        allowed = set(defn.get("properties", {}).keys())
        extra = set(payload.keys()) - allowed
        for key in sorted(extra):
            errors.append(f"ADDITIONAL_PROPERTY_FORBIDDEN:{key}")
    for req in defn.get("required", []):
        if req not in payload:
            errors.append(f"MISSING_REQUIRED:{req}")
    props = defn.get("properties", {})
    for key, val in payload.items():
        if key not in props or val is None:
            continue
        spec = props[key]
        if "const" in spec and val != spec["const"]:
            errors.append(f"CONST_MISMATCH:{key}")
        if "enum" in spec and val not in spec["enum"]:
            errors.append(f"ENUM_MISMATCH:{key}:{val}")
        if "pattern" in spec and isinstance(val, str):
            if not re.match(spec["pattern"], val):
                if key == "principal_id":
                    errors.append("MUTABLE_PRINCIPAL_ID_FORBIDDEN")
                else:
                    errors.append(f"PATTERN_MISMATCH:{key}")
        if "minimum" in spec and isinstance(val, int) and val < spec["minimum"]:
            errors.append(f"SLA_TARGET_VIOLATION:{key}")
        if "maximum" in spec and isinstance(val, int) and val > spec["maximum"]:
            errors.append(f"SLA_TARGET_VIOLATION:{key}")

    # Cross-field architectural iron rules
    if def_name == "KnowledgeAsset":
        if payload.get("asset_kind") == "agent_candidate" and payload.get("publication_state") == "published":
            errors.append("LIFECYCLE_AGENT_DIRECT_PUBLISH_FORBIDDEN")
    return errors


def main() -> int:
    failed = 0
    pos_count = len(VECTORS["positive_vectors"])
    neg_count = len(VECTORS["negative_vectors"])
    contracts_count = len(VECTORS["contracts_index"])
    assert contracts_count == 13, f"Expected 13 contracts, got {contracts_count}"

    for vec in VECTORS["positive_vectors"]:
        errs = _validate_vector(vec["def"], vec["payload"])
        if errs:
            print(f"FAIL positive {vec['id']}: {errs}", file=sys.stderr)
            failed += 1

    for vec in VECTORS["negative_vectors"]:
        errs = _validate_vector(vec["def"], vec["payload"])
        expected = vec["expected_error"]
        if not any(expected in e for e in errs):
            print(f"FAIL negative {vec['id']}: expected {expected}, got {errs}", file=sys.stderr)
            failed += 1

    report = {
        "status": "ADMIN_CENTER_CONTRACT_V1_VALIDATED" if failed == 0 else "VALIDATION_FAILED",
        "contract_version": VECTORS["contract_version"],
        "contracts_count": contracts_count,
        "positive": pos_count,
        "negative": neg_count,
        "vectors": pos_count + neg_count,
        "failed": failed,
    }
    print(json.dumps(report, indent=2))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
