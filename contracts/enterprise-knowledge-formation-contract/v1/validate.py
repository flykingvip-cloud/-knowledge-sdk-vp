#!/usr/bin/env python3
"""Pure-stdlib validator and SHA-256 manifest lock for enterprise-knowledge-formation-contract/v1."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCHEMA_PATH = ROOT / 'schemas' / 'ekf-contracts.schema.json'
VECTORS_PATH = ROOT / 'golden_vectors' / 'vectors.json'
MANIFEST_PATH = ROOT / 'manifest.json'

FORBIDDEN_KEYS = frozenset({
    'api_key', 'api_token', 'password', 'passwd', 'bearer_token', 'secret',
    'credential', 'access_token', 'private_key', 'dsn', 'connection_string',
    'jdbc_url', 'authorization', 'app_secret', 'appSecret', 'open_token',
    'openToken', 'cookie', 'cookies', 'raw_sql', 'sql_query', 'db_host',
    'computed_value', 'redacted_unauthorized_count', 'redaction_code',
})

SKIP_NAMES = frozenset({'manifest.json', '__pycache__', '.DS_Store'})


class ContractError(ValueError):
    def __init__(self, code: str, detail: str = ''):
        self.code = code
        super().__init__(f'{code}: {detail}' if detail else code)


def walk_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk_keys(item)


def is_int(value) -> bool:
    return type(value) is int and not isinstance(value, bool)


def resolve_ref(ref: str, root: dict):
    if not ref.startswith('#/'):
        raise ContractError('VALIDATION_ERROR', f'unsupported ref {ref}')
    node = root
    for part in ref[2:].split('/'):
        node = node[part]
    return node


def enforce_invariants(schema_name: str, payload: dict) -> None:
    keys = set(walk_keys(payload))
    bad = keys & FORBIDDEN_KEYS
    if bad:
        raise ContractError('FORBIDDEN_FIELD_DETECTED', ','.join(sorted(bad)))
    if schema_name == 'KnowledgeResourceDiscoveryResponse':
        if payload.get('view_mode') in ('agent', 'end_user') and 'audit_excluded' in payload:
            raise ContractError('SIDE_CHANNEL_VIOLATION', 'audit_excluded forbidden in agent/end_user view')
    if schema_name == 'EnterpriseKnowledgeResource':
        if payload.get('materialization_sink') == 'sink_b_openbot_pointer' and not payload.get('capability_ref'):
            raise ContractError('VALIDATION_ERROR', 'sink_b_openbot_pointer requires capability_ref')


def validate_node(schema: dict, value, root: dict) -> None:
    if '$ref' in schema:
        validate_node(resolve_ref(schema['$ref'], root), value, root)
        return
    expected = schema.get('type')
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        def _ok(t: str) -> bool:
            if t == 'object':
                return isinstance(value, dict)
            if t == 'array':
                return isinstance(value, list)
            if t == 'string':
                return isinstance(value, str)
            if t == 'integer':
                return is_int(value)
            if t == 'number':
                return type(value) in (int, float) and not isinstance(value, bool)
            if t == 'boolean':
                return isinstance(value, bool)
            if t == 'null':
                return value is None
            return False
        if not any(_ok(t) for t in types):
            raise ContractError('VALIDATION_ERROR', f'type mismatch expected {types}')
    if 'const' in schema and value != schema['const']:
        raise ContractError('VALIDATION_ERROR', f'const mismatch {value!r}')
    if 'enum' in schema and value not in schema['enum']:
        raise ContractError('VALIDATION_ERROR', f'enum mismatch {value!r}')
    if is_int(value) or type(value) is float:
        if 'minimum' in schema and value < schema['minimum']:
            raise ContractError('VALIDATION_ERROR', 'below minimum')
        if 'maximum' in schema and value > schema['maximum']:
            raise ContractError('VALIDATION_ERROR', 'above maximum')
    if isinstance(value, str):
        if 'minLength' in schema and len(value) < schema['minLength']:
            raise ContractError('VALIDATION_ERROR', 'string too short')
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            raise ContractError('VALIDATION_ERROR', 'string too long')
        if 'pattern' in schema and re.search(schema['pattern'], value) is None:
            raise ContractError('VALIDATION_ERROR', f'pattern mismatch {schema["pattern"]}')
    if isinstance(value, list):
        if 'minItems' in schema and len(value) < schema['minItems']:
            raise ContractError('VALIDATION_ERROR', 'too few items')
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            raise ContractError('VALIDATION_ERROR', 'too many items')
        if 'items' in schema:
            for item in value:
                validate_node(schema['items'], item, root)
    if isinstance(value, dict):
        props = schema.get('properties') or {}
        req = schema.get('required') or []
        for r in req:
            if r not in value:
                raise ContractError('VALIDATION_ERROR', f'missing required {r}')
        if schema.get('additionalProperties') is False:
            extra = set(value) - set(props)
            if extra:
                raise ContractError('VALIDATION_ERROR', f'unexpected keys {sorted(extra)}')
        for k, v in value.items():
            if k in props:
                validate_node(props[k], v, root)


def validate_payload(root: dict, schema_name: str, payload: dict) -> None:
    enforce_invariants(schema_name, payload)
    defs = root.get('$defs') or {}
    if schema_name not in defs:
        raise ContractError('VALIDATION_ERROR', f'unknown schema {schema_name}')
    validate_node(defs[schema_name], payload, root)


def build_manifest(root: Path = ROOT) -> tuple[dict, str]:
    files = []
    for p in sorted(f for f in root.rglob('*') if f.is_file()):
        rel = p.relative_to(root).as_posix()
        if any(part in SKIP_NAMES or part.startswith('.') for part in p.relative_to(root).parts):
            continue
        if p.suffix in ('.pyc', '.pyo'):
            continue
        files.append({'path': rel, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()})
    payload = {
        'contract_package': 'enterprise-knowledge-formation-contract/v1',
        'algorithm': 'sha256',
        'baseline_pins': {
            'knowledge_sdk_commit': 'f8c41088afc0bcba7a31a302cd1ae7eb68a9526f',
            'openbot_vp_commit': 'e3974e0ba6f820b1a58f2591381cc8c6b614e09d',
        },
        'file_count': len(files),
        'files': files,
    }
    text = json.dumps(payload, indent=2, sort_keys=True) + '\n'
    MANIFEST_PATH.write_text(text, encoding='utf-8')
    return payload, hashlib.sha256(text.encode('utf-8')).hexdigest()


def run_validation() -> dict:
    root = json.loads(SCHEMA_PATH.read_text(encoding='utf-8'))
    pack = json.loads(VECTORS_PATH.read_text(encoding='utf-8'))
    passed = 0
    failed = 0
    pos = 0
    neg = 0
    for vec in pack['vectors']:
        expect = vec['expect']
        if expect == 'accept':
            pos += 1
        else:
            neg += 1
        try:
            validate_payload(root, vec['schema'], vec['payload'])
            actual = 'accept'
            code = None
        except ContractError as exc:
            actual = 'reject'
            code = exc.code
        wanted_code = vec.get('code')
        ok = actual == expect and (wanted_code is None or wanted_code == code)
        if not ok:
            failed += 1
            raise SystemExit(
                f"Vector failed: {vec['id']} expect={expect} actual={actual} code={code} wanted={wanted_code}"
            )
        passed += 1
    manifest, manifest_sha = build_manifest()
    return {
        'status': 'EKF_CONTRACT_V1_VALIDATED',
        'vectors': passed,
        'positive': pos,
        'negative': neg,
        'failed': failed,
        'manifest_file_count': manifest['file_count'],
        'manifest_sha256': manifest_sha,
    }


if __name__ == '__main__':
    print(json.dumps(run_validation(), indent=2, sort_keys=True))
    sys.exit(0)
