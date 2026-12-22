from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from knowledge_sdk.connectors import CogniWeavePrecipitationConsumer
from tests.helpers import ClientCase

COGNIWEAVE_SDK_DIR = Path(
    os.environ.get("COGNIWEAVE_SDK_DIR", "/tmp/cogniweave-main")
)

HARNESS_TS = r"""
import {
  CogniWeaveMemoryResourceAdapter,
  CogniWeaveRestService,
  InMemoryCogniWeaveEngine,
  InMemoryGraphStore,
  InMemoryMetadataStore,
  InMemoryVectorStore,
  createCogniWeaveHttpServer,
  runMaintenanceTick,
} from "./src/index.ts";
import { timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";

const metadataStore = new InMemoryMetadataStore();
const graphStore = new InMemoryGraphStore();
const vectorStore = new InMemoryVectorStore();
const engine = new InMemoryCogniWeaveEngine(
  {
    environment: "service",
    metadataBackend: "memory",
    graphBackend: "memory",
    evidenceBackend: "memory",
    vectorBackend: "memory",
  },
  { metadataStore, graphStore, vectorStore },
);
const resourceAdapter = new CogniWeaveMemoryResourceAdapter(engine);
const service = new CogniWeaveRestService(engine);

const TOKEN = process.env.COGNIWEAVE_SERVICE_TOKEN || "cw_e2e_tok";
const expectedBuf = Buffer.from(TOKEN, "utf8");

const server = createCogniWeaveHttpServer(service, {
  requireAuth: true,
  resourceAdapter,
  validateToken: async (token: string) => {
    const actual = Buffer.from(token, "utf8");
    if (actual.length !== expectedBuf.length || !timingSafeEqual(actual, expectedBuf)) {
      return null;
    }
    return {
      tenantId: "tenant_a",
      userId: "kb_worker",
      roles: ["tenant_admin", "memory_gateway"],
      allowedWorkspaceIds: ["ws_1"],
    };
  },
});

const oldIso = new Date(Date.now() - 180 * 24 * 60 * 60 * 1000).toISOString();

async function seedAtom(id: string, statement: string) {
  await metadataStore.saveAtom({
    id,
    atomType: "procedure",
    scope: { workspaceId: "ws_1", projectId: "proj_1", agentId: "agent_1", visibility: "private" },
    claim: { type: "procedural", statement },
    trigger: { conditions: ["cutover"], contextTags: ["postgres", "cutover"] },
    applicability: { include: ["prod"], exclude: [] },
    provenance: { sourceEventIds: [`evt_${id}`], evidenceRefs: ["ev_1"] },
    versioning: { version: 1 },
    state: { status: "active", conflictsWith: [] },
    metrics: { confidence: 0.95, reuseCount: 4, mentionCount: 3 },
    lifecycle: { admittedAt: oldIso, lastRetrievedAt: oldIso, retentionClass: "durable" },
  });
  await engine.recoverFromCanonical();
  await runMaintenanceTick({
    metadataStore,
    graphStore,
    vectorStore,
    resourceAdapter,
    precipitationTenantId: "tenant_a",
    maxAtoms: 50,
  });
}

const ctrlServer = createServer(async (req, res) => {
  if (!req.url?.startsWith("/__test/")) {
    res.statusCode = 404;
    res.end("{}");
    return;
  }
  const chunks: Buffer[] = [];
  for await (const c of req) chunks.push(c as Buffer);
  const body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {};

  if (req.url === "/__test/seed" && req.method === "POST") {
    await seedAtom(body.id, body.statement);
    res.statusCode = 200;
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ ok: true }));
    return;
  }
  if (req.url === "/__test/enqueue-dup" && req.method === "POST") {
    const atom = await metadataStore.getAtom(body.id);
    if (!atom) {
      res.statusCode = 404;
      res.end("{}");
      return;
    }
    const evt = await resourceAdapter.enqueueKnowledgePrecipitation(atom, {
      tenantId: "tenant_a",
      correlationId: `dup_${Date.now()}`,
    });
    res.statusCode = 200;
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ eventId: evt?.eventId ?? null }));
    return;
  }
  if (req.url?.startsWith("/__test/atom/") && req.method === "GET") {
    const id = req.url.slice("/__test/atom/".length);
    const atom = await metadataStore.getAtom(id);
    res.statusCode = 200;
    res.setHeader("content-type", "application/json");
    res.end(
      JSON.stringify({
        atom: atom ?? null,
        inVector: vectorStore.hasDocument(id),
      }),
    );
    return;
  }
  if (req.url === "/__test/advance-91d-and-tick" && req.method === "POST") {
    const futureMs = Date.now() + 91 * 24 * 60 * 60 * 1000;
    const tickRes = await runMaintenanceTick({
      metadataStore,
      graphStore,
      vectorStore,
      resourceAdapter,
      precipitationTenantId: "tenant_a",
      nowMs: futureMs,
      maxAtoms: 50,
    });
    res.statusCode = 200;
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify(tickRes));
    return;
  }
  if (req.url === "/__test/seed-other-tenant" && req.method === "POST") {
    const atom = {
      id: "atom_other_tenant",
      atomType: "procedure",
      scope: { workspaceId: "ws_other", projectId: "p", agentId: "a", visibility: "private" as const },
      claim: { type: "procedural" as const, statement: "Other tenant secret procedure" },
      trigger: { conditions: [], contextTags: [] },
      applicability: { include: [], exclude: [] },
      provenance: { sourceEventIds: ["evt_other"], evidenceRefs: [] },
      versioning: { version: 1 },
      state: { status: "active" as const, conflictsWith: [] },
      metrics: { confidence: 0.95, reuseCount: 2, mentionCount: 2 },
      lifecycle: { admittedAt: oldIso, lastRetrievedAt: oldIso, retentionClass: "durable" as const },
    };
    await metadataStore.saveAtom(atom);
    const evt = await resourceAdapter.enqueueKnowledgePrecipitation(atom, { tenantId: "tenant_b" });
    res.statusCode = 200;
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ eventId: evt?.eventId ?? null }));
    return;
  }
});

server.listen(0, "127.0.0.1", () => {
  ctrlServer.listen(0, "127.0.0.1", () => {
    const addr = server.address();
    const ctrlAddr = ctrlServer.address();
    if (addr && typeof addr !== "string" && ctrlAddr && typeof ctrlAddr !== "string") {
      process.stdout.write(`READY:${addr.port}:${ctrlAddr.port}\n`);
    }
  });
});
"""


class CogniWeavePrecipitationE2ETests(ClientCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if not (COGNIWEAVE_SDK_DIR / "src" / "index.ts").exists():
            raise RuntimeError(f"CogniWeave SDK dir not found: {COGNIWEAVE_SDK_DIR}")
        cls._harness_file = COGNIWEAVE_SDK_DIR / ".tmp_kb_e2e_harness.ts"
        cls._harness_file.write_text(HARNESS_TS, encoding="utf-8")
        tsx_bin = COGNIWEAVE_SDK_DIR / "node_modules" / ".bin" / "tsx"
        cmd = [str(tsx_bin), str(cls._harness_file)]
        cls._proc = subprocess.Popen(
            cmd,
            cwd=str(COGNIWEAVE_SDK_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "COGNIWEAVE_SERVICE_TOKEN": "cw_e2e_tok"},
        )
        port_line = ""
        deadline = time.time() + 15.0
        while time.time() < deadline:
            line = cls._proc.stdout.readline().strip() if cls._proc.stdout else ""
            if line.startswith("READY:"):
                port_line = line
                break
        if not port_line:
            stderr = cls._proc.stderr.read() if cls._proc.stderr else ""
            cls._proc.terminate()
            raise RuntimeError(f"CogniWeave E2E harness failed to start: {stderr}")
        _, cw_port, ctrl_port = port_line.split(":", 2)
        cls.base_url = f"http://127.0.0.1:{cw_port}"
        cls.ctrl_url = f"http://127.0.0.1:{ctrl_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "_proc", None) is not None:
            cls._proc.terminate()
            cls._proc.wait(timeout=5)
        if getattr(cls, "_harness_file", None) is not None and cls._harness_file.exists():
            cls._harness_file.unlink()
        super().tearDownClass()

    def _helper_req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.ctrl_url}{path}",
            data=data,
            headers={"content-type": "application/json", **(headers or {})},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_01_happy_path_detachment_and_90d_purge(self):
        self._helper_req(
            "POST",
            "/__test/seed",
            {"id": "atom_happy_1", "statement": "Always verify PG checksum before replica cutover."},
        )
        consumer = CogniWeavePrecipitationConsumer(
            base_url=self.base_url,
            service_token="cw_e2e_tok",
            tenant_id="tenant_a",
            workspace_id="ws_1",
            client=self.c,
            actor=self.a,
            kb_id=self.k.kb_id,
        )
        res = consumer.poll_once()
        self.assertEqual(res.pulled, 1)
        self.assertEqual(res.ingested, 1)
        self.assertEqual(res.acked, 1)
        self.assertEqual(res.failed, 0)

        # Searchable in Knowledge SDK
        hits = self.c.search(
            self.a,
            "PG checksum replica cutover",
            mode="keyword",
        )
        self.assertTrue(len(hits.hits) >= 1)
        doc_id = hits.hits[0].doc_id

        # Outbox emptied & atom deprecated/stripped from vector index
        res2 = consumer.poll_once()
        self.assertEqual(res2.pulled, 0)
        state = self._helper_req("GET", "/__test/atom/atom_happy_1")
        self.assertEqual(state["atom"]["state"]["status"], "deprecated")
        self.assertEqual(state["atom"]["lifecycle"]["deprecationReason"], "precipitated_to_knowledge")
        self.assertEqual(state["atom"]["lifecycle"]["precipitatedKnowledgeRef"], doc_id)
        self.assertFalse(state["inVector"])

        # After 90-day grace period, maintenance tick physically purges it
        self._helper_req("POST", "/__test/advance-91d-and-tick", {})
        after_purge = self._helper_req("GET", "/__test/atom/atom_happy_1")
        self.assertIsNone(after_purge["atom"])

    def test_02_fail_safe_zero_loss_on_ingest_error(self):
        self._helper_req(
            "POST",
            "/__test/seed",
            {"id": "atom_fail_1", "statement": "Fail-safe test procedure for Outbox retry."},
        )
        should_fail = {"flag": True}

        def flaky_ingest(event, external_id, doc_id):
            if should_fail["flag"]:
                raise RuntimeError("simulated KB outage")
            return consumer_real._default_ingest(event, external_id, doc_id)

        consumer_real = CogniWeavePrecipitationConsumer(
            base_url=self.base_url,
            service_token="cw_e2e_tok",
            tenant_id="tenant_a",
            workspace_id="ws_1",
            client=self.c,
            actor=self.a,
            kb_id=self.k.kb_id,
        )
        consumer_flaky = CogniWeavePrecipitationConsumer(
            base_url=self.base_url,
            service_token="cw_e2e_tok",
            tenant_id="tenant_a",
            workspace_id="ws_1",
            ingest_fn=flaky_ingest,
        )

        failed_res = consumer_flaky.poll_once()
        self.assertEqual(failed_res.pulled, 1)
        self.assertEqual(failed_res.ingested, 0)
        self.assertEqual(failed_res.acked, 0)
        self.assertEqual(failed_res.failed, 1)

        # Atom MUST remain active before ACK
        state = self._helper_req("GET", "/__test/atom/atom_fail_1")
        self.assertEqual(state["atom"]["state"]["status"], "active")
        self.assertTrue(state["inVector"])

        # Recover and retry -> succeeds and detaches
        should_fail["flag"] = False
        ok_res = consumer_flaky.poll_once()
        self.assertEqual(ok_res.ingested, 1)
        self.assertEqual(ok_res.acked, 1)
        state_after = self._helper_req("GET", "/__test/atom/atom_fail_1")
        self.assertEqual(state_after["atom"]["state"]["status"], "deprecated")

    def test_03_idempotent_duplicate_delivery(self):
        self._helper_req(
            "POST",
            "/__test/seed",
            {"id": "atom_idem_1", "statement": "Idempotent procedure for duplicate Outbox delivery."},
        )
        consumer = CogniWeavePrecipitationConsumer(
            base_url=self.base_url,
            service_token="cw_e2e_tok",
            tenant_id="tenant_a",
            workspace_id="ws_1",
            client=self.c,
            actor=self.a,
            kb_id=self.k.kb_id,
        )
        first = consumer.poll_once()
        self.assertEqual(first.acked, 1)
        docs_before = len(self.c.list_documents(self.a, self.k.kb_id))

        # Force duplicate Outbox event for same atomId
        dup = self._helper_req("POST", "/__test/enqueue-dup", {"id": "atom_idem_1"})
        if dup.get("eventId"):
            second = consumer.poll_once()
            self.assertEqual(second.acked, 1)
        docs_after = len(self.c.list_documents(self.a, self.k.kb_id))
        self.assertEqual(docs_before, docs_after)

    def test_04_auth_and_tenant_isolation(self):
        other = self._helper_req("POST", "/__test/seed-other-tenant", {})
        other_evt = other["eventId"]
        self.assertIsNotNone(other_evt)

        # Wrong token -> 401
        bad_consumer = CogniWeavePrecipitationConsumer(
            base_url=self.base_url,
            service_token="wrong_token",
            tenant_id="tenant_a",
            workspace_id="ws_1",
            client=self.c,
            actor=self.a,
            kb_id=self.k.kb_id,
        )
        with self.assertRaises(RuntimeError) as ctx:
            bad_consumer.poll_once()
        self.assertIn("401", str(ctx.exception))

        # tenant_a cannot pull or ACK tenant_b's event
        consumer_a = CogniWeavePrecipitationConsumer(
            base_url=self.base_url,
            service_token="cw_e2e_tok",
            tenant_id="tenant_a",
            workspace_id="ws_1",
            client=self.c,
            actor=self.a,
            kb_id=self.k.kb_id,
        )
        pull_a = consumer_a.poll_once()
        self.assertEqual(pull_a.pulled, 0)
        ack_cross = consumer_a._request_json(
            "POST", "/v1/memory-resources/outbox/ack", {"eventIds": [other_evt]}
        )
        self.assertEqual(ack_cross["acknowledged"], 0)
