from __future__ import annotations
import argparse
import os
import secrets
from ..client.local import LocalKnowledgeClient
from ..storage.sqlite_store import SQLiteStore
from .app import create_app
from .auth import SQLiteReplayStore

def build_parser():
    parser=argparse.ArgumentParser(description="Run the optional knowledge-sdk HTTP service")
    parser.add_argument("--db",default=":memory:"); parser.add_argument("--host",default="127.0.0.1"); parser.add_argument("--port",type=int,default=8088)
    parser.add_argument("--dev-insecure",action="store_true",help="Local development only: trust unsigned Actor headers")
    parser.add_argument("--demo-seed",action="store_true",help="Isolated local demo with identity switcher; never use with production data")
    parser.add_argument("--no-ui",action="store_true",help="Disable the optional Workbench")
    parser.add_argument("--replay-db", help="Dedicated SQLite replay database shared by all workers")
    parser.add_argument("--ui-prefix", default="/ui", help="Workbench path (not the API base)")
    parser.add_argument('--dsn',default=os.environ.get('KNOWLEDGE_SDK_DSN'),help='Optional PostgreSQL connection; prefer environment for credentials')
    parser.add_argument('--pg-rls',action=argparse.BooleanOptionalAction,default=True)
    parser.add_argument('--enable-v2',action='store_true',default=False,help='Opt in to official /v2 HTTP routes (default: off)')
    parser.add_argument('--v2-issuer',default=os.environ.get('KNOWLEDGE_V2_ISSUER'),help='Trusted v2 issuer required when --enable-v2 is set')
    parser.add_argument('--nexpharma-seed',action='store_true',default=False,help='Upgrade SQLite to v7 and seed SPC-KRAS-G12D / SPC-TYK2-JH2 spaces for NexPharma Live integration')
    parser.add_argument('--nexpharma-tenant',default=os.environ.get('KNOWLEDGE_SDK_TENANT_ID','pharma-demo-tenant'),help='Tenant ID used when --nexpharma-seed is enabled')
    parser.add_argument('--enable-mcp',action='store_true',default=False,help='Opt in to /v1/mcp (default: off)')
    parser.add_argument('--no-migrate',action='store_true',default=False,help='Do not auto-migrate when starting from --dsn (default: migrate)')
    parser.add_argument('--pgvector-dims',type=int)
    parser.add_argument('--auth-mode',choices=('hmac','oidc','dual'),default='hmac')
    parser.add_argument('--oidc-issuer',default=os.environ.get('KNOWLEDGE_OIDC_ISSUER'))
    parser.add_argument('--oidc-audience',default=os.environ.get('KNOWLEDGE_OIDC_AUDIENCE'))
    parser.add_argument('--jwks-uri',default=os.environ.get('KNOWLEDGE_OIDC_JWKS_URI'))
    return parser


def parse_args(argv=None):
    parser=build_parser()
    args=parser.parse_args(argv)
    if args.enable_v2 and (not isinstance(args.v2_issuer,str) or not args.v2_issuer.strip()):
        parser.error('--enable-v2 requires --v2-issuer or KNOWLEDGE_V2_ISSUER')
    return parser, args


def main():
    parser,args=parse_args()
    oidc=None
    if args.auth_mode in ('oidc','dual'):
        if args.dev_insecure or args.demo_seed:parser.error('OIDC forbids insecure/demo modes')
        if not all((args.oidc_issuer,args.oidc_audience,args.jwks_uri)):parser.error('OIDC requires issuer, audience and HTTPS JWKS URI')
        from .oidc import OIDCAuthenticator,JWKSProvider
        oidc=OIDCAuthenticator(args.oidc_issuer,args.oidc_audience,JWKSProvider(args.jwks_uri))
    if args.dsn and args.demo_seed:parser.error('Demo seed cannot use PostgreSQL')
    if args.dsn and args.replay_db:parser.error('PostgreSQL uses shared replay storage')
    if args.demo_seed and args.host not in ("127.0.0.1", "localhost", "::1"): parser.error("Demo must bind loopback")
    if args.demo_seed and (args.dev_insecure or args.no_ui): parser.error("Demo requires signed API and UI")
    if args.demo_seed and args.db != ":memory:": parser.error("Demo seed uses an isolated in-memory database only")
    if args.dev_insecure and args.host not in ("127.0.0.1","localhost","::1"): parser.error("Insecure mode must bind loopback")
    import uvicorn
    client=None if args.dsn else LocalKnowledgeClient(SQLiteStore(args.db))
    if args.demo_seed:
        from ..ui.demo import seed_demo
        seed_demo(client)
    if args.nexpharma_seed:
        if args.dsn:
            parser.error('--nexpharma-seed is supported for local SQLite sidecar only')
        from ..storage.migration_v6 import schema_version,upgrade_v6
        from ..storage.migration_v7 import upgrade_v7
        from .v2 import seed_nexpharma_spaces
        ver=schema_version(client.store)
        if ver<6:
            upgrade_v6(client.store,owned_nonproduction=True)
        if schema_version(client.store)<7:
            upgrade_v7(client.store,owned_nonproduction=True)
        seed_nexpharma_spaces(client,tenant_id=args.nexpharma_tenant)
    auth_secret=secrets.token_hex(32) if args.demo_seed else (os.environ.get("KNOWLEDGE_AUTH_SECRET") or os.environ.get("KNOWLEDGE_SDK_HMAC_SECRET"))
    app=create_app(client,auth_secret=auth_secret,
                   dev_insecure=args.dev_insecure,enable_ui=not args.no_ui,enable_demo_switcher=args.demo_seed,
                   replay_store=SQLiteReplayStore(args.replay_db) if args.replay_db else None,
                   fallback_secrets=tuple(v.strip() for v in os.environ.get("KNOWLEDGE_AUTH_FALLBACK_SECRETS", "").split(",") if v.strip()),
                   auth_mode=args.auth_mode,oidc_authenticator=oidc,ui_prefix=args.ui_prefix,dsn=args.dsn,pg_rls=args.pg_rls,pgvector_dims=args.pgvector_dims,
                   enable_v2=args.enable_v2,v2_issuer=args.v2_issuer,enable_mcp=args.enable_mcp,migrate=not args.no_migrate)
    try: uvicorn.run(app,host=args.host,port=args.port,proxy_headers=False)
    finally:
        if client is not None:client.store.close()
if __name__=="__main__": main()
