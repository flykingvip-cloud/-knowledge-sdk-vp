"""Owner-authorized, isolated nonproduction JSON v2 minimum runtime.

The original eight Wave-2 routes remain, plus official /v2/favorites routes
authorized by AUTH-V21-10A / DEFECT-P1-A02, the Wave-V21-11/12 space bridge,
and Wave-V22-A1 read-only audit/space-kb governance routes (AUTH-V22-PHARMA-UAT-STAGE1-LAUNCH).
Explicit schema upgrade and trusted issuer configuration are required; no startup
migration, jobs endpoint, scheduler or production cutover. /v3 is never mounted here.
"""
from __future__ import annotations
from dataclasses import asdict
import hashlib
import logging
from fastapi import Request
from fastapi.responses import JSONResponse
from ..contracts.models import KnowledgeScope,KnowledgeRef
from ..contracts.uri import parse_uri_v2,build_uri
from ..contracts.v2_json import loads,validate
from ..contracts.policy import PolicyAction
from ..exceptions import ValidationError,PermissionDeniedError,NotFoundError,ConflictError,TamperedExcerptError
from ..storage.migration_v6 import require_v6,version_id
from ..storage.persistent_contracts import PersistentIdempotencyStore
from ..storage import v2_metadata
from .v2_auth import authenticate,current_identity,WireError

logger=logging.getLogger(__name__)

ROUTES=(('POST','/v2/spaces'),('GET','/v2/spaces'),('GET','/v2/spaces/{kb_id}'),
        ('POST','/v2/spaces/{space_id}:freeze'),('POST','/v2/spaces/{space_id}:unfreeze'),
        ('GET','/v2/spaces/{space_id}/members'),('GET','/v2/spaces/{space_id}/kbs'),('POST','/v2/spaces/{space_id}/kbs:bind'),
        ('GET','/v2/assets'),('POST','/v2/assets'),('GET','/v2/assets/{doc_id}'),('POST','/v2/assets/{doc_id}:rollback'),
        ('POST','/v2/retrieval:search'),('POST','/v2/citations:verify'),
        ('POST','/v2/learning:feedback'),('GET','/v2/learning:stats'),
        ('GET','/v2/audit/events'),
        ('PUT','/v2/favorites/{asset_id}'),('DELETE','/v2/favorites/{asset_id}'),('GET','/v2/favorites'),
        ('GET','/v2/spaces/{space_id}/wiki/index'),('POST','/v2/spaces/{space_id}/wiki:compile'),
        ('POST','/v2/wiki:ask'),('POST','/v2/spaces/{space_id}/wiki:archive'),
        ('POST','/v2/spaces/{space_id}/wiki:lint'))

_PHARMA_RD_STAGES=frozenset({'target_discovery','preclinical','cmc','clinical','ind_nda','qa_gxp'})
_PHARMA_CONFIDENTIALITY_TIERS=frozenset({'internal','confidential','restricted_gxp'})
_FREEZE_ADMIN_ROLES=frozenset({'admin','org_admin','enterprise_admin','tenant_admin','platform_admin','compliance_officer','compliance','qa_compliance','owner'})
_VALID_ACTOR_TYPES=frozenset({'HUMAN','HUMAN_CONFIRMED_AGENT','SYSTEM'})
_PRIVATE_HOST_SUFFIXES=('.internal','.local','.vpc','.corp','.lan','.svc','.cluster.local')


def _is_private_vpc_endpoint(url):
    """Return True only if URL targets loopback, RFC1918/private IP, or private VPC DNS."""
    import ipaddress
    from urllib.parse import urlsplit
    if not isinstance(url,str) or not url.strip():
        return False
    parsed=urlsplit(url.strip())
    host=(parsed.hostname or '').strip().lower().rstrip('.')
    if not host:
        return False
    if host in ('localhost','localhost.localdomain'):
        return True
    try:
        ip=ipaddress.ip_address(host)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        pass
    return any(host.endswith(suffix) for suffix in _PRIVATE_HOST_SUFFIXES)


def _is_public_remote_service(service):
    """Fail-closed check: return True if an embedder/LLM client routes to a non-VPC public endpoint."""
    if service is None:
        return False
    if getattr(service,'is_public',False) is True:
        return True
    endpoint=getattr(service,'endpoint',None) or getattr(service,'base_url',None)
    if endpoint is None:
        return False
    if getattr(service,'vpc_private',False) is True and _is_private_vpc_endpoint(str(endpoint)):
        return False
    return not _is_private_vpc_endpoint(str(endpoint))


def _extract_ip_policy(payload):
    """Extract (ip_classification, llm_channel_policy) from top-level or metadata dict."""
    meta=payload.get('metadata') if isinstance(payload,dict) else None
    meta=meta if isinstance(meta,dict) else {}
    raw_ip=(payload.get('ipClassification') or payload.get('ip_classification')
            or meta.get('ipClassification') or meta.get('ip_classification') or '') if isinstance(payload,dict) else ''
    raw_policy=(payload.get('llmChannelPolicy') or payload.get('llm_channel_policy')
                or meta.get('llmChannelPolicy') or meta.get('llm_channel_policy') or '') if isinstance(payload,dict) else ''
    ip_cls=str(raw_ip).strip().upper()
    policy=str(raw_policy).strip().upper()
    if ip_cls=='CONFIDENTIAL_IP' and not policy:
        policy='PRIVATE_VPC_ONLY'
    return ip_cls,policy


def _requires_private_vpc(ip_classification,llm_channel_policy):
    return (str(ip_classification or '').strip().upper()=='CONFIDENTIAL_IP'
            or str(llm_channel_policy or '').strip().upper()=='PRIVATE_VPC_ONLY')


def _enforce_vpc_boundary(client,ip_classification,llm_channel_policy):
    """Fail-closed guard: CONFIDENTIAL_IP / PRIVATE_VPC_ONLY must never route to public Embedding/LLM."""
    if not _requires_private_vpc(ip_classification,llm_channel_policy):
        return
    if _is_public_remote_service(getattr(client,'embedder',None)):
        raise WireError(403,'VPC_BOUNDARY_VIOLATION')
    if _is_public_remote_service(getattr(client,'llm_client',None)):
        raise WireError(403,'VPC_BOUNDARY_VIOLATION')


def _try_nexpharma_authenticate(request,body,secret,fallback_secrets,replay_store):
    """Verify NexPharma Live Proxy 6-line HMAC-SHA256 signature.

    Signing payload (exact match with NexPharma knowledgeGateway.ts):
      METHOD\\nPATH\\nTIMESTAMP\\nNONCE\\nACTOR\\nSHA256_HEX(BODY)
    Returns a dict on valid signature, None if signature does not match (so caller
    can preserve standard v2 WireError), or raises WireError(401, 'REPLAY_DETECTED')
    when a validly signed NexPharma nonce is replayed.
    """
    import hmac
    import time
    from urllib.parse import unquote
    from ..contracts.models import Actor
    from ..contracts.policy import Purpose
    from .auth import _validate_secrets

    headers=request.headers
    if headers.get('authorization'):
        return None
    names=[k.lower() for k,_ in headers.items() if k.lower().startswith('x-kb-') or k.lower() in ('x-tenant-id','x-request-id','idempotency-key','authorization')]
    if len(names)!=len(set(names)):
        return None
    raw_actor=headers.get('x-kb-actor','')
    stamp=headers.get('x-kb-timestamp','')
    nonce=headers.get('x-kb-nonce','')
    sig=headers.get('x-kb-signature','')
    tenant_id=headers.get('x-tenant-id','')
    request_id=headers.get('x-request-id','')
    if not (raw_actor and stamp and nonce and sig and tenant_id and request_id):
        return None
    if tenant_id!=tenant_id.strip() or any(ord(c)<32 for c in tenant_id):
        return None
    if request_id!=request_id.strip() or any(ord(c)<32 for c in request_id):
        return None
    try:
        if len(raw_actor)>512 or not (16<=len(nonce)<=128) or abs(time.time()-int(stamp))>300:
            return None
        target=request.scope.get('raw_path',request.url.path.encode()).decode('ascii')+('?'+request.url.query if request.url.query else '')
        body_hash=hashlib.sha256(body).hexdigest()
        signing_payload=f'{request.method.upper()}\n{target}\n{stamp}\n{nonce}\n{raw_actor}\n{body_hash}'.encode('utf-8')
        valid=False
        for key in _validate_secrets(secret,fallback_secrets):
            valid=hmac.compare_digest(hmac.new(key.encode('utf-8'),signing_payload,hashlib.sha256).hexdigest(),sig.lower()) | valid
        if not valid:
            return None
    except (ValueError,TypeError,UnicodeError,ValidationError):
        return None

    now=time.time()
    recorded=(replay_store.check_and_record_for_org(tenant_id,nonce,601,now=now)
              if hasattr(replay_store,'check_and_record_for_org')
              else replay_store.check_and_record(nonce,601,now=now))
    if not recorded:
        raise WireError(401,'REPLAY_DETECTED')

    actor_name=unquote(raw_actor).strip() or raw_actor
    raw_role=unquote(headers.get('x-openbot-role','')).strip()
    role_lower=raw_role.lower()
    if role_lower in ('member','viewer','read_only'):
        roles=();org_roles=()
    else:
        roles=('admin','compliance_officer');org_roles=('admin','compliance_officer')
    actor=Actor(
        user_id=actor_name,
        org_id=tenant_id,
        roles=roles,
        department_ids=('dept_rd',),
        org_roles=org_roles,
        managed_department_ids=('dept_rd',) if 'admin' in org_roles else (),
        clearance_level='confidential',
        policy_generation='1',
        session_id=request_id,
    )
    raw_actor_type=unquote(headers.get('x-actor-type','')).strip().upper()
    actor_type=raw_actor_type if raw_actor_type in _VALID_ACTOR_TYPES else 'HUMAN'
    agent_id=unquote(headers.get('x-kb-agent','')).strip() or 'nexpharma-workbench'
    raw_purpose=unquote(headers.get('x-kb-purpose','')).strip() or 'pharma_rd_execution'
    trace_id=unquote(headers.get('x-trace-id','')).strip() or request_id
    sig_meaning=unquote(headers.get('x-signature-meaning','')).strip()
    return dict(
        actor=actor,
        tenant_id=tenant_id,
        request_id=request_id,
        actor_name=actor_name,
        actor_type=actor_type,
        agent_id=agent_id,
        purpose_raw=raw_purpose,
        purpose=Purpose.READ,
        role=raw_role or '研发评审负责人',
        trace_id=trace_id,
        signature_meaning=sig_meaning,
    )


def seed_nexpharma_spaces(client,tenant_id='pharma-demo-tenant'):
    """Idempotently seed canonical NexPharma pipeline spaces (SPC-KRAS-G12D, SPC-TYK2-JH2)."""
    from ..contracts.models import Actor
    from ..contracts.identity import IdentityPrincipal
    from ..storage.migration_v6 import schema_version
    admin_id='nexpharma-bootstrap'
    client.store.upsert_principal(
        IdentityPrincipal(
            tenant_id,
            admin_id,
            org_roles=('admin','compliance_officer'),
            department_ids=('dept_rd',),
            clearance_level='confidential',
        )
    )
    actor=Actor(
        user_id=admin_id,
        org_id=tenant_id,
        roles=('admin','compliance_officer'),
        department_ids=('dept_rd',),
        org_roles=('admin','compliance_officer'),
        managed_department_ids=('dept_rd',),
        clearance_level='confidential',
        policy_generation='1',
    )
    specs=(
        dict(
            kb_id='SPC-KRAS-G12D',
            name='PRJ-KRAS-G12D · KRAS G12D 变构抑制剂管线',
            pipeline_code='PRJ-KRAS-G12D',
            indication='胰腺癌 / 结直肠癌 (KRAS G12D 实体瘤)',
            rd_stage='preclinical',
            confidentiality_tier='restricted_gxp',
        ),
        dict(
            kb_id='SPC-TYK2-JH2',
            name='PRJ-TYK2-JH2 · TYK2 JH2 假激酶变构抑制剂管线',
            pipeline_code='PRJ-TYK2-JH2',
            indication='中重度斑块型银屑病 / 自身免疫疾病',
            rd_stage='target_discovery',
            confidentiality_tier='confidential',
        ),
    )
    engine=None
    if schema_version(client.store)==7:
        from ..storage.schema_v7 import SchemaV7
        engine=SchemaV7(client.store)
    created=[]
    for spec in specs:
        try:
            existing=client.store.get_kb(spec['kb_id'])
            if existing.org_id==tenant_id:
                continue
        except NotFoundError:
            pass
        kb=client.create_kb(
            actor,
            spec['name'],
            'team',
            spec['kb_id'],
            space_type='department',
            owner_department_id='dept_rd',
            owner_user_id=admin_id,
            governance_tier='l1_agile',
        )
        meta={
            'industry_module':'pharma_rd',
            'pharma':{
                'pipeline_code':spec['pipeline_code'],
                'project_id':spec['pipeline_code'],
                'indication':spec['indication'],
                'rd_stage':spec['rd_stage'],
                'confidentiality_tier':spec['confidentiality_tier'],
                'compliance_freeze':False,
            },
        }
        v2_metadata.set_current(
            client.store,
            tenant_id,
            kb.kb_id,
            dict(
                description=spec['indication'],
                tags=['pharma_rd',spec['pipeline_code']],
                status='active',
                metadata=meta,
                created_at='2026-12-04T00:00:00Z',
                updated_at='2026-12-04T00:00:00Z',
            ),
        )
        if engine is not None:
            mirror_created_v2_space_into_v7(
                engine,
                tenant_id,
                dict(kb_id=kb.kb_id,space_type='department',status='active'),
                admin_id,
                admin_id,
            )
        created.append(kb.kb_id)
    return created


def _validate_pharma_space_metadata(payload):
    """Sync-V23-1: validate metadata.pharma when metadata.industry_module == 'pharma_rd'."""
    import re
    meta=payload.get('metadata')
    if not isinstance(meta,dict) or meta.get('industry_module')!='pharma_rd':
        return
    pharma=meta.get('pharma')
    if type(pharma) is not dict:
        raise ValidationError('metadata.pharma object is required for pharma_rd')
    pipeline_code=pharma.get('pipeline_code')
    if type(pipeline_code) is not str or not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{1,63}',pipeline_code):
        raise ValidationError('invalid metadata.pharma.pipeline_code')
    indication=pharma.get('indication')
    if type(indication) is not str or not 1<=len(indication.strip())<=120:
        raise ValidationError('invalid metadata.pharma.indication')
    rd_stage=pharma.get('rd_stage')
    if type(rd_stage) is not str or rd_stage not in _PHARMA_RD_STAGES:
        raise ValidationError('invalid metadata.pharma.rd_stage')
    tier=pharma.get('confidentiality_tier')
    if type(tier) is not str or tier not in _PHARMA_CONFIDENTIALITY_TIERS:
        raise ValidationError('invalid metadata.pharma.confidentiality_tier')
    if 'compliance_freeze' in pharma:
        if pharma['compliance_freeze'] is not False:
            raise ValidationError('compliance_freeze must be false on space creation')
    else:
        pharma['compliance_freeze']=False


def _is_space_compliance_frozen(store,org_id,kb_id):
    try:
        cur=v2_metadata.current(store,org_id,kb_id)
    except NotFoundError:
        return False
    meta=cur.get('metadata') if isinstance(cur,dict) else None
    if not isinstance(meta,dict):
        return False
    pharma=meta.get('pharma')
    if isinstance(pharma,dict) and pharma.get('compliance_freeze') is True:
        return True
    return meta.get('compliance_freeze') is True


def _append_compliance_audit(store,actor,ctx,request_id,*,action,space_id,decision_effect,reason_code,reason='',doc_id=''):
    import uuid
    from datetime import datetime,timezone
    from ..contracts.audit import AuditEvent
    from ..contracts.policy import Purpose
    now_iso=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    agent_id=getattr(ctx.get('agent'),'agent_id','') if isinstance(ctx,dict) else ''
    event=AuditEvent(
        event_id=f'evt-{uuid.uuid4().hex[:16]}',
        org_id=actor.org_id,
        seq_no=0,
        prev_hash='0'*64,
        event_hash='0'*64,
        occurred_at=now_iso,
        actor_id=actor.user_id,
        agent_id=agent_id or '',
        action=action,
        purpose=Purpose.READ,
        resource_uri=f'kb://{actor.org_id}/{space_id}',
        doc_id=doc_id or '',
        decision_effect=decision_effect,
        reason_code=reason_code,
        policy_generation=str(getattr(actor,'policy_generation',0) or 0),
        request_id=request_id or '',
        details={'excerpt_hash':hashlib.sha256((reason or '').encode('utf-8')).hexdigest(),'count':len(reason or '')},
    )
    store.append_audit_event(event)
    return now_iso

# Official seven-key X-V21-* tracing headers (AIExecutionTraceContext.headers()).
V21_HEADER_TO_KEY=(
    ('x-v21-tenant-id','tenant_id'),
    ('x-v21-user-id','user_id'),
    ('x-v21-agent-id','agent_id'),
    ('x-v21-trace-id','trace_id'),
    ('x-v21-run-id','run_id'),
    ('x-v21-plan-id','plan_id'),
    ('x-v21-policy-generation','policy_generation'),
)


def extract_v21_keys(headers):
    keys={}
    for header,key in V21_HEADER_TO_KEY:
        value=headers.get(header)
        if value is None or value=='':
            continue
        keys[key]=value
    return keys


V21_TRACE_DETAIL_KEYS=(
    'tenant_id','user_id','agent_id','trace_id','run_id','plan_id','policy_generation',
    'path','method','request_id','decision','http_status','reason_code','detail',
    'actor_type','signature_meaning','security_event_schema','space_id','event_id',
    'event_type','target_id','summary','snapshot_ref','role','policy_decision',
)
_V21_LEAK_RE=__import__('re').compile(r'(?i)(password\s*=|passwd\s*=|postgres(?:ql)?://[^/\s]*:|dsn\s*=)')


def v21_trace_enabled(path):
    return (path.startswith('/v2/spaces') or path.startswith('/v2/favorites')
            or path.startswith('/v2/assets') or path.startswith('/v2/wiki')
            or path in ('/v2/retrieval:search','/v2/citations:verify','/v2/learning:feedback','/v2/learning:stats'))


def redact_v21_trace_payload(payload):
    """Keep official 7 keys plus dual-track audit fields; never store DSN/password material."""
    redacted={}
    for key in V21_TRACE_DETAIL_KEYS:
        if key not in payload:
            continue
        value=payload[key]
        if key=='http_status':
            if value in (200,201,403,409) and type(value) is int:
                redacted[key]=value
            continue
        if type(value) is not str:
            continue
        if key in ('detail','summary') and _V21_LEAK_RE.search(value):
            redacted[key]='[redacted]'
        else:
            redacted[key]=value[:200] if key=='detail' else value
    return redacted


def _insert_security_event_row(store,tenant,at,kind,detail):
    if hasattr(store,'_pg'):
        previous=getattr(store,'_tenant',None)
        if previous!=tenant:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(tenant,))
        store._execute('INSERT INTO ks_v7_security_event(tenant_id, at, kind, detail) VALUES(%s,%s,%s,%s)',
                       (tenant,at,kind,detail))
        if previous!=tenant:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(previous or '',))
    else:
        store._execute('INSERT INTO ks_v7_security_event(tenant_id, at, kind, detail) VALUES(?,?,?,?)',
                       (tenant,at,kind,detail))


def _insert_v21_trace_row(store,tenant,at,detail):
    _insert_security_event_row(store,tenant,at,'v21_trace',detail)


def _insert_security_event_independent(store,tenant,at,kind,detail):
    """Commit one ks_v7_security_event row on a connection that is not the business transaction."""
    if hasattr(store,'_pg'):
        params=None
        try:
            info=getattr(store.db,'info',None)
            getter=getattr(info,'get_parameters',None) if info is not None else None
            if getter is not None:
                params=dict(getter())
        except Exception:
            params=None
        if not params:
            _insert_security_event_row(store,tenant,at,kind,detail)
            return
        conn=None
        try:
            conn=store._pg.connect(**params,autocommit=True,connect_timeout=10)
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.current_org_id',%s,true)",(tenant,))
                    cur.execute('INSERT INTO ks_v7_security_event(tenant_id, at, kind, detail) VALUES(%s,%s,%s,%s)',
                                (tenant,at,kind,detail))
        finally:
            if conn is not None:
                conn.close()
        return
    # SQLite allows only one IMMEDIATE writer. The official deny path runs
    # after runtime_transaction() has rolled back, so a new autocommit
    # insert on the same store is an independent transaction. A second
    # connection would block on the still-open business write lock.
    _insert_security_event_row(store,tenant,at,kind,detail)


def _insert_v21_trace_independent(store,tenant,at,detail):
    _insert_security_event_independent(store,tenant,at,'v21_trace',detail)


def _persist_dual_track_event(store,tenant_id,payload,*,kind='ks_v7_security_event',independent=False):
    """Persist dual-track audit metadata into ks_v7_security_event on schema v7."""
    from ..storage.migration_v6 import schema_version
    if schema_version(store)!=7:
        return
    import json,time
    clean=redact_v21_trace_payload(payload)
    encoded=json.dumps(clean,sort_keys=True,separators=(',',':'),ensure_ascii=False)
    at=int(time.time())
    if independent:
        _insert_security_event_independent(store,tenant_id,at,kind,encoded)
    else:
        _insert_security_event_row(store,tenant_id,at,kind,encoded)


def _append_nexpharma_audit(store,actor,*,action,space_id,event_type,http_status,target_id,summary,
                            snapshot_ref='',request_id='',trace_id='',actor_type='HUMAN',
                            agent_id='nexpharma-workbench',signature_meaning='',role='研发评审负责人',
                            purpose='pharma_rd_governance',policy_decision='ALLOW',doc_id='',
                            security_event=False,independent_security=False):
    """Append hash-chained AuditEvent AND dual-track ks_v7_security_event metadata."""
    import uuid
    from datetime import datetime,timezone
    from ..contracts.audit import AuditEvent
    from ..contracts.policy import DecisionEffect,Purpose
    now_iso=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    event_id=f'evt-{uuid.uuid4().hex[:16]}'
    effect=DecisionEffect.DENY if http_status in (403,409) else DecisionEffect.ALLOW
    reason_code=event_type
    if http_status==409:
        reason_code='SPACE_COMPLIANCE_FROZEN'
    elif http_status==403 and event_type=='VPC_BOUNDARY_VIOLATION':
        reason_code='VPC_BOUNDARY_VIOLATION'
    audit_obj=AuditEvent(
        event_id=event_id,
        org_id=actor.org_id,
        seq_no=0,
        prev_hash='0'*64,
        event_hash='0'*64,
        occurred_at=now_iso,
        actor_id=actor.user_id,
        agent_id=agent_id or 'nexpharma-workbench',
        action=action,
        purpose=Purpose.READ,
        resource_uri=f'kb://{actor.org_id}/{space_id}',
        doc_id=doc_id or '',
        decision_effect=effect,
        reason_code=reason_code,
        policy_generation=str(getattr(actor,'policy_generation',1) or 1),
        request_id=request_id or '',
        details={'excerpt_hash':hashlib.sha256((summary or '').encode('utf-8')).hexdigest(),'count':len(summary or '')},
    )
    stored=store.append_audit_event(audit_obj)
    is_sec=bool(security_event or http_status in (403,409))
    sec_payload={
        'event_id':stored.event_id,
        'tenant_id':actor.org_id,
        'user_id':actor.user_id,
        'space_id':space_id,
        'event_type':event_type,
        'http_status':http_status,
        'target_id':target_id or space_id,
        'summary':summary,
        'snapshot_ref':snapshot_ref or '',
        'role':role or '研发评审负责人',
        'trace_id':trace_id or request_id or stored.event_id,
        'request_id':request_id or '',
        'actor_type':actor_type if actor_type in _VALID_ACTOR_TYPES else 'HUMAN',
        'agent_id':agent_id or 'nexpharma-workbench',
        'policy_decision':policy_decision,
        'decision':'deny' if http_status in (403,409) else 'allow',
        'reason_code':reason_code,
        'security_event_schema':'ks_v7_security_event',
    }
    if signature_meaning:
        sec_payload['signature_meaning']=signature_meaning
    _persist_dual_track_event(store,actor.org_id,sec_payload,kind='ks_v7_security_event',independent=independent_security)
    dto=_nexpharma_audit_dto(stored,sec_payload,force_security_schema=is_sec)
    return stored,dto


def _nexpharma_audit_dto(event,sec_meta=None,*,force_security_schema=False):
    meta=sec_meta if isinstance(sec_meta,dict) else {}
    space_id=meta.get('space_id') or (event.resource_uri.rsplit('/',1)[-1] if '/' in (event.resource_uri or '') else '')
    project_id=space_id.replace('SPC-','PRJ-',1) if space_id.startswith('SPC-') else space_id
    http_status=meta.get('http_status')
    if not isinstance(http_status,int):
        if event.reason_code=='SPACE_COMPLIANCE_FROZEN':
            http_status=409
        elif event.decision_effect.value=='deny':
            http_status=403
        else:
            http_status=200
    event_type=meta.get('event_type') or event.action
    policy_decision=meta.get('policy_decision') or (
        'DENY_FROZEN_409' if http_status==409 else ('DENY_AUTH_403' if http_status==403 else 'ALLOW')
    )
    actor_type=meta.get('actor_type') or 'HUMAN'
    agent_id=meta.get('agent_id') or event.agent_id or 'nexpharma-workbench'
    trace_id=meta.get('trace_id') or event.request_id or event.event_id
    v21_trace={
        'tenant_id':event.org_id,
        'space_id':space_id,
        'pipeline_code':project_id,
        'snap_id':meta.get('snapshot_ref') or '',
        'kb_snapshot_version':'kb-v7.live',
        'trace_id':trace_id,
        'actor':event.actor_id,
        'actor_type':actor_type,
        'agent':agent_id,
        'agent_id':agent_id,
        'purpose':meta.get('purpose') or 'pharma_rd_governance',
        'request_id':event.request_id or '',
        'policy_decision':policy_decision,
    }
    if meta.get('signature_meaning'):
        v21_trace['signature_meaning']=meta['signature_meaning']
    if force_security_schema or meta.get('security_event_schema')=='ks_v7_security_event' or http_status in (403,409):
        v21_trace['security_event_schema']='ks_v7_security_event'
    return {
        'event_id':event.event_id,
        'space_id':space_id,
        'project_id':project_id,
        'actor':event.actor_id,
        'role':meta.get('role') or 'OpenBot SSO',
        'event_type':event_type,
        'http_status':http_status,
        'target_id':meta.get('target_id') or event.doc_id or space_id or 'SYSTEM',
        'summary':meta.get('summary') or f'{event.action} ({event.reason_code})',
        'snapshot_ref':meta.get('snapshot_ref') or '',
        'timestamp':event.occurred_at,
        'prev_hash':event.prev_hash,
        'entry_hash':event.event_hash,
        'actor_type':actor_type,
        'agent_id':agent_id,
        'trace_id':trace_id,
        **({'signature_meaning':meta['signature_meaning']} if meta.get('signature_meaning') else {}),
        **({'security_event_schema':'ks_v7_security_event'} if 'security_event_schema' in v21_trace else {}),
        'v21_trace':v21_trace,
    }


def _nexpharma_space_dto(client,org_id,kb):
    try:
        fields=v2_metadata.current(client.store,org_id,kb.kb_id)
    except NotFoundError:
        fields={}
    meta=fields.get('metadata') if isinstance(fields,dict) and isinstance(fields.get('metadata'),dict) else {}
    pharma=meta.get('pharma') if isinstance(meta.get('pharma'),dict) else {}
    space_id=kb.kb_id
    pipeline_code=pharma.get('pipeline_code') or (space_id.replace('SPC-','PRJ-',1) if space_id.startswith('SPC-') else space_id)
    project_id=pharma.get('project_id') or pipeline_code
    frozen=bool(pharma.get('compliance_freeze',meta.get('compliance_freeze',False)))
    asset_count=sum(1 for d in client.store.list_documents(org_id) if d.kb_id==kb.kb_id and not d.archived)
    return {
        'space_id':space_id,
        'kb_id':kb.kb_id,
        'project_id':project_id,
        'pipeline_code':pipeline_code,
        'name':kb.name,
        'indication':pharma.get('indication') or fields.get('description','') or '未标注适应症',
        'rd_stage':pharma.get('rd_stage') or 'Lead Optimization',
        'kb_ids':[kb.kb_id],
        'frozen':frozen,
        'compliance_freeze':frozen,
        'freeze_reason':pharma.get('freeze_reason') if frozen else None,
        'frozen_at':pharma.get('freeze_updated_at') if frozen else None,
        'frozen_by':pharma.get('freeze_updated_by') if frozen else None,
        'asset_count':asset_count,
        'metadata':meta,
    }


def _nexpharma_asset_dto(client,doc,*,version_obj=None,chunks=None,score=None):
    ver=version_obj
    if ver is None:
        try:
            ver=client.store.get_version(doc.doc_id,doc.current_version)
        except NotFoundError:
            ver=None
    if chunks is None and ver is not None:
        try:
            chunks=client.store.get_chunks(doc.doc_id,ver.version)
        except NotFoundError:
            chunks=[]
    chunks=list(chunks or [])
    first_chunk=chunks[0] if chunks else None
    full_text=ver.text if ver is not None else (first_chunk.text if first_chunk else '')
    chunk_id=first_chunk.chunk_id if first_chunk else 'chunk-01'
    chunk_text=first_chunk.text if first_chunk else full_text
    sha256_hex=hashlib.sha256(chunk_text.encode('utf-8')).hexdigest()
    meta=dict(doc.metadata) if isinstance(doc.metadata,dict) else {}
    ip_cls,llm_policy=_extract_ip_policy({'metadata':meta})
    if not ip_cls:
        ip_cls='INTERNAL'
    if not llm_policy:
        llm_policy='PRIVATE_VPC_ONLY' if ip_cls=='CONFIDENTIAL_IP' else 'STANDARD'
    ver_num=ver.version if ver is not None else doc.current_version
    ver_label=f'v{ver_num}.0'
    canonical_uri=build_uri(doc.org_id,doc.doc_id,ver_num,chunk_id)
    project_id=doc.kb_id.replace('SPC-','PRJ-',1) if doc.kb_id.startswith('SPC-') else doc.kb_id
    dto={
        'doc_id':doc.doc_id,
        'space_id':doc.kb_id,
        'project_id':project_id,
        'kb_id':doc.kb_id,
        'version':ver_label,
        'version_number':ver_num,
        'category':meta.get('category','DMTA 决策快照'),
        'title':doc.title,
        'molecule_ids':list(meta.get('moleculeIds') or meta.get('molecule_ids') or []),
        'snapshot_ref':meta.get('snapshotRef') or meta.get('snapshot_ref') or 'SNAP-AUTO',
        'author':meta.get('author') or (ver.author_id if ver is not None else doc.owner_id),
        'created_at':ver.created_at if ver is not None else '',
        'excerpt':full_text[:220],
        'full_text':full_text,
        'chunk_id':chunk_id,
        'sha256':sha256_hex,
        'canonical_uri':canonical_uri,
        'uri':canonical_uri,
        'ip_classification':ip_cls,
        'llm_channel_policy':llm_policy,
        'smiles_redacted':bool(meta.get('smiles_redacted',False)),
        'metadata':meta,
    }
    if score is not None:
        dto['score']=score
    return dto


def _load_security_event_map(store,tenant_id):
    """Load ks_v7_security_event metadata keyed by event_id for the tenant."""
    from ..storage.migration_v6 import schema_version
    if schema_version(store)!=7:
        return {}
    import json
    sql="SELECT detail FROM ks_v7_security_event WHERE tenant_id=? AND kind='ks_v7_security_event' ORDER BY seq"
    if hasattr(store,'_pg'):
        previous=getattr(store,'_tenant',None)
        if previous!=tenant_id:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(tenant_id,))
        rows=store._execute(sql.replace('?','%s'),(tenant_id,))
        if previous!=tenant_id:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(previous or '',))
    else:
        rows=store._execute(sql,(tenant_id,))
    mapping={}
    for (raw,) in rows:
        try:
            data=json.loads(raw)
        except (TypeError,ValueError):
            continue
        if isinstance(data,dict) and data.get('event_id'):
            mapping[data['event_id']]=data
    return mapping


def _list_nexpharma_audit_events(store,tenant_id,filters):
    from ..audit.ledger import verify_audit_chain
    report=verify_audit_chain(store,tenant_id)
    sec_map=_load_security_event_map(store,tenant_id)
    raw_events=store.list_audit_events(tenant_id,limit=1000)
    dtos=[]
    for ev in reversed(raw_events):
        dto=_nexpharma_audit_dto(ev,sec_map.get(ev.event_id))
        if filters.get('space_id') and dto.get('space_id')!=filters['space_id']:
            continue
        if filters.get('user_id') and dto.get('actor')!=filters['user_id']:
            continue
        if filters.get('agent_id') and dto.get('agent_id')!=filters['agent_id']:
            continue
        if filters.get('trace_id') and dto.get('trace_id')!=filters['trace_id']:
            continue
        if filters.get('http_status') is not None and dto.get('http_status')!=filters['http_status']:
            continue
        if filters.get('decision') is not None:
            dec='deny' if dto.get('http_status') in (403,409) else 'allow'
            if dec!=filters['decision']:
                continue
        dtos.append(dto)
    total=len(dtos)
    start=filters['offset']
    return report.valid,dtos[start:start+filters['limit']],total


def persist_v21_trace(store,actor,headers,path,method,request_id,*,decision=None,http_status=None,reason_code=None,detail=None,independent=False):
    """Persist the official 7 keys into ks_v7_security_event when complete.

    No-ops on schema v6 (table does not exist) or when any of the 7 headers
    is missing. Raw X-V21-* values are never treated as authorization.
    When independent=True, the insert is committed on a separate connection
    or a new transaction so a later business rollback cannot swallow it.
    """
    keys=extract_v21_keys(headers)
    if len(keys)!=7 or actor is None:
        return
    from ..storage.migration_v6 import schema_version
    if schema_version(store)!=7:
        return
    import json,time
    payload=dict(keys,path=path,method=method,request_id=request_id or '')
    if decision is not None:
        payload['decision']=decision
    if http_status is not None:
        payload['http_status']=http_status
    if reason_code is not None:
        payload['reason_code']=reason_code
    if detail is not None:
        payload['detail']=detail if type(detail) is str else '[redacted]'
    encoded=json.dumps(redact_v21_trace_payload(payload),sort_keys=True,separators=(',',':'))
    tenant=actor.org_id
    at=int(time.time())
    if independent:
        _insert_v21_trace_independent(store,tenant,at,encoded)
    else:
        _insert_v21_trace_row(store,tenant,at,encoded)


def _parse_audit_time(value):
    if type(value) is not str or not value or len(value)>64:
        raise ValidationError()
    if value.isdigit() and len(value)<=12:
        return int(value)
    from datetime import datetime
    text=value[:-1]+'+00:00' if value.endswith('Z') else value
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except ValueError:
        raise ValidationError() from None


def parse_audit_event_query(request):
    raw=request.query_params
    names=list(raw.keys())
    if len(names)!=len(set(names)):
        raise ValidationError()
    allowed={'user_id','agent_id','decision','trace_id','space_id','since','until','limit','offset','path_prefix','method','http_status'}
    if set(names)-allowed:
        raise ValidationError()
    def token(name,maximum=128):
        if name not in raw:
            return None
        value=raw[name]
        if type(value) is not str or not value or len(value)>maximum or any(ord(c)<32 for c in value):
            raise ValidationError()
        return value
    user_id=token('user_id')
    agent_id=token('agent_id')
    space_id=token('space_id')
    decision=token('decision',16)
    if decision is not None and decision not in ('allow','deny'):
        raise ValidationError()
    trace_id=token('trace_id')
    since=until=None
    if 'since' in raw:
        since=_parse_audit_time(raw['since'])
    if 'until' in raw:
        until=_parse_audit_time(raw['until'])
    if since is not None and until is not None and until<since:
        raise ValidationError()
    limit=50
    if 'limit' in raw:
        if not raw['limit'].isdigit() or len(raw['limit'])>3:
            raise ValidationError()
        limit=int(raw['limit'])
        if limit<1 or limit>200:
            raise ValidationError()
    offset=0
    if 'offset' in raw:
        if not raw['offset'].isdigit() or len(raw['offset'])>7:
            raise ValidationError()
        offset=int(raw['offset'])
    path_prefix=token('path_prefix')
    if path_prefix is not None and (not path_prefix.startswith('/') or len(path_prefix)>128):
        raise ValidationError()
    method=token('method',16)
    if method is not None and method not in ('GET','POST','PUT','DELETE'):
        raise ValidationError()
    http_status=None
    if 'http_status' in raw:
        if raw['http_status'] not in ('200','201','403','409'):
            raise ValidationError()
        http_status=int(raw['http_status'])
    return dict(user_id=user_id,agent_id=agent_id,space_id=space_id,decision=decision,trace_id=trace_id,since=since,until=until,limit=limit,offset=offset,path_prefix=path_prefix,method=method,http_status=http_status)


def list_v21_audit_events(store,tenant_id,filters):
    """Return redacted 7-key v21_trace rows for the current tenant only."""
    from ..storage.migration_v6 import schema_version
    if schema_version(store)!=7:
        return [],0
    sql="SELECT at, detail FROM ks_v7_security_event WHERE tenant_id=? AND kind='v21_trace'"
    args=[tenant_id]
    if filters['since'] is not None:
        sql+=' AND at>=?';args.append(filters['since'])
    if filters['until'] is not None:
        sql+=' AND at<=?';args.append(filters['until'])
    sql+=' ORDER BY seq'
    if hasattr(store,'_pg'):
        previous=getattr(store,'_tenant',None)
        if previous!=tenant_id:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(tenant_id,))
        rows=store._execute(sql.replace('?','%s'),tuple(args))
        if previous!=tenant_id:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(previous or '',))
    else:
        rows=store._execute(sql,tuple(args))
    import json
    items=[]
    for at,raw in rows:
        try:
            payload=json.loads(raw)
        except (TypeError,ValueError):
            continue
        if type(payload) is not dict:
            continue
        event=redact_v21_trace_payload(payload)
        event['at']=at
        if filters['user_id'] is not None and event.get('user_id')!=filters['user_id']:
            continue
        if filters['agent_id'] is not None and event.get('agent_id')!=filters['agent_id']:
            continue
        if filters.get('space_id') is not None and event.get('space_id')!=filters['space_id']:
            continue
        if filters['trace_id'] is not None and event.get('trace_id')!=filters['trace_id']:
            continue
        if filters['decision'] is not None:
            decision=event.get('decision')
            if decision is None and event.get('http_status')==200:
                decision='allow'
            if decision!=filters['decision']:
                continue
        if filters.get('path_prefix') is not None and not str(event.get('path') or '').startswith(filters['path_prefix']):
            continue
        if filters.get('method') is not None and event.get('method')!=filters['method']:
            continue
        if filters.get('http_status') is not None and event.get('http_status')!=filters['http_status']:
            continue
        items.append(event)
    total=len(items)
    start=filters['offset']
    return items[start:start+filters['limit']],total



V7_TO_V2_SPACE = {
    'enterprise': ('enterprise_public', 'enterprise'),
    'team': ('department', 'team'),
    'personal': ('personal', 'private'),
}
V2_TO_V7_SPACE = {
    'enterprise_public': 'enterprise',
    'department': 'team',
    'personal': 'personal',
}


def knowledge_base_from_v7_space(tenant_id, space_id, space_type, owner_id, status, name=None):
    """Project a ks_v7_space row onto the frozen KnowledgeBase contract."""
    mapping = V7_TO_V2_SPACE.get(space_type)
    if mapping is None:
        raise ValidationError('VALIDATION_ERROR')
    v2_type, visibility = mapping
    item = dict(
        kb_id=space_id,
        tenant_id=tenant_id,
        name=space_id if name is None else name,
        description='',
        space_type=v2_type,
        visibility=visibility,
        governance_tier='l1_agile',
        owner_user_id=owner_id,
        owner_department_id='',
        tags=[],
        status='active' if status == 'active' else 'archived',
        metadata={'schema_v7_space': True, 'v7_space_type': space_type, 'v7_status': status},
        created_at='',
        updated_at='',
    )
    return validate('KnowledgeBase', item)


def enforce_v7_zero_kb_agent_ceiling(engine, tenant_id, space_id, space_type, agent_id):
    """Layer 4 User ∩ Agent on a v7 space that has no ks_v7_kb row yet."""
    if not agent_id:
        return
    import json
    rows = engine.sql(
        'SELECT allowed_space_ids, deny_personal_spaces, active FROM ks_v7_agent_profile WHERE tenant_id=? AND agent_id=?',
        (tenant_id, agent_id),
    )
    if not rows:
        raise PermissionDeniedError('PERMISSION_DENIED')
    allowed_raw, deny_personal, active = rows[0]
    if not active:
        raise PermissionDeniedError('PERMISSION_DENIED')
    if isinstance(allowed_raw, (list, tuple)):
        allowed = list(allowed_raw)
    else:
        allowed = json.loads(allowed_raw) if allowed_raw else []
    if space_id not in allowed:
        raise PermissionDeniedError('PERMISSION_DENIED')
    if deny_personal and space_type == 'personal':
        raise PermissionDeniedError('PERMISSION_DENIED')


def ensure_v7_tenant_and_principal(engine, tenant_id, user_id):
    """Idempotently backfill ks_v7_tenant / ks_v7_principal for official (including non-syn_) ids."""
    if not engine.sql('SELECT tenant_id FROM ks_v7_tenant WHERE tenant_id=?', (tenant_id,)):
        engine.sql('INSERT INTO ks_v7_tenant(tenant_id, tenant_kind) VALUES(?,?)', (tenant_id, 'enterprise'))
    if not engine.sql('SELECT user_id FROM ks_v7_principal WHERE tenant_id=? AND user_id=?', (tenant_id, user_id)):
        engine.sql(
            'INSERT INTO ks_v7_principal(tenant_id, user_id, issuer, subject_id, status, policy_generation) VALUES(?,?,?,?,?,1)',
            (tenant_id, user_id, 'v2:' + tenant_id, user_id, 'active'),
        )


def mirror_created_v2_space_into_v7(engine, tenant_id, payload, owner_user_id, actor_user_id=None):
    """Mirror spaces.create into ks_v7_space + owner member + eight grants + ks_v7_kb."""
    from ..storage.schema_v7 import OFFICIAL_ACTIONS
    space_id = payload['kb_id']
    v7_type = V2_TO_V7_SPACE.get(payload['space_type'])
    if v7_type is None:
        raise ValidationError('VALIDATION_ERROR')
    v7_status = 'active' if payload.get('status') == 'active' else 'archived'
    ensure_v7_tenant_and_principal(engine, tenant_id, owner_user_id)
    if actor_user_id and actor_user_id != owner_user_id:
        ensure_v7_tenant_and_principal(engine, tenant_id, actor_user_id)
    if not engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?', (tenant_id, space_id)):
        engine.sql(
            'INSERT INTO ks_v7_space(tenant_id, space_id, space_type, owner_id, status, policy_generation) VALUES(?,?,?,?,?,1)',
            (tenant_id, space_id, v7_type, owner_user_id, v7_status),
        )
    if not engine.sql(
        'SELECT user_id FROM ks_v7_space_member WHERE tenant_id=? AND space_id=? AND user_id=?',
        (tenant_id, space_id, owner_user_id),
    ):
        engine.sql(
            'INSERT INTO ks_v7_space_member(tenant_id, space_id, user_id, role) VALUES(?,?,?,?)',
            (tenant_id, space_id, owner_user_id, 'owner'),
        )
    for action in OFFICIAL_ACTIONS:
        engine.sql(
            'INSERT OR REPLACE INTO ks_v7_grant(tenant_id, space_id, subject_id, action, allowed) VALUES(?,?,?,?,?)',
            (tenant_id, space_id, owner_user_id, action, 1),
        )
    if not engine.sql('SELECT kb_id FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?', (tenant_id, space_id)):
        engine.sql(
            'INSERT INTO ks_v7_kb(tenant_id, kb_id, space_id, home_space_id, archived) VALUES(?,?,?,?,0)',
            (tenant_id, space_id, space_id, space_id),
        )


def mount_v2(app,client,secret,fallback_secrets,replay_store,issuer):
    require_v6(client.store)
    if type(issuer) is not str or not issuer.strip():raise ValidationError('Explicit trusted v2 issuer required')

    def space(kb):
        fields=v2_metadata.current(client.store,kb.org_id,kb.kb_id)
        return dict(kb_id=kb.kb_id,tenant_id=kb.org_id,name=kb.name,space_type=kb.space_type or {'private':'personal','team':'department','enterprise':'enterprise_public'}[kb.visibility],
                    visibility=kb.visibility,governance_tier=kb.governance_tier,owner_user_id=kb.owner_user_id or kb.owner_id,
                    owner_department_id=kb.owner_department_id,description=fields.get('description',''),tags=fields.get('tags',[]),
                    status=fields.get('status','active'),metadata=fields.get('metadata',{}),created_at=fields.get('created_at',''),updated_at=fields.get('updated_at',''))

    def draft_receipt_authority(actor,doc_id,created_version,ctx):
        d=client.store.get_document(doc_id);kb=client.store.get_kb(d.kb_id)
        version=client.store.get_version(doc_id,created_version)
        if kb.governance_tier!='l2_controlled' or version.lifecycle_state!='draft' or version.author_id!=actor.user_id:
            raise PermissionDeniedError()
        # This is a receipt for this user's submitted bytes (or an already
        # read-authorized rollback source), NOT an unpublished content read API.
        # Re-authorize WRITE including per-document ACL/rights/explicit Deny.
        decision=client.evaluate_policy(actor,doc_id,action=PolicyAction.WRITE_DOCUMENT,**ctx)
        if not decision.allowed or decision.redaction_profile:raise PermissionDeniedError()
        return version

    def write(actor,v,rollback_from=None,ctx=None):
        if not v.raw_hash:
            v=draft_receipt_authority(actor,v.doc_id,v.version,ctx)

        d=client.store.get_document(v.doc_id)
        return dict(doc_id=v.doc_id,version=v.version,version_id=version_id(client.store,actor.org_id,v.doc_id,v.version),version_label=str(v.version),
                    filename=v.filename,raw_hash=v.raw_hash,semantic_hash=v.semantic_hash,lifecycle_state=v.lifecycle_state,
                    author_id=v.author_id,reviewer_id=v.reviewer_id,publisher_id=v.publisher_id,source_issue_id=v.source_issue_id,
                    rollback_from_version=rollback_from,created_at=v.created_at,published_at=v.published_at,hash_algorithm='sha256',
                    created_version=v.version,current_version=d.current_version,activated=v.version==d.current_version and v.lifecycle_state=='published',
                    rollback_scope='content_and_filename_only')

    async def route(request:Request):
        request_id=''
        actor=None
        ctx={}
        nex_ctx=None
        path=request.scope['route'].path
        response_status=200
        replayed=False
        try:
            body=await request.body()
            try:
                context=authenticate(request,body,secret,fallback_secrets,replay_store,issuer)
                request_id=context['request_id']
            except WireError as orig_err:
                nex_ctx=_try_nexpharma_authenticate(request,body,secret,fallback_secrets,replay_store)
                if nex_ctx is None:
                    raise orig_err
                context=None
                request_id=nex_ctx['request_id']
            with client._lock,client.store.runtime_transaction():
                require_v6(client.store)
                def identity():
                    if nex_ctx is not None:
                        a=nex_ctx['actor']
                        c=dict(agent=None,purpose=nex_ctx['purpose'],policy_context=None)
                        request.state.actor=a;request.state.agent=None;request.state.purpose=nex_ctx['purpose']
                        return a,c,(),None
                    a,c,t,ts=current_identity(client,context)
                    request.state.actor=a;request.state.agent=c['agent'];request.state.purpose=c['purpose']
                    return a,c,t,ts
                actor,ctx,types,task_scope=identity()
                path=request.scope['route'].path
                def resolve_nex_space(space_id_or_code):
                    if not space_id_or_code:
                        return None
                    try:
                        kb=client.store.get_kb(space_id_or_code)
                        if kb.org_id==actor.org_id:
                            return kb
                    except NotFoundError:
                        pass
                    for kb in client.store.list_kbs(actor.org_id):
                        try:
                            fields=v2_metadata.current(client.store,actor.org_id,kb.kb_id)
                            pharma=(fields.get('metadata') or {}).get('pharma') or {}
                            if pharma.get('pipeline_code')==space_id_or_code or pharma.get('project_id')==space_id_or_code:
                                return kb
                        except NotFoundError:
                            continue
                    return None
                def check_space(kb_id,*,write_access=False,manage=False):
                    kb=client._kb(actor,kb_id,write=write_access,admin=manage,**ctx)
                    if types and kb.space_type not in types:raise PermissionDeniedError('PERMISSION_DENIED')
                    if task_scope is not None:
                        if task_scope.mode=='none':raise PermissionDeniedError()
                        if task_scope.mode=='spaces' and ((task_scope.kb_ids and kb_id not in task_scope.kb_ids) or (task_scope.space_types and kb.space_type not in task_scope.space_types)):raise PermissionDeniedError()
                        if task_scope.mode=='documents' and not any(d.kb_id==kb_id and d.org_id==actor.org_id and d.doc_id in task_scope.doc_ids for d in client.store.list_documents(actor.org_id)):raise PermissionDeniedError()
                    return kb
                def check_doc(doc_id):
                    d=client.store.get_document(doc_id)
                    if d.org_id!=actor.org_id:raise PermissionDeniedError('PERMISSION_DENIED')
                    kb=check_space(d.kb_id)
                    if task_scope is not None and not task_scope.contains(d,kb):raise PermissionDeniedError()
                    return d
                def v7_engine():
                    from ..storage.migration_v6 import schema_version
                    if schema_version(client.store)!=7:
                        return None
                    from ..storage.schema_v7 import SchemaV7
                    return SchemaV7(client.store)
                def sync_v7_asset_for_doc(tenant_id,doc_id,kb_id):
                    engine=v7_engine()
                    if engine is None:
                        return False
                    if not engine.sql('SELECT 1 FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',(tenant_id,kb_id)):
                        return False
                    if not engine.sql('SELECT 1 FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?',(tenant_id,doc_id)):
                        engine.sql(
                            'INSERT INTO ks_v7_asset(tenant_id, asset_id, kb_id, resource_kind, folder_id, ref_id) VALUES(?,?,?,?,?,?)',
                            (tenant_id,doc_id,kb_id,'knowledge_file',None,None),
                        )
                    return True
                def authorize_official_space(space_id,*,manage=False):
                    """Authorize a v7 space_id or a legacy v6 kb-as-space. Missing and cross-tenant are 403."""
                    engine=v7_engine()
                    action='manage_permissions' if manage else 'read'
                    if engine is not None:
                        spaces=engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,space_id))
                        if spaces:
                            kwargs=dict(require_synthetic=False)
                            agent=ctx.get('agent')
                            if agent is not None:kwargs['agent_id']=agent.agent_id
                            kbs=engine.sql('SELECT kb_id FROM ks_v7_kb WHERE tenant_id=? AND space_id=? ORDER BY kb_id',(actor.org_id,space_id))
                            if kbs:
                                if not any(engine.authorize(actor.org_id,actor.user_id,kb_id,action=action,**kwargs).allowed for (kb_id,) in kbs):
                                    raise PermissionDeniedError('PERMISSION_DENIED')
                            else:
                                meta=engine.sql('SELECT space_type, owner_id, status FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,space_id))
                                space_type,owner_id,status=meta[0]
                                if space_type=='personal' and actor.user_id!=owner_id:raise PermissionDeniedError('PERMISSION_DENIED')
                                if status in ('archived','pending_purge'):raise PermissionDeniedError('PERMISSION_DENIED')
                                if manage and status=='frozen':raise PermissionDeniedError('PERMISSION_DENIED')
                                if actor.user_id!=owner_id:
                                    grant=engine.sql('SELECT allowed FROM ks_v7_grant WHERE tenant_id=? AND space_id=? AND subject_id=? AND action=?',(actor.org_id,space_id,actor.user_id,action))
                                    if grant!=[(1,)]:raise PermissionDeniedError('PERMISSION_DENIED')
                                agent=ctx.get('agent')
                                if agent is not None:
                                    enforce_v7_zero_kb_agent_ceiling(engine,actor.org_id,space_id,space_type,agent.agent_id)
                            return 'v7',engine
                    try:
                        return 'v6',check_space(space_id,manage=manage)
                    except NotFoundError:
                        raise PermissionDeniedError('PERMISSION_DENIED') from None
                if request.url.query and request.scope['route'].path not in ('/v2/favorites','/v2/audit/events','/v2/assets','/v2/learning:stats'):raise ValidationError()
                payload=loads(body) if body else None
                path=request.scope['route'].path
                method=request.method
                result=None;schema=None
                if path=='/v2/spaces' and method=='POST':
                    validate('KnowledgeBase',payload)
                    _validate_pharma_space_metadata(payload)
                    if task_scope is not None and task_scope.mode!='all_authorized':raise PermissionDeniedError()
                    if payload['tenant_id']!=actor.org_id:raise PermissionDeniedError('PERMISSION_DENIED')
                    if types and payload['space_type'] not in types:raise PermissionDeniedError('PERMISSION_DENIED')
                    if payload['status']!='active':raise WireError(409,'LIFECYCLE_CONFLICT')
                    # Replaying an exact response never bypasses current space rights.
                    def authorize():
                        identity()
                        from ..contracts.models import KnowledgeBase
                        proposed=KnowledgeBase(payload['kb_id'],actor.org_id,payload['name'],actor.user_id,payload['visibility'],payload['space_type'],payload['owner_department_id'],payload['owner_user_id'],governance_tier=payload['governance_tier'])
                        decision=client.policy_engine.evaluate(actor,ctx['agent'],proposed,action=PolicyAction.MANAGE_SPACE,purpose=ctx['purpose'],context=ctx['policy_context'])
                        if not decision.allowed:raise PermissionDeniedError('PERMISSION_DENIED')
                        try:existing=client.store.get_kb(payload['kb_id'])
                        except NotFoundError:return
                        if existing.org_id!=actor.org_id:raise PermissionDeniedError('PERMISSION_DENIED')
                        check_space(existing.kb_id,manage=True)
                    def mutate():
                        kb=client.create_kb(actor,payload['name'],payload['visibility'],payload['kb_id'],space_type=payload['space_type'],owner_department_id=payload['owner_department_id'],owner_user_id=payload['owner_user_id'],governance_tier=payload['governance_tier'],**ctx)
                        v2_metadata.set_current(client.store,actor.org_id,kb.kb_id,{k:payload[k] for k in ('description','tags','status','metadata','created_at','updated_at')})
                        engine=v7_engine()
                        if engine is not None:
                            mirror_created_v2_space_into_v7(engine,actor.org_id,payload,payload['owner_user_id'],actor.user_id)
                        return validate('KnowledgeBase',space(kb))
                    key=request.headers.get('idempotency-key')
                    if key is not None:
                        if not 1<=len(key)<=256:raise ValidationError()
                        agent_key=context.get('agent',{}).get('agent_id') if context else nex_ctx['agent_id']
                        purpose_key=context['purpose'] if context else nex_ctx['purpose_raw']
                        result=PersistentIdempotencyStore(client.store,actor.org_id).execute(method,path,key,dict(actor=actor.user_id,agent=agent_key,purpose=purpose_key,payload=payload),authorize=authorize,mutate=mutate)
                    else:authorize();result=mutate()
                    schema='KnowledgeBase'
                elif path=='/v2/spaces':
                    if body or request.url.query:raise ValidationError()
                    if nex_ctx is not None:
                        spaces_out=[_nexpharma_space_dto(client,actor.org_id,kb) for kb in client.store.list_kbs(actor.org_id)]
                        result={'spaces':spaces_out}
                    else:
                        result=[]
                        seen=set()
                        engine=v7_engine()
                        for kb in client.list_kbs(actor,**ctx):
                            try:
                                check_space(kb.kb_id)
                                if engine is not None and engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,kb.kb_id)):authorize_official_space(kb.kb_id,manage=False)
                            except PermissionDeniedError:continue
                            result.append(space(kb));seen.add(kb.kb_id)
                        if engine is not None:
                            for row in engine.sql('SELECT space_id, space_type, owner_id, status FROM ks_v7_space WHERE tenant_id=?',(actor.org_id,)):
                                space_id,space_type,owner_id,status=row
                                if space_id in seen:continue
                                try:authorize_official_space(space_id,manage=False)
                                except PermissionDeniedError:continue
                                result.append(knowledge_base_from_v7_space(actor.org_id,space_id,space_type,owner_id,status))
                                seen.add(space_id)
                        for item in result:validate('KnowledgeBase',item)
                elif path=='/v2/spaces/{kb_id}':
                    if body or request.url.query:raise ValidationError()
                    kb_id=request.path_params['kb_id']
                    try:
                        kb=check_space(kb_id);engine=v7_engine()
                        if engine is not None and engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,kb_id)):authorize_official_space(kb_id,manage=False)
                        result=space(kb);schema='KnowledgeBase'
                    except NotFoundError:
                        engine=v7_engine()
                        if engine is None:raise
                        rows=engine.sql('SELECT space_id, space_type, owner_id, status FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,kb_id))
                        if not rows:raise
                        authorize_official_space(kb_id,manage=False)
                        space_id,space_type,owner_id,status=rows[0]
                        result=knowledge_base_from_v7_space(actor.org_id,space_id,space_type,owner_id,status);schema='KnowledgeBase'
                elif path in ('/v2/spaces/{space_id}:freeze','/v2/spaces/{space_id}:unfreeze') and method=='POST':
                    from ..contracts.policy import DecisionEffect
                    if request.url.query:raise ValidationError()
                    if payload is None or type(payload) is not dict:raise ValidationError()
                    reason=payload.get('reason')
                    min_reason=1 if nex_ctx is not None else 4
                    if type(reason) is not str or not min_reason<=len(reason.strip())<=500:raise ValidationError('reason must be 4-500 chars')
                    raw_space_id=request.path_params['space_id']
                    if nex_ctx is not None:
                        kb_obj=resolve_nex_space(raw_space_id)
                        if kb_obj is None:
                            raise NotFoundError('SPACE_NOT_FOUND')
                        space_id=kb_obj.kb_id
                    else:
                        space_id=raw_space_id
                        authorize_official_space(space_id,manage=True)
                    actor_roles=set(getattr(actor,'roles',()) or ())|set(getattr(actor,'org_roles',()) or ())
                    if not (actor_roles&_FREEZE_ADMIN_ROLES):
                        raise PermissionDeniedError('PERMISSION_DENIED')
                    freezing=path.endswith(':freeze')
                    mutated_flag=[False]
                    def _do_freeze_mutate():
                        mutated_flag[0]=True
                        cur=dict(v2_metadata.current(client.store,actor.org_id,space_id))
                        meta=dict(cur.get('metadata') or {})
                        pharma=dict(meta.get('pharma') or {})
                        action='space.compliance_freeze' if freezing else 'space.compliance_unfreeze'
                        if nex_ctx is not None:
                            role_val=str(payload.get('role') or nex_ctx['role']).strip() or nex_ctx['role']
                            stored_ev,audit_dto=_append_nexpharma_audit(
                                client.store,actor,
                                action=action,
                                space_id=space_id,
                                event_type='SPACE_FROZEN' if freezing else 'SPACE_UNFROZEN',
                                http_status=200,
                                target_id=space_id,
                                summary=f"{'已启动申报期合规只读冻结' if freezing else '已解除合规只读冻结'}：{reason.strip()}",
                                snapshot_ref=f"{space_id} · {'LEGAL-HOLD' if freezing else 'QA-UNFREEZE'}",
                                request_id=request_id,
                                trace_id=nex_ctx['trace_id'],
                                actor_type=nex_ctx['actor_type'],
                                agent_id=nex_ctx['agent_id'],
                                signature_meaning=nex_ctx['signature_meaning'] or ('合规只读冻结' if freezing else 'QA 合规解冻'),
                                role=role_val,
                                purpose='compliance_freeze' if freezing else 'compliance_unfreeze',
                                policy_decision='ALLOW',
                            )
                            now_iso=stored_ev.occurred_at
                        else:
                            now_iso=_append_compliance_audit(
                                client.store,actor,ctx,request_id,
                                action=action,space_id=space_id,
                                decision_effect=DecisionEffect.ALLOW,
                                reason_code='SPACE_COMPLIANCE_FROZEN' if freezing else 'SPACE_COMPLIANCE_UNFROZEN',
                                reason=reason.strip(),
                            )
                            audit_dto=None
                        pharma['compliance_freeze']=freezing
                        pharma['freeze_reason']=reason.strip()
                        pharma['freeze_updated_by']=actor.user_id
                        pharma['freeze_updated_at']=now_iso
                        meta['pharma']=pharma
                        cur['metadata']=meta
                        v2_metadata.set_current(client.store,actor.org_id,space_id,cur)
                        out=dict(
                            ok=True,
                            space_id=space_id,
                            compliance_freeze=freezing,
                            reason=reason.strip(),
                            updated_by=actor.user_id,
                            updated_at=now_iso,
                        )
                        if nex_ctx is not None:
                            out['space']=_nexpharma_space_dto(client,actor.org_id,client.store.get_kb(space_id))
                            out['audit']=audit_dto
                        return out
                    idem_key=request.headers.get('idempotency-key')
                    if idem_key is not None:
                        if not 1<=len(idem_key)<=256:raise ValidationError()
                        canonical_freeze_path=f"/v2/spaces/{space_id}:{'freeze' if freezing else 'unfreeze'}"
                        result=PersistentIdempotencyStore(client.store,actor.org_id).execute(
                            method,canonical_freeze_path,idem_key,
                            dict(actor=actor.user_id,space_id=space_id,freezing=freezing,payload=payload),
                            authorize=lambda:identity(),
                            mutate=_do_freeze_mutate,
                        )
                        replayed=not mutated_flag[0]
                    else:
                        result=_do_freeze_mutate()
                elif path=='/v2/spaces/{space_id}/members' and method=='GET':
                    # AUTH-V21-10A2 / spaces.members.list
                    if body or request.url.query:raise ValidationError()
                    space_id=request.path_params['space_id']
                    kind,handle=authorize_official_space(space_id,manage=False)
                    if kind=='v7':
                        rows=handle.sql('SELECT user_id, role FROM ks_v7_space_member WHERE tenant_id=? AND space_id=? ORDER BY user_id',(actor.org_id,space_id))
                        items=[{'user_id':row[0],'role':row[1]} for row in rows]
                    else:
                        items=list(client.store.list_kb_members(actor.org_id,space_id))
                    result=dict(space_id=space_id,items=items)
                elif path=='/v2/spaces/{space_id}/kbs:bind' and method=='POST':
                    # AUTH-V21-10A2 / spaces.kbs.bind
                    # Official path uses a literal ":bind" suffix, same mount style as
                    # /v2/assets/{doc_id}:rollback (Starlette/FastAPI add_api_route).
                    from ..storage.schema_v7 import SchemaV7Error
                    if request.url.query:raise ValidationError()
                    if payload is None or type(payload) is not dict or set(payload)!={'kb_id'} or not isinstance(payload.get('kb_id'),str) or not payload['kb_id']:
                        raise ValidationError()
                    space_id=request.path_params['space_id']
                    kb_id=payload['kb_id']
                    kind,handle=authorize_official_space(space_id,manage=True)
                    if kind!='v7':
                        raise PermissionDeniedError('PERMISSION_DENIED')
                    owned=handle.sql('SELECT home_space_id FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',(actor.org_id,kb_id))
                    if not owned:
                        raise PermissionDeniedError('PERMISSION_DENIED')
                    home_space_id=owned[0][0]
                    if home_space_id!=space_id:
                        authorize_official_space(home_space_id,manage=True)
                    try:
                        handle.attach_kb(actor.org_id,kb_id,space_id,require_synthetic=False)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(ok=True,space_id=space_id,kb_id=kb_id)
                elif path=='/v2/spaces/{space_id}/kbs' and method=='GET':
                    # AUTH-V22-PHARMA-UAT-STAGE1-LAUNCH / spaces.kbs.list
                    # authorize_official_space first: missing and cross-tenant stay 403.
                    if body or request.url.query:raise ValidationError()
                    space_id=request.path_params['space_id']
                    kind,handle=authorize_official_space(space_id,manage=False)
                    if kind=='v7':
                        rows=handle.sql('SELECT kb_id, home_space_id, archived FROM ks_v7_kb WHERE tenant_id=? AND space_id=? ORDER BY kb_id',(actor.org_id,space_id))
                        items=[{'kb_id':row[0],'home_space_id':row[1],'archived':bool(row[2])} for row in rows]
                    else:
                        items=[{'kb_id':space_id,'home_space_id':space_id,'archived':False}]
                    result=dict(space_id=space_id,items=items)
                elif path=='/v2/audit/events' and method=='GET':
                    # AUTH-V22-PHARMA-UAT-STAGE1-LAUNCH / audit.events.list
                    # HMAC already ran; rows are strictly filtered to actor.org_id.
                    if body:raise ValidationError()
                    filters=parse_audit_event_query(request)
                    if nex_ctx is not None:
                        if filters.get('space_id'):
                            kb_obj=resolve_nex_space(filters['space_id'])
                            if kb_obj is not None:
                                filters['space_id']=kb_obj.kb_id
                        chain_valid,events,total=_list_nexpharma_audit_events(client.store,actor.org_id,filters)
                        result=dict(
                            chain_valid=chain_valid,
                            total_count=total,
                            events=events,
                            items=events,
                            limit=filters['limit'],
                            offset=filters['offset'],
                            count=total,
                        )
                    else:
                        items,total=list_v21_audit_events(client.store,actor.org_id,filters)
                        result=dict(items=items,limit=filters['limit'],offset=filters['offset'],count=total)
                elif path=='/v2/assets' and method=='GET':
                    if body:raise ValidationError()
                    raw_q=request.query_params
                    if set(raw_q.keys())-{'space_id','kb_id'}:raise ValidationError()
                    filter_space=raw_q.get('space_id') or raw_q.get('kb_id')
                    target_kb_id=None
                    if filter_space:
                        if nex_ctx is not None:
                            kb_obj=resolve_nex_space(filter_space)
                            target_kb_id=kb_obj.kb_id if kb_obj is not None else filter_space
                        else:
                            check_space(filter_space)
                            target_kb_id=filter_space
                    docs=[d for d in client.store.list_documents(actor.org_id) if not d.archived and (target_kb_id is None or d.kb_id==target_kb_id)]
                    if nex_ctx is not None:
                        assets=[_nexpharma_asset_dto(client,d) for d in docs]
                        result=dict(assets=assets)
                    else:
                        items=[]
                        for d in docs:
                            try:
                                check_doc(d.doc_id)
                            except PermissionDeniedError:
                                continue
                            items.append(dict(doc_id=d.doc_id,tenant_id=d.org_id,kb_id=d.kb_id,owner_id=d.owner_id,title=d.title,current_version=d.current_version,metadata=d.metadata))
                        result=dict(items=items,assets=items)
                elif path=='/v2/assets' and method=='POST':
                    if request.url.query:raise ValidationError()
                    if nex_ctx is not None:
                        if payload is None or type(payload) is not dict:raise ValidationError()
                        raw_space_id=str(payload.get('space_id') or payload.get('spaceId') or payload.get('kb_id') or '').strip()
                        title=str(payload.get('title') or payload.get('filename') or '').strip()
                        content=str(payload.get('content') or '').strip()
                        if not raw_space_id or not title or not content:
                            raise ValidationError('space_id, title, and content are required')
                        kb_obj=resolve_nex_space(raw_space_id)
                        if kb_obj is None:
                            raise NotFoundError('SPACE_NOT_FOUND')
                        space_id=kb_obj.kb_id
                        ip_cls,llm_policy=_extract_ip_policy(payload)
                        if not ip_cls:
                            ip_cls='INTERNAL'
                        if not llm_policy:
                            llm_policy='PRIVATE_VPC_ONLY' if ip_cls=='CONFIDENTIAL_IP' else 'STANDARD'
                        meta_in=payload.get('metadata') if isinstance(payload.get('metadata'),dict) else {}
                        raw_actor_type=str(meta_in.get('actor_type') or meta_in.get('actorType') or nex_ctx['actor_type']).strip().upper()
                        actor_type=raw_actor_type if raw_actor_type in _VALID_ACTOR_TYPES else 'HUMAN'
                        agent_id=str(meta_in.get('agent_id') or meta_in.get('agentId') or nex_ctx['agent_id']).strip() or 'nexpharma-workbench'
                        sig_meaning=str(meta_in.get('signature_meaning') or meta_in.get('signatureMeaning') or nex_ctx['signature_meaning']).strip()
                        trace_id=str(meta_in.get('trace_id') or meta_in.get('traceId') or nex_ctx['trace_id']).strip() or request_id
                        # Fail-closed VPC boundary check for CONFIDENTIAL_IP / PRIVATE_VPC_ONLY
                        try:
                            _enforce_vpc_boundary(client,ip_cls,llm_policy)
                        except WireError:
                            request.state.vpc_audit=(space_id,title,trace_id,actor_type,agent_id,sig_meaning)
                            raise
                        # Compliance freeze 409 check
                        if _is_space_compliance_frozen(client.store,actor.org_id,space_id):
                            request.state.frozen_audit=('asset.ingest',space_id,'')
                            request.state.nex_frozen_meta=(space_id,title,trace_id,actor_type,agent_id,sig_meaning)
                            raise WireError(409,'SPACE_COMPLIANCE_FROZEN')
                        idem_key=request.headers.get('idempotency-key')
                        if idem_key is not None and not 1<=len(idem_key)<=256:
                            raise ValidationError()
                        mutated_flag=[False]
                        def _do_nex_ingest():
                            mutated_flag[0]=True
                            doc_meta=dict(meta_in)
                            doc_meta['asset_type']=str(doc_meta.get('asset_type') or 'document')
                            doc_meta['ip_classification']=ip_cls
                            doc_meta['llm_channel_policy']=llm_policy
                            doc_meta['actor_type']=actor_type
                            doc_meta['agent_id']=agent_id
                            doc_meta['trace_id']=trace_id
                            if sig_meaning:
                                doc_meta['signature_meaning']=sig_meaning
                            doc_meta['author']=f"{nex_ctx['actor_name']} ({nex_ctx['role']})"
                            v=client.ingest(actor,space_id,content,filename=f'{title}.md',title=title,metadata=doc_meta,**ctx)
                            sync_v7_asset_for_doc(actor.org_id,v.doc_id,space_id)
                            doc_obj=client.store.get_document(v.doc_id)
                            asset_dto=_nexpharma_asset_dto(client,doc_obj,version_obj=v)
                            mol_ids=asset_dto.get('molecule_ids') or []
                            snap_ref=asset_dto.get('snapshot_ref') or 'SNAP-AUTO'
                            _,audit_dto=_append_nexpharma_audit(
                                client.store,actor,
                                action='asset.ingest',
                                space_id=space_id,
                                event_type='ASSET_INGESTED',
                                http_status=201,
                                target_id=mol_ids[0] if mol_ids else v.doc_id,
                                summary=f"{title} → 已入库 KnowledgeOS [{ip_cls}/{llm_policy}] ({asset_dto['uri']})",
                                snapshot_ref=f"{snap_ref} · {asset_dto['sha256'][:10]}",
                                request_id=request_id,
                                trace_id=trace_id,
                                actor_type=actor_type,
                                agent_id=agent_id,
                                signature_meaning=sig_meaning,
                                role=nex_ctx['role'],
                                purpose='pharma_rd_governance',
                                policy_decision='ALLOW',
                                doc_id=v.doc_id,
                            )
                            space_dto=_nexpharma_space_dto(client,actor.org_id,client.store.get_kb(space_id))
                            return dict(asset=asset_dto,audit=audit_dto,space=space_dto)
                        if idem_key is not None:
                            result=PersistentIdempotencyStore(client.store,actor.org_id).execute(
                                method,path,idem_key,
                                dict(actor=actor.user_id,space_id=space_id,payload=payload),
                                authorize=lambda:identity(),
                                mutate=_do_nex_ingest,
                            )
                            replayed=not mutated_flag[0]
                        else:
                            result=_do_nex_ingest()
                        response_status=201
                    else:
                        validate('AssetIngestRequest',payload)
                        ip_cls,llm_policy=_extract_ip_policy(payload)
                        _enforce_vpc_boundary(client,ip_cls,llm_policy)
                        # This frozen request always creates a NEW document. A task
                        # bound to existing document IDs cannot authorize its creation.
                        if task_scope is not None and task_scope.mode in ('none','documents'):raise PermissionDeniedError()
                        check_space(payload['kb_id'],write_access=True)
                        if _is_space_compliance_frozen(client.store,actor.org_id,payload['kb_id']):
                            request.state.frozen_audit=('asset.ingest',payload['kb_id'],'')
                            raise WireError(409,'SPACE_COMPLIANCE_FROZEN')
                        key=request.headers.get('idempotency-key')
                        if key is not None and (not 1<=len(key)<=256 or payload['idempotency_key'] not in ('',key)):raise ValidationError()
                        # Legacy body key is not inferred as a header/retry authorization.
                        def authorize():
                            identity();check_space(payload['kb_id'],write_access=True)
                        def mutate():
                            v=client.ingest(actor,payload['kb_id'],payload['content'],payload['filename'],metadata={'asset_type':payload['asset_type']},**ctx)
                            sync_v7_asset_for_doc(actor.org_id,v.doc_id,payload['kb_id'])
                            return validate('DocumentWriteResponse',write(actor,v,ctx=ctx))
                        result=(PersistentIdempotencyStore(client.store,actor.org_id).execute(method,path,key,dict(actor=actor.user_id,agent=context.get('agent',{}).get('agent_id'),purpose=context['purpose'],payload=payload),authorize=authorize,mutate=mutate) if key is not None else mutate())
                        check_doc(result['doc_id'])
                        # Exact replay still passes fresh document-specific Deny/redaction.
                        if result['lifecycle_state']=='draft':
                            fresh=draft_receipt_authority(actor,result['doc_id'],result['created_version'],ctx)
                        else:
                            _,fresh,_,_,_=client._delivered_source(actor,result['doc_id'],result['created_version'],**ctx)
                        if fresh.filename!=result['filename']:raise PermissionDeniedError()
                        schema='DocumentWriteResponse'
                elif path=='/v2/assets/{doc_id}':
                    if body or request.url.query:raise ValidationError()
                    d=check_doc(request.path_params['doc_id'])
                    d=client.get_document(actor,d.doc_id,**ctx)
                    result=dict(doc_id=d.doc_id,tenant_id=d.org_id,kb_id=d.kb_id,owner_id=d.owner_id,title=d.title,
                                asset_type=d.metadata.get('asset_type','document'),source_kind=d.metadata.get('source_kind','upload'),source_ref=d.metadata.get('source_ref',''),
                                visibility=d.visibility,current_version=d.current_version,current_version_id=version_id(client.store,actor.org_id,d.doc_id,d.current_version),
                                lifecycle_state=d.lifecycle_state,archived=d.archived,archived_at=None,tags=d.metadata.get('tags',[]),metadata=d.metadata,
                                domain_metadata=d.metadata.get('domain_metadata',{'schema_ref':None,'payload':{}}),valid_from=d.valid_from,valid_to=d.valid_to)
                    schema='KnowledgeAsset'
                elif path=='/v2/assets/{doc_id}:rollback':
                    validate('RollbackRequest',payload);d=check_doc(request.path_params['doc_id'])
                    if _is_space_compliance_frozen(client.store,actor.org_id,d.kb_id):
                        request.state.frozen_audit=('asset.rollback',d.kb_id,d.doc_id)
                        raise WireError(409,'SPACE_COMPLIANCE_FROZEN')
                    v=client.rollback_document(actor,d.doc_id,payload['target_version'],**ctx)
                    result=write(actor,v,payload['target_version'],ctx=ctx);schema='DocumentWriteResponse'
                elif path=='/v2/retrieval:search':
                    if nex_ctx is not None:
                        if payload is None or type(payload) is not dict:raise ValidationError()
                        raw_space_id=str(payload.get('space_id') or payload.get('spaceId') or '').strip()
                        query_text=str(payload.get('query') or '').strip()
                        molecule_id=str(payload.get('molecule_id') or payload.get('moleculeId') or '').strip()
                        limit=int(payload.get('limit') or 10)
                        if limit<1 or limit>100:raise ValidationError()
                        kb_obj=resolve_nex_space(raw_space_id) if raw_space_id else None
                        if raw_space_id and kb_obj is None:
                            raise NotFoundError('SPACE_NOT_FOUND')
                        space_id=kb_obj.kb_id if kb_obj is not None else ''
                        # Fail-closed VPC guard if space has CONFIDENTIAL_IP / PRIVATE_VPC_ONLY assets and public embedder
                        space_docs=[d for d in client.store.list_documents(actor.org_id) if not d.archived and (not space_id or d.kb_id==space_id)]
                        for sd in space_docs:
                            s_ip,s_pol=_extract_ip_policy({'metadata':sd.metadata})
                            try:
                                _enforce_vpc_boundary(client,s_ip,s_pol)
                            except WireError:
                                request.state.vpc_audit=(space_id or sd.kb_id,query_text or 'search',nex_ctx['trace_id'],nex_ctx['actor_type'],nex_ctx['agent_id'],nex_ctx['signature_meaning'])
                                raise
                        scope=KnowledgeScope('spaces',kb_ids=(space_id,)) if space_id else KnowledgeScope('all_authorized')
                        from ..retrieval.hybrid import search
                        hits_out=[]
                        if query_text:
                            response=search(client.store,actor,query_text,'keyword',limit,{},None,client.embedder,client.excerpt_policy,scope=scope,
                                            policy_engine=client.policy_engine,redaction_registry=client.redaction_registry,**ctx)
                            for h in response.hits:
                                d=client.store.get_document(h.doc_id)
                                if d.org_id!=actor.org_id or (space_id and d.kb_id!=space_id):
                                    continue
                                dto=_nexpharma_asset_dto(client,d,score=h.score)
                                if molecule_id and molecule_id not in dto['molecule_ids'] and molecule_id.lower() not in (dto['full_text']+' '+dto['title']).lower():
                                    continue
                                hits_out.append(dto)
                        if not hits_out:
                            # Fallback substring match strictly within isolated space_docs
                            q_low=query_text.lower()
                            for d in space_docs:
                                dto=_nexpharma_asset_dto(client,d,score=0.5)
                                haystack=(dto['title']+' '+dto['full_text']+' '+' '.join(dto['molecule_ids'])).lower()
                                if molecule_id and molecule_id not in dto['molecule_ids'] and molecule_id.lower() not in haystack:
                                    continue
                                if q_low and q_low not in haystack and not any(tok in haystack for tok in q_low.split() if len(tok)>=2):
                                    continue
                                hits_out.append(dto)
                            hits_out=hits_out[:limit]
                        from ..learning.feedback import apply_learning_calibration
                        hits_out=apply_learning_calibration(client.store,actor.org_id,space_id,hits_out)[:limit]
                        pipeline_code=(space_id.replace('SPC-','PRJ-',1) if space_id.startswith('SPC-') else space_id) if space_id else ''
                        result=dict(space_id=space_id,pipeline_code=pipeline_code,total=len(hits_out),hits=hits_out)
                    else:
                        validate('SearchRequest',payload)
                        raw_scope=payload['scope'];scope=KnowledgeScope('all_authorized' if raw_scope['mode']=='all' else raw_scope['mode'],raw_scope.get('kb_ids',()),raw_scope.get('space_types',()),raw_scope.get('doc_ids',()))
                        filters=payload['filters'];selected=[]
                        if types or task_scope is not None or filters['asset_types'] or filters['lifecycle_states']:
                            for d in client.store.list_documents(actor.org_id):
                                kb=client.store.get_kb(d.kb_id)
                                if scope.contains(d,kb) and (task_scope is None or task_scope.contains(d,kb)) and (not types or kb.space_type in types) and (not filters['asset_types'] or d.metadata.get('asset_type','document') in filters['asset_types']) and (not filters['lifecycle_states'] or d.lifecycle_state in filters['lifecycle_states']):selected.append(d.doc_id)
                            scope=KnowledgeScope('documents',doc_ids=tuple(selected)) if selected else KnowledgeScope('none')
                        from ..retrieval.strategies import resolve
                        from ..retrieval.hybrid import search
                        rr=payload['rerank'];cal=payload['calibration']
                        reranker,calibrator=resolve(rerank=rr['enabled'],reranker_id=rr['reranker_id'] if rr['enabled'] else None,min_calibrated_score=cal['min_calibrated_score'] if cal['enabled'] else None,rerank_top_k=rr['top_k'],reranker_registry=client.reranker_registry,calibrator_registry=client.calibrator_registry)
                        trace={}
                        response=search(client.store,actor,payload['query'],payload['mode'],payload['limit'],{'tags':filters['tags']},client.vector_index,client.embedder,client.excerpt_policy,scope=scope,
                                        policy_engine=client.policy_engine,redaction_registry=client.redaction_registry,reranker=reranker,calibrator=calibrator,min_calibrated_score=cal['min_calibrated_score'] if cal['enabled'] else None,rerank_top_k=rr['top_k'],trace=trace,**ctx)
                        hits=[]
                        for h in response.hits:
                            d=check_doc(h.doc_id);ranks=trace.get((h.doc_id,h.version,h.chunk_id),{})
                            hits.append(dict(doc_id=h.doc_id,kb_id=d.kb_id,version=h.version,version_id=version_id(client.store,actor.org_id,h.doc_id,h.version),chunk_id=h.chunk_id,title=h.title,
                                             score=h.score,raw_score=h.raw_score if h.raw_score is not None else h.score,rerank_score=h.rerank_score if h.rerank_score is not None else 0.0,
                                             calibrated_score=h.calibrated_score if h.calibrated_score is not None else 0.0,excerpt=h.excerpt,excerpt_hash=h.excerpt_hash,source_uri=h.source_uri,
                                             truncated=h.truncated,masking_summary=h.masking_summary,score_breakdown=dict(keyword_rank=ranks.get('keyword_rank',0),vector_rank=ranks.get('vector_rank',0),fusion_method='rrf'),hash_algorithm='sha256'))
                        result=dict(mode=response.mode,reranker_id=response.reranker_id,calibrator_id=response.calibrator_id,calibration_applied=response.calibration_applied,candidate_budget_exhausted=response.candidate_budget_exhausted,filtered_below_threshold=response.filtered_below_threshold,hits=hits)
                        schema='SearchResponse'
                elif path=='/v2/citations:verify':
                    if nex_ctx is not None:
                        from datetime import datetime,timezone
                        if payload is None or type(payload) is not dict:raise ValidationError()
                        doc_id=str(payload.get('doc_id') or payload.get('docId') or '').strip()
                        if not doc_id:raise ValidationError('doc_id is required')
                        raw_ver=payload.get('version')
                        req_chunk_id=str(payload.get('chunk_id') or payload.get('chunkId') or '').strip()
                        req_sha=str(payload.get('sha256') or '').strip().lower()
                        now_iso=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                        try:
                            d=client.store.get_document(doc_id)
                        except NotFoundError:
                            d=None
                        if d is None or d.org_id!=actor.org_id:
                            result=dict(verified=False,status='not_found',sha256_match=False,verified_at=now_iso,message=f'未找到受控资产 {doc_id}')
                        else:
                            ver_num=d.current_version
                            if isinstance(raw_ver,int):
                                ver_num=raw_ver
                            elif isinstance(raw_ver,str) and raw_ver.strip():
                                cleaned=raw_ver.strip().lstrip('vV').split('.')[0]
                                if cleaned.isdigit():
                                    ver_num=int(cleaned)
                            try:
                                ver_obj=client.store.get_version(d.doc_id,ver_num)
                                chunks=list(client.store.get_chunks(d.doc_id,ver_obj.version))
                            except NotFoundError:
                                ver_obj=client.store.get_version(d.doc_id,d.current_version)
                                chunks=list(client.store.get_chunks(d.doc_id,ver_obj.version))
                            chosen_chunk=None
                            if req_chunk_id:
                                for c in chunks:
                                    if c.chunk_id==req_chunk_id:
                                        chosen_chunk=c;break
                            if chosen_chunk is None and chunks:
                                chosen_chunk=chunks[0]
                            chunk_id_actual=chosen_chunk.chunk_id if chosen_chunk else (req_chunk_id or 'chunk-01')
                            chunk_text=chosen_chunk.text if chosen_chunk else ver_obj.text
                            actual_sha=hashlib.sha256(chunk_text.encode('utf-8')).hexdigest()
                            sha_match=(not req_sha) or (actual_sha==req_sha)
                            canonical_uri=build_uri(d.org_id,d.doc_id,ver_obj.version,chunk_id_actual)
                            stored_ev,_=_append_nexpharma_audit(
                                client.store,actor,
                                action='citation.verify',
                                space_id=d.kb_id,
                                event_type='CITATION_VERIFIED',
                                http_status=200,
                                target_id=d.doc_id,
                                summary=f"句级 SHA-256 引用核验{'通过' if sha_match else '不匹配'}：{d.doc_id}@{ver_obj.version}#{chunk_id_actual}",
                                snapshot_ref=f"{d.doc_id} · {actual_sha[:10]}",
                                request_id=request_id,
                                trace_id=nex_ctx['trace_id'],
                                actor_type=nex_ctx['actor_type'],
                                agent_id=nex_ctx['agent_id'],
                                signature_meaning=nex_ctx['signature_meaning'],
                                role=nex_ctx['role'],
                                purpose='citation_verification',
                                policy_decision='ALLOW',
                                doc_id=d.doc_id,
                            )
                            result=dict(
                                verified=sha_match,
                                status='verified' if sha_match else 'mismatch',
                                canonical_uri=canonical_uri,
                                sha256=actual_sha,
                                sha256_match=sha_match,
                                title=d.title,
                                category=(d.metadata or {}).get('category','DMTA 决策快照'),
                                excerpt=chunk_text[:220],
                                full_text=ver_obj.text,
                                verified_at=now_iso,
                                audit_event_id=stored_ev.event_id,
                                message='句级 SHA-256 引用核验通过，与受控知识库原文一致。' if sha_match else 'SHA-256 摘要不匹配，存在篡改或版本漂移风险。',
                            )
                    else:
                        validate('EvidenceRecord',payload)
                        if payload['tenant_id']!=actor.org_id:raise PermissionDeniedError()
                        d=check_doc(payload['doc_id']);uri=parse_uri_v2(payload['canonical_uri'])
                        if (uri.org_id,uri.doc_id,uri.version)!=(actor.org_id,d.doc_id,payload['version']) or d.kb_id!=payload['kb_id'] or (uri.anchor_id!=payload['anchor_id'] if uri.anchor_id is not None else uri.chunk_id!=payload['chunk_id'] or bool(payload['anchor_id'])):raise ValidationError()
                        if version_id(client.store,actor.org_id,d.doc_id,payload['version'])!=payload['version_id']:raise WireError(404,'ANCHOR_UNRESOLVABLE')
                        ref=KnowledgeRef(actor.org_id,d.doc_id,payload['version'],payload['canonical_uri'],[] if uri.anchor_id else [payload['chunk_id']],payload['excerpt'],payload['excerpt_hash'],payload['anchor_id'])
                        receipt=client.verify_ref(actor,ref,**ctx)
                        if receipt.status not in ('consumed','partial'):raise WireError(403,'PERMISSION_DENIED')
                        delivered,_,safe_chunks,_,summary=client._delivered_source(actor,d.doc_id,payload['version'],**ctx)
                        chunks={c.chunk_id:c for c in safe_chunks}
                        if payload['chunk_id'] not in chunks:raise WireError(404,'ANCHOR_UNRESOLVABLE')
                        chunk=chunks[payload['chunk_id']]
                        section=list(chunk.section_path)
                        locator=dict(page=0,char_start=chunk.start_offset,char_end=chunk.end_offset,table_cell=None)
                        if uri.anchor_id:
                            anchor=client.get_anchor(actor,d.doc_id,uri.anchor_id,payload['version'],**ctx)
                            if anchor.quote.exact not in chunk.text:raise WireError(404,'ANCHOR_UNRESOLVABLE')
                            if anchor.section_quote:
                                section=list(anchor.section_quote.section_path)
                                locator.update(char_start=anchor.section_quote.start_offset,char_end=anchor.section_quote.end_offset)
                            else:
                                # Geometry-only selectors have no asserted text offset.
                                locator.update(char_start=0,char_end=0,page=anchor.pdf_bbox.page_no if anchor.pdf_bbox else 0,table_cell=anchor.table_cell.cell_ref if anchor.table_cell else None)
                        if section!=payload['section_path'] or locator!=payload['locator'] or delivered.title!=payload['title']:raise ValidationError()
                        result=dict(payload,masking_summary=summary,verification_status='verified');schema='EvidenceRecord'
                elif path=='/v2/favorites/{asset_id}' and method=='PUT':
                    from ..storage.schema_v7 import SchemaV7,SchemaV7Error
                    asset_id=request.path_params['asset_id']
                    if request.url.query:raise ValidationError()
                    if payload is not None:
                        if type(payload) is not dict:raise ValidationError()
                        forbidden=set(payload)-{'version_id'}
                        if forbidden:raise ValidationError()
                        # version_id is accepted for contract compatibility but is
                        # not persisted: ks_v7_favorite has no version column and
                        # schema DDL is frozen.
                    engine=SchemaV7(client.store)
                    agent=ctx.get('agent')
                    kwargs=dict(require_synthetic=False)
                    if agent is not None:kwargs['agent_id']=agent.agent_id
                    # Resolve the asset to a KB, then live-authorize read access.
                    rows=engine.sql('SELECT kb_id FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?',(actor.org_id,asset_id))
                    doc_kb_id=None
                    doc_in_v7_kb=False
                    if not rows:
                        try:
                            doc=client.store.get_document(asset_id)
                        except NotFoundError:
                            doc=None
                        if doc is not None and doc.org_id==actor.org_id:
                            if engine.sql('SELECT 1 FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',(actor.org_id,doc.kb_id)):
                                doc_kb_id=doc.kb_id
                                doc_in_v7_kb=True
                    kb_id=rows[0][0] if rows else (doc_kb_id if doc_kb_id is not None else asset_id)
                    decision=engine.authorize(actor.org_id,actor.user_id,kb_id,action='read',asset_id=asset_id if rows else None,**kwargs)
                    if not decision.allowed:raise PermissionDeniedError('PERMISSION_DENIED')
                    if not rows and doc_in_v7_kb:
                        sync_v7_asset_for_doc(actor.org_id,asset_id,kb_id)
                    try:
                        engine.add_favorite(actor.org_id,actor.user_id,'asset',asset_id,require_synthetic=False)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(tenant_id=actor.org_id,user_id=actor.user_id,target_type='asset',target_id=asset_id,state='available')
                elif path=='/v2/favorites/{asset_id}' and method=='DELETE':
                    from ..storage.schema_v7 import SchemaV7,SchemaV7Error
                    asset_id=request.path_params['asset_id']
                    if body or request.url.query:raise ValidationError()
                    engine=SchemaV7(client.store)
                    try:
                        engine.remove_favorite(actor.org_id,actor.user_id,'asset',asset_id,require_synthetic=False)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(ok=True,target_type='asset',target_id=asset_id)
                elif path=='/v2/favorites' and method=='GET':
                    from urllib.parse import parse_qs
                    from ..storage.schema_v7 import SchemaV7,SchemaV7Error
                    if body:raise ValidationError()
                    raw_query=request.url.query
                    space_id=None;space_type=None;include_unavailable=False
                    if raw_query:
                        parsed=parse_qs(raw_query,keep_blank_values=True)
                        allowed={'space_id','space_type','include_unavailable'}
                        if set(parsed)-allowed or any(len(v)!=1 for v in parsed.values()):
                            raise ValidationError()
                        space_id=parsed.get('space_id',[None])[0] or None
                        space_type=parsed.get('space_type',[None])[0] or None
                        flag=parsed.get('include_unavailable',['false'])[0]
                        if flag not in ('true','false','1','0'):raise ValidationError()
                        include_unavailable=flag in ('true','1')
                    engine=SchemaV7(client.store)
                    agent=ctx.get('agent')
                    kwargs=dict(require_synthetic=False,include_unavailable=include_unavailable,space_id=space_id,space_type=space_type)
                    if agent is not None:kwargs['agent_id']=agent.agent_id
                    try:
                        items=engine.list_favorites(actor.org_id,actor.user_id,**kwargs)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(items=items)
                elif path=='/v2/learning:feedback' and method=='POST':
                    if request.url.query:raise ValidationError()
                    if payload is None or type(payload) is not dict:raise ValidationError()
                    raw_space_id=str(payload.get('space_id') or payload.get('spaceId') or payload.get('kb_id') or '').strip()
                    if not raw_space_id:raise ValidationError('space_id is required')
                    kb_obj=resolve_nex_space(raw_space_id)
                    if kb_obj is None:raise NotFoundError('SPACE_NOT_FOUND')
                    space_id=kb_obj.kb_id
                    if _is_space_compliance_frozen(client.store,actor.org_id,space_id):
                        request.state.frozen_audit=('learning.feedback',space_id,'')
                        raise WireError(409,'SPACE_COMPLIANCE_FROZEN')
                    from ..learning.feedback import record_learning_feedback
                    mols=payload.get('molecule_ids') if isinstance(payload.get('molecule_ids'),list) else payload.get('moleculeIds') if isinstance(payload.get('moleculeIds'),list) else []
                    tags=payload.get('tags') if isinstance(payload.get('tags'),list) else []
                    supersedes=payload.get('supersedes_doc_ids') if isinstance(payload.get('supersedes_doc_ids'),list) else payload.get('supersedesDocIds') if isinstance(payload.get('supersedesDocIds'),list) else []
                    trace_id=str(payload.get('trace_id') or payload.get('traceId') or (nex_ctx['trace_id'] if nex_ctx else '') or request_id).strip()
                    agent_id=str(payload.get('agent_id') or payload.get('agentId') or (nex_ctx['agent_id'] if nex_ctx else '') or 'nexpharma-workbench').strip()
                    actor_name=str(payload.get('actor_name') or payload.get('actorName') or (nex_ctx['actor_name'] if nex_ctx else actor.user_id)).strip()
                    role=str(payload.get('role') or (nex_ctx['role'] if nex_ctx else 'reviewer')).strip()
                    result=record_learning_feedback(
                        client,
                        actor=actor,
                        space_id=space_id,
                        decision=str(payload.get('decision') or ''),
                        title=str(payload.get('title') or ''),
                        content=str(payload.get('content') or ''),
                        proposal_id=str(payload.get('proposal_id') or payload.get('proposalId') or ''),
                        agent_id=agent_id,
                        actor_name=actor_name,
                        role=role,
                        review_note=str(payload.get('review_note') or payload.get('reviewNote') or ''),
                        trace_id=trace_id,
                        audit_event_id=str(payload.get('audit_event_id') or payload.get('auditEventId') or ''),
                        molecule_ids=mols,
                        tags=tags,
                        supersedes_doc_ids=supersedes,
                        ctx=ctx,
                    )
                    sync_v7_asset_for_doc(actor.org_id,result['capsule_doc_id'],space_id)
                    if nex_ctx is not None:
                        _append_nexpharma_audit(
                            client.store,actor,
                            action='learning.feedback',
                            space_id=space_id,
                            event_type='LEARNING_CAPSULE_RECORDED',
                            http_status=201,
                            target_id=result['proposal_id'] or result['capsule_doc_id'],
                            summary=f"经验胶囊入库 [{result['decision']}]：{payload.get('title','')} (Δweight={result['weight_delta']:+.2f}, superseded={len(result['superseded_doc_ids'])})",
                            snapshot_ref=f"{result['capsule_doc_id']} · v{result['capsule_version']}",
                            request_id=request_id,
                            trace_id=trace_id,
                            actor_type='HUMAN_CONFIRMED_AGENT' if result['decision']=='approved' else 'HUMAN',
                            agent_id=agent_id,
                            signature_meaning=f"人类复核({result['decision']})触发知识库自学习闭环",
                            role=role,
                            purpose='knowledge_self_learning',
                            policy_decision='ALLOW',
                            doc_id=result['capsule_doc_id'],
                        )
                    response_status=201
                elif path=='/v2/learning:stats' and method=='GET':
                    from urllib.parse import parse_qs
                    from ..learning.feedback import get_learning_stats
                    if body:raise ValidationError()
                    raw_query=request.url.query
                    raw_space_id='';limit_val=20
                    if raw_query:
                        parsed=parse_qs(raw_query,keep_blank_values=True)
                        raw_space_id=str((parsed.get('space_id') or parsed.get('spaceId') or [''])[0] or '').strip()
                        raw_limit=str((parsed.get('limit') or ['20'])[0] or '20').strip()
                        try:
                            limit_val=max(1,min(100,int(raw_limit)))
                        except ValueError as exc:
                            raise ValidationError('invalid limit') from exc
                    space_id=''
                    if raw_space_id:
                        kb_obj=resolve_nex_space(raw_space_id)
                        space_id=kb_obj.kb_id if kb_obj is not None else raw_space_id
                    result=get_learning_stats(client.store,actor.org_id,space_id=space_id,limit=limit_val)
                elif path in (
                    '/v2/spaces/{space_id}/wiki/index',
                    '/v2/spaces/{space_id}/wiki:compile',
                    '/v2/wiki:ask',
                    '/v2/spaces/{space_id}/wiki:archive',
                    '/v2/spaces/{space_id}/wiki:lint',
                ):
                    from .v2_wiki import handle_v2_wiki_route
                    wiki_payload=loads(body) if body else None
                    if wiki_payload is not None and not isinstance(wiki_payload,dict):
                        raise ValidationError('wiki payload must be a JSON object')
                    wiki_params=dict(request.path_params)
                    wiki_space_id=str(wiki_params.get('space_id') or '').strip()
                    if path in ('/v2/spaces/{space_id}/wiki:compile','/v2/spaces/{space_id}/wiki:archive') and wiki_space_id:
                        if _is_space_compliance_frozen(client.store,actor.org_id,wiki_space_id):
                            request.state.frozen_audit=('wiki.write',wiki_space_id,'')
                            if nex_ctx is not None:
                                title_hint=str((wiki_payload or {}).get('title') or (wiki_payload or {}).get('query') or path)[:80]
                                request.state.nex_frozen_meta=(wiki_space_id,title_hint,nex_ctx['trace_id'],nex_ctx['actor_type'],nex_ctx['agent_id'],nex_ctx['signature_meaning'])
                            raise WireError(409,'SPACE_COMPLIANCE_FROZEN')
                    wiki_llm=getattr(client,'wiki_llm_provider',None) or getattr(client,'llm_client',None)
                    result,response_status=handle_v2_wiki_route(
                        client=client,
                        actor=actor,
                        path=path,
                        method=method,
                        params=wiki_params,
                        payload=wiki_payload,
                        ctx=ctx,
                        llm_provider=wiki_llm,
                        check_space_fn=check_space,
                        task_scope=task_scope,
                        enforce_vpc_fn=_enforce_vpc_boundary,
                    )
                    if path=='/v2/spaces/{space_id}/wiki:archive' and response_status==201 and result.get('doc_id'):
                        sync_v7_asset_for_doc(actor.org_id,result['doc_id'],wiki_space_id)
                        if nex_ctx is not None:
                            _append_nexpharma_audit(
                                client.store,actor,
                                action='wiki.archive',
                                space_id=wiki_space_id,
                                event_type='WIKI_ANSWER_ARCHIVED',
                                http_status=201,
                                target_id=result['doc_id'],
                                summary=f"知识查证归档入库：{result.get('title','')} (sources={result.get('linked_source_count',0)})",
                                snapshot_ref=f"{result['doc_id']} · {result.get('version_label','v1')}",
                                request_id=request_id,
                                trace_id=nex_ctx['trace_id'],
                                actor_type=nex_ctx['actor_type'],
                                agent_id=nex_ctx['agent_id'],
                                signature_meaning=nex_ctx['signature_meaning'] or 'Wiki 查证沉淀归档',
                                role=nex_ctx['role'],
                                purpose='wiki_knowledge_archive',
                                policy_decision='ALLOW',
                                doc_id=result['doc_id'],
                            )
                else:raise WireError(404,'RESOURCE_NOT_FOUND')
                if schema:validate(schema,result)
                if v21_trace_enabled(path) and not replayed:
                    persist_v21_trace(client.store,actor,request.headers,path,request.method,request_id,decision='allow',http_status=response_status)
                return JSONResponse(result,status_code=response_status)
        except WireError as exc:status,code=exc.status,exc.code
        except TamperedExcerptError:status,code=400,'TAMPERED_EXCERPT'
        except (ValidationError,ValueError,TypeError,KeyError,UnicodeError):status,code=400,'VALIDATION_ERROR'
        except PermissionDeniedError:status,code=403,'PERMISSION_DENIED'
        except NotFoundError:status,code=404,'RESOURCE_NOT_FOUND'
        except ConflictError as exc:status,code=409,'IDEMPOTENCY_CONFLICT' if str(exc)=='IDEMPOTENCY_CONFLICT' else 'CONFLICT'
        except Exception as exc:
            status,code=503,'BACKEND_UNAVAILABLE'
            raw_msg=str(exc)
            if _V21_LEAK_RE.search(raw_msg):
                logger.exception('v2 unhandled error request_id=%s path=%s detail=[redacted]',request_id,path,exc_info=(type(exc),RuntimeError('[redacted]'),exc.__traceback__))
            else:
                logger.exception('v2 unhandled error request_id=%s path=%s detail=%s',request_id,path,raw_msg[:200])
        nex_blocked_audit=None
        if status==409 and code=='SPACE_COMPLIANCE_FROZEN' and actor is not None:
            frozen_info=getattr(request.state,'frozen_audit',None)
            nex_frozen=getattr(request.state,'nex_frozen_meta',None)
            if nex_ctx is not None and nex_frozen:
                f_space_id,f_title,f_trace,f_atype,f_aid,f_sig=nex_frozen
                try:
                    _,nex_blocked_audit=_append_nexpharma_audit(
                        client.store,actor,
                        action='asset.ingest',
                        space_id=f_space_id,
                        event_type='COMPLIANCE_WRITE_BLOCKED_409',
                        http_status=409,
                        target_id=f_title or f_space_id,
                        summary=f"协议级 409 拦截：空间 {f_space_id} 已处于合规冻结态，已阻断写入「{f_title}」",
                        snapshot_ref=f"{f_space_id} · FROZEN-409",
                        request_id=request_id,
                        trace_id=f_trace,
                        actor_type=f_atype,
                        agent_id=f_aid,
                        signature_meaning=f_sig,
                        role=nex_ctx['role'],
                        purpose='compliance_freeze_guard',
                        policy_decision='DENY_FROZEN_409',
                        security_event=True,
                        independent_security=True,
                    )
                except Exception:
                    pass
                freeze_reason=''
                try:
                    cur_f=v2_metadata.current(client.store,actor.org_id,f_space_id)
                    freeze_reason=str(((cur_f.get('metadata') or {}).get('pharma') or {}).get('freeze_reason') or '')
                except Exception:
                    pass
                request.state.operation_error=code
                return JSONResponse(
                    {
                        'error':'SPACE_COMPLIANCE_FROZEN',
                        'code':409,
                        'space_id':f_space_id,
                        'freeze_reason':freeze_reason,
                        'message':f'空间 {f_space_id} 已进入申报期合规只读冻结（{freeze_reason}），协议级阻断所有写入与覆写操作。',
                        'audit':nex_blocked_audit,
                    },
                    status_code=409,
                )
            if frozen_info:
                try:
                    from ..contracts.policy import DecisionEffect
                    _append_compliance_audit(
                        client.store,actor,ctx,request_id,
                        action=frozen_info[0],space_id=frozen_info[1],
                        decision_effect=DecisionEffect.DENY,
                        reason_code='SPACE_COMPLIANCE_FROZEN',
                        reason='Blocked write on compliance-frozen space',
                        doc_id=frozen_info[2],
                    )
                except Exception:
                    pass
        if status==403 and code=='VPC_BOUNDARY_VIOLATION' and actor is not None:
            vpc_info=getattr(request.state,'vpc_audit',None)
            if nex_ctx is not None and vpc_info:
                v_space,v_target,v_trace,v_atype,v_aid,v_sig=vpc_info
                try:
                    _,nex_blocked_audit=_append_nexpharma_audit(
                        client.store,actor,
                        action='vpc.boundary_guard',
                        space_id=v_space,
                        event_type='VPC_BOUNDARY_VIOLATION',
                        http_status=403,
                        target_id=v_target,
                        summary=f"IP 边界 Fail-Closed 拦截：CONFIDENTIAL_IP / PRIVATE_VPC_ONLY 严禁路由至公网 Embedding/LLM 服务",
                        snapshot_ref=f"{v_space} · VPC-DENY-403",
                        request_id=request_id,
                        trace_id=v_trace,
                        actor_type=v_atype,
                        agent_id=v_aid,
                        signature_meaning=v_sig,
                        role=nex_ctx['role'],
                        purpose='vpc_boundary_guard',
                        policy_decision='DENY_AUTH_403',
                        security_event=True,
                        independent_security=True,
                    )
                except Exception:
                    pass
                request.state.operation_error=code
                return JSONResponse(
                    {
                        'error':'VPC_BOUNDARY_VIOLATION',
                        'code':403,
                        'security_event_schema':'ks_v7_security_event',
                        'message':'CONFIDENTIAL_IP / PRIVATE_VPC_ONLY 资产严禁路由至公网 Embedding 或 LLM 服务（Fail-Closed）。',
                        'audit':nex_blocked_audit,
                    },
                    status_code=403,
                )
        if v21_trace_enabled(path) and ((status==403 and code in ('PERMISSION_DENIED','VPC_BOUNDARY_VIOLATION')) or (status==409 and code=='SPACE_COMPLIANCE_FROZEN')):
            try:
                persist_v21_trace(client.store,actor,request.headers,path,request.method,request_id,decision='deny',http_status=status,reason_code=code,detail=code,independent=True)
            except Exception:
                pass
        request.state.operation_error=code
        return JSONResponse({'error':{'code':code,'message':'Request unavailable','retryable':status==503,'request_id':request_id,'details':{}}},status_code=status)

    for method,path in ROUTES:
        app.add_api_route(path,route,methods=[method],name='v2_'+method+'_'+path,include_in_schema=True)
