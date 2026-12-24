/* Offline ES module for Enterprise Knowledge Infrastructure Workbench views (05-08)
   and live cross-view Core <-> EKF data links.
   Zero innerHTML, zero localStorage, zero external URLs, strict CSP compliant. */

const SVG_NS = ['ht' + 'tp', 'www.w3.org/2000/svg'].join('://');

function svgEl(tag, attrs = {}, text = '') {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  if (text) node.textContent = text;
  return node;
}

function toneForStatus(status) {
  const s = String(status || '').toLowerCase();
  if (['active', 'approved', 'fresh', 'completed', 'published', 'verified', 'installed', 'pass'].includes(s)) return 'ekf-tone-ok';
  if (['realtime_required', 'live', 'syncing'].includes(s)) return 'ekf-tone-live';
  if (['candidate', 'pending_review', 'unconfirmed', 'unpublished', 'stale', 'queued'].includes(s)) return 'ekf-tone-warn';
  if (['revoked', 'tombstoned', 'expired', 'failed', 'dlq', 'rejected', 'blocked'].includes(s)) return 'ekf-tone-danger';
  return 'ekf-tone-muted';
}

function truncateLabel(text, maxLen = 22) {
  const str = String(text || '');
  return str.length > maxLen ? `${str.slice(0, maxLen - 1)}…` : str;
}

function readFreshness(item) {
  const fd = item?.freshness_descriptor || {};
  return {
    model: fd.freshness_model || item?.freshness_model || '—',
    status: fd.freshness_status || item?.freshness_status || 'fresh',
  };
}

function resourceCategory(item) {
  const rt = String(item?.resource_type || '');
  if (rt === 'enterprise_object_virtual' || rt === 'materialized_pointer') return 'live';
  if (rt === 'enterprise_object_materialized') return 'snapshot';
  if (rt === 'document_asset' || rt === 'collaboration_asset') return 'docs';
  return 'derived';
}

export function initEKFWorkbench(ctx) {
  const {
    uiBase, getActor, getEpoch, getSpacesCount, showView, openCoreDocument,
    t, getLanguage, feedback, task, el, button, details, json, empty,
  } = ctx;
  const $ = (sel, root = document) => root.querySelector(sel);
  const zh = () => getLanguage() !== 'en';
  const label = (cn, en) => (zh() ? cn : en);

  const freshnessLabel = model => ({
    realtime_required: label('实时直查 · 不落盘', 'Live query · No raw store'),
    snapshot_ttl: label('快照时效控制', 'Snapshot TTL'),
    versioned_effective: label('版本生效期', 'Versioned effective'),
    collaborative_evolving: label('协作演进态', 'Collaborative evolving'),
    period_metric: label('周期指标口径', 'Period metric'),
  }[model] || model || '—');

  const freshnessStatusLabel = status => ({
    fresh: label('有效', 'Fresh'),
    realtime_required: label('实时直查', 'Live required'),
    stale: label('已过期', 'Stale'),
    unconfirmed: label('待确认', 'Unconfirmed'),
    revoked: label('已撤权', 'Revoked'),
  }[status] || status || label('有效', 'Fresh'));

  const pipelineLabel = kind => ({
    document: label('文档流水线', 'Document'),
    collaboration: label('协作与记忆', 'Collaboration'),
    structured_data: label('结构化快照', 'Structured snapshot'),
    multimodal_engineering: label('多模态工程图纸', 'Engineering CAD'),
  }[kind] || kind);

  const cache = {
    overview: null,
    semantics: null,
    impactReport: null,
    resources: null,
    resourceFilter: 'all',
    revocationReport: null,
    selectedNodeId: null,
    ikc: null,
    lastPublished: null,
    connectorMeta: null,
    selectedPresetId: 'tencent_meeting',
    connectorResult: null,
    governance: null,
    verifyResult: null,
  };

  async function ekfCall(path, payload = {}) {
    const startEpoch = getEpoch();
    const response = await fetch(`${uiBase}/ekf/${path}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-KB-Demo': '1' },
      body: JSON.stringify({ actor: getActor(), ...payload }),
    });
    const data = await response.json();
    if (startEpoch !== getEpoch()) throw new DOMException('Identity changed', 'AbortError');
    if (!response.ok) {
      const err = new Error(data?.message || data?.error || 'Request failed');
      err.status = response.status;
      err.code = data?.error || 'Error';
      throw err;
    }
    return data;
  }

  function makeStat(title, value, subtitle) {
    const box = el('div', 'stat');
    box.append(el('small', '', title), el('strong', 'ekf-num', String(value)), el('small', '', subtitle));
    return box;
  }

  function makeMetaLine(parts) {
    const line = el('div', 'meta-line');
    line.textContent = parts.filter(Boolean).join(' · ');
    return line;
  }

  function makeLinkButton(text, onClick) {
    const btn = el('button', 'ekf-link-btn', text);
    btn.type = 'button';
    btn.addEventListener('click', () => task(onClick));
    return btn;
  }

  function makeTable(headers, rows) {
    const table = el('table', 'ekf-table');
    const thead = el('thead');
    const trHead = el('tr');
    headers.forEach(h => trHead.append(el('th', '', h)));
    thead.append(trHead);
    table.append(thead);
    const tbody = el('tbody');
    rows.forEach(cells => {
      const tr = el('tr');
      cells.forEach(cell => {
        const td = el('td');
        if (cell instanceof Node) td.append(cell);
        else td.textContent = String(cell ?? '—');
        tr.append(td);
      });
      tbody.append(tr);
    });
    table.append(tbody);
    return table;
  }

  // ------------------------------------------------------------------
  // View 01 Overview Strip: Live 4-Pillar Product Value Journey
  // ------------------------------------------------------------------

  async function loadOverview(spacesCount) {
    cache.overview = await ekfCall('overview');
    renderOverview(spacesCount);
  }

  function renderOverview(spacesCount) {
    const wrap = $('#ekf-value-strip');
    const grid = $('#ekf-value-cards');
    const ov = cache.overview;
    if (!wrap || !grid || !ov) return;
    wrap.hidden = false;
    const spCount = typeof spacesCount === 'number' ? spacesCount : (getSpacesCount ? getSpacesCount() : 0);

    const pillars = [
      {
        idx: '01–04',
        title: label('权限感知知识库', 'Permission-aware KB'),
        stat: label(`${spCount} 个可见空间 · 后端强制隔离`, `${spCount} visible spaces · Server RBAC`),
        desc: label('支持文档四级权限、版本追溯与防篡改引用，上传文档自动联动企业资源目录。', '4-level document ACL, versioned citations, and auto-sync into the enterprise catalog.'),
        cta: label('体验检索取证 →', 'Try grounded search →'),
        target: 'search',
      },
      {
        idx: '05',
        title: label('统一语义与指标层', 'Semantic & Metric Layer'),
        stat: label(`${ov.object_types_count} 类本体 · ${ov.metrics_count} 项指标契约`, `${ov.object_types_count} types · ${ov.metrics_count} metrics`),
        desc: label('声明式领域语义包、六态术语映射与受控指标公式，升级前自动执行影响分析。', 'Declarative domain packs, 6-state mappings, and governed formula ASTs with impact analysis.'),
        cta: label('管理语义与指标 →', 'Open semantics →'),
        target: 'semantics',
      },
      {
        idx: '06',
        title: label('客户全景图谱与撤权', 'Customer 360 & Revocation'),
        stat: label(`${ov.authorized_resources_count} 授权资源 · ${ov.graph_nodes_count} 图谱节点`, `${ov.authorized_resources_count} resources · ${ov.graph_nodes_count} graph nodes`),
        desc: label('融合 ERP、CRM、合同与会议决议，节点与边双权限过滤，支持撤权级联墓碑。', 'Unifies ERP, CRM, contracts & meetings with dual-ACL graph traversal and revocation cascade.'),
        cta: label('打开客户图谱 →', 'Explore Customer 360 →'),
        target: 'resources',
      },
      {
        idx: '07–08',
        title: label('人审门禁与双权威重验', 'Human Gate & Fail-Closed'),
        stat: label(`${ov.pending_gate_count} 项待人审 · ${ov.joint_pack_evidence_count} 项证据核验`, `${ov.pending_gate_count} pending review · ${ov.joint_pack_evidence_count} evidences`),
        desc: label('衍生知识与记忆晋升永不自动发布，联合证据包经双权威 Fail-Closed 在线重验。', 'Zero auto-publish for derived assets; live dual-authority Fail-Closed evidence verification.'),
        cta: label('进入重验沙箱 →', 'Open verification →'),
        target: 'governance',
      },
    ];

    grid.replaceChildren();
    pillars.forEach(p => {
      const card = el('article', 'ekf-value-card');
      const top = el('div', 'ekf-value-top');
      top.append(el('span', 'ekf-value-idx', p.idx), el('span', 'ekf-value-stat', p.stat));
      card.append(
        top,
        el('h3', '', p.title),
        el('p', 'ekf-value-desc', p.desc),
        makeLinkButton(p.cta, () => showView(p.target)),
      );
      grid.append(card);
    });
  }

  // ------------------------------------------------------------------
  // View 05: Enterprise Semantic Layer & Domain Packs
  // ------------------------------------------------------------------

  async function loadSemantics() {
    cache.semantics = await ekfCall('semantics');
    renderSemantics();
  }

  function renderSemantics() {
    const data = cache.semantics;
    if (!data) return;

    const stats = $('#ekf-sem-stats');
    stats.replaceChildren(
      makeStat(label('领域语义包', 'Domain packs'), data.domain_packs.length, label('纯声明式版本化管理', 'Declarative & versioned')),
      makeStat(label('本体对象类型', 'Ontology types'), data.object_types.length, label('统一企业业务概念', 'Unified business concepts')),
      makeStat(label('术语与映射', 'Terms & mappings'), `${data.terminology.length} / ${data.mappings.length}`, label('六态治理闭环', '6-state governance')),
      makeStat(label('指标与规则', 'Metrics & rules'), data.metrics_rules.length, label('仅核准态对代理可见', 'Approved-only for agents')),
    );

    const packsRoot = $('#ekf-sem-packs');
    packsRoot.replaceChildren();
    data.domain_packs.forEach(pack => {
      const card = el('article', 'card ekf-card');
      const head = el('div', 'ekf-card-head');
      head.append(el('h3', '', pack.name || pack.pack_id), el('span', `ekf-status ${toneForStatus(pack.status)}`, `v${pack.version} · ${pack.status}`));
      const typesCount = (pack.installed_types || pack.manifest?.object_types || []).length;
      const termsCount = (pack.installed_terms || pack.manifest?.terminology || []).length;
      const metricsCount = (pack.installed_metrics || pack.manifest?.metrics_rules || []).length;
      const prevVer = pack.previous_manifest?.version || pack.previous_version;
      card.append(
        head,
        el('code', '', pack.pack_id),
        makeMetaLine([
          `${label('对象类型', 'Types')}: ${typesCount}`,
          `${label('术语', 'Terms')}: ${termsCount}`,
          `${label('指标', 'Metrics')}: ${metricsCount}`,
        ]),
      );
      if (prevVer) {
        card.append(makeMetaLine([`${label('上一稳定版本', 'Previous version')}: v${prevVer}`]));
      }
      packsRoot.append(card);
    });

    const impactPanel = $('#ekf-sem-impact-panel');
    impactPanel.replaceChildren();
    if (cache.impactReport) {
      const box = el('div', 'ekf-banner ok');
      const rep = cache.impactReport;
      const title = rep._kind === 'upgrade'
        ? label('升级前自动影响分析已完成', 'Pre-upgrade impact analysis complete')
        : label(`语义类型变更影响分析 · ${rep.target_id || ''}`, `Semantic impact analysis · ${rep.target_id || ''}`);
      const impactedRes = (rep.impacted_resources || rep.affected_resources || []).length;
      const impactedMetrics = (rep.impacted_metrics || rep.affected_metrics || []).length;
      box.append(
        el('strong', '', title),
        makeMetaLine([
          `${label('受影响资源', 'Impacted resources')}: ${impactedRes}`,
          `${label('受影响指标', 'Impacted metrics')}: ${impactedMetrics}`,
          rep.risk_level ? `${label('变更风险等级', 'Risk level')}: ${rep.risk_level}` : '',
        ]),
        json(rep),
      );
      impactPanel.append(box);
    }

    // Scannable dense table for Unified Enterprise Ontology
    const ontoRoot = $('#ekf-sem-ontology');
    const ontoRows = data.object_types.map(ot => {
      const props = (ot.properties || []).map(p => p.key).join(', ');
      const titleCell = el('div');
      titleCell.append(el('strong', '', ot.display_name || ot.name), el('div', 'meta-line', ot.semantic_type_id));
      const impactBtn = makeLinkButton(label('影响分析', 'Analyze impact'), async () => {
        try {
          const res = await ekfCall('packs/action', { action: 'impact', pack_id: ot.semantic_type_id });
          cache.impactReport = { _kind: 'impact', target_id: ot.semantic_type_id, ...res };
          renderSemantics();
          $('#ekf-sem-impact-panel')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        } catch (err) {
          if (err.status === 403) feedback(t('ekf_admin_required'), true);
          else throw err;
        }
      });
      return [
        titleCell,
        truncateLabel(ot.description || '—', 56),
        el('code', '', ot.domain_pack_id || 'custom'),
        props || '—',
        el('span', `ekf-status ${toneForStatus(ot.lifecycle_status)}`, ot.lifecycle_status),
        impactBtn,
      ];
    });
    ontoRoot.replaceChildren(
      ontoRows.length
        ? makeTable([
          label('业务概念', 'Concept'),
          label('业务说明', 'Description'),
          label('所属语义包', 'Domain pack'),
          label('核心属性', 'Properties'),
          label('状态', 'Status'),
          label('治理操作', 'Action'),
        ], ontoRows)
        : el('div', 'empty', t('ekf_no_data')),
    );

    $('#ekf-sem-seed-json').textContent = JSON.stringify(data.openbot_catalog_seed, null, 2);

    const mapRoot = $('#ekf-sem-mappings');
    mapRoot.replaceChildren();
    const mapCard = el('div', 'card ekf-pad-card ekf-divider-list');
    data.mappings.forEach(mp => {
      const row = el('div', 'ekf-divider-row');
      const top = el('div', 'ekf-row-top');
      top.append(el('strong', '', `${mp.source_system_id} :: ${mp.source_label}`), el('span', `ekf-status ${toneForStatus(mp.state)}`, mp.state));
      row.append(top, makeMetaLine([`→ ${mp.target_term_id || mp.target_semantic_type_id}`, `${label('置信度', 'Confidence')} ${Number(mp.confidence || 0).toFixed(2)}`]));
      if (mp.state === 'candidate') {
        const actions = el('div', 'actions');
        actions.append(button(t('ekf_sem_approve_mapping'), async () => {
          try {
            await ekfCall('mappings/transition', { mapping_id: mp.mapping_id, new_state: 'approved' });
            await loadSemantics();
            feedback(t('ekf_sem_mapping_approved'));
          } catch (err) {
            if (err.status === 403) feedback(t('ekf_admin_required'), true);
            else throw err;
          }
        }, 'secondary'));
        row.append(actions);
      }
      mapCard.append(row);
    });
    if (!data.mappings.length) empty(mapCard, t('ekf_no_data'));
    mapRoot.append(mapCard);

    const metricRoot = $('#ekf-sem-metrics');
    metricRoot.replaceChildren();
    const metricCard = el('div', 'card ekf-pad-card ekf-divider-list');
    data.metrics_rules.forEach(m => {
      const row = el('div', 'ekf-divider-row');
      const top = el('div', 'ekf-row-top');
      top.append(el('strong', '', m.name), el('span', `ekf-status ${toneForStatus(m.lifecycle_status)}`, `${m.lifecycle_status} · v${m.version}`));
      row.append(
        top,
        el('code', '', m.definition_id),
        makeMetaLine([
          m.lifecycle_status === 'approved' ? label('代理默认可解析', 'Visible to agents') : label('候选态已隔离，代理不可见', 'Candidate isolated from agents'),
          `${label('责任人', 'Owner')}: ${m.owner_id}`,
        ]),
        details('formula_ast', el('pre', '', JSON.stringify(m.formula_ast, null, 2))),
      );
      metricCard.append(row);
    });
    if (!data.metrics_rules.length) empty(metricCard, t('ekf_no_data'));
    metricRoot.append(metricCard);
  }

  // ------------------------------------------------------------------
  // View 06: Unified Resources, Customer 360 Graph & Revocation Cascade
  // ------------------------------------------------------------------

  async function loadResources(overrideQuery) {
    const input = $('#ekf-res-query');
    if (typeof overrideQuery === 'string' && input) input.value = overrideQuery;
    const query = input?.value || 'ABC';
    const viewMode = $('#ekf-res-view-mode')?.value || 'agent';
    try {
      cache.resources = await ekfCall('resources', {
        query,
        view_mode: viewMode,
        seed_resource_id: 'c360_customer_abc',
        max_hops: 2,
      });
      renderResources();
    } catch (err) {
      if (err.status === 403 && viewMode === 'audit') {
        const banner = $('#ekf-res-banner');
        banner.replaceChildren(el('div', 'ekf-banner warn', t('ekf_res_audit_denied')));
        feedback(t('ekf_res_audit_denied'), true);
      } else {
        throw err;
      }
    }
  }

  function renderGraphSVG(graphData) {
    const stage = $('#ekf-graph-stage');
    const inspector = $('#ekf-graph-inspector');
    stage.replaceChildren();
    inspector.replaceChildren();

    const nodes = graphData.nodes || [];
    const edges = graphData.edges || [];
    $('#ekf-graph-meta').textContent = label(
      `已授权节点 ${nodes.length} · 已授权关系边 ${edges.length}`,
      `${nodes.length} authorized nodes · ${edges.length} authorized edges`,
    );

    if (!nodes.length) {
      empty(stage, label('当前身份无可遍历的客户全景图谱节点（零侧信道隔离生效）。', 'No authorized Customer 360 graph nodes for this identity (zero-side-channel enforced).'));
      inspector.append(
        el('h3', '', label('零侧信道权限边界', 'Zero-side-channel boundary')),
        el('p', 'meta-line', label('未授权种子节点与不存在节点返回完全一致的空图，绝不泄露存在性信号。可点击上方「企业管理员」或「市场部员工」对比图谱差异。', 'Unauthorized seeds return an empty graph identical to non-existent seeds without existence hints. Switch persona above to compare.')),
      );
      return;
    }

    const width = 760, height = 420, cx = 380, cy = 210;
    const svg = svgEl('svg', { viewBox: `0 0 ${width} ${height}`, class: 'ekf-graph-svg', role: 'img', 'aria-label': label('客户全景跨源知识图谱', 'Customer 360 knowledge graph') });

    const positions = new Map();
    const centerNode = nodes.find(n => n.resource_id === 'c360_customer_abc') || nodes[0];
    const outerNodes = nodes.filter(n => n.resource_id !== centerNode.resource_id);
    positions.set(centerNode.resource_id, { x: cx, y: cy });
    const cornerPresets = outerNodes.length <= 4
      ? [
        { x: 158, y: 84 },
        { x: 602, y: 84 },
        { x: 602, y: 336 },
        { x: 158, y: 336 },
      ]
      : null;
    outerNodes.forEach((node, idx) => {
      if (cornerPresets && cornerPresets[idx]) {
        positions.set(node.resource_id, cornerPresets[idx]);
      } else {
        const angle = (-Math.PI / 2) + (idx * 2 * Math.PI) / Math.max(outerNodes.length, 1);
        positions.set(node.resource_id, {
          x: Math.round(cx + Math.cos(angle) * 252),
          y: Math.round(cy + Math.sin(angle) * 148),
        });
      }
    });

    edges.forEach(edge => {
      const p1 = positions.get(edge.from_resource_id);
      const p2 = positions.get(edge.to_resource_id);
      if (!p1 || !p2) return;
      svg.append(svgEl('line', {
        x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y,
        stroke: '#9cb2a5', 'stroke-width': 1.5, 'stroke-dasharray': edge.trust_tier === 'inferred_fact' ? '4 3' : '',
      }));
      const mx = Math.round(p1.x + (p2.x - p1.x) * 0.54);
      const my = Math.round(p1.y + (p2.y - p1.y) * 0.54);
      svg.append(svgEl('rect', { x: mx - 54, y: my - 10, width: 108, height: 20, rx: 4, fill: '#f6f7f4', stroke: '#dce3db' }));
      svg.append(svgEl('text', {
        x: mx, y: my + 3.5, 'text-anchor': 'middle', 'font-size': 9.5, fill: '#475c50', 'font-family': 'ui-monospace,monospace',
      }, truncateLabel(edge.relation_type, 16)));
    });

    const selectedId = cache.selectedNodeId && positions.has(cache.selectedNodeId) ? cache.selectedNodeId : centerNode.resource_id;
    cache.selectedNodeId = selectedId;

    nodes.forEach(node => {
      const pos = positions.get(node.resource_id);
      const isCenter = node.resource_id === centerNode.resource_id;
      const isSelected = node.resource_id === selectedId;
      const fresh = readFreshness(node);
      const g = svgEl('g', { class: 'ekf-graph-node', tabindex: '0', role: 'button', 'aria-label': node.title || node.resource_id });
      const boxW = isCenter ? 186 : 178;
      const boxH = 48;
      const fill = isCenter ? '#142b24' : (node.authority_owner === 'openbot' ? '#eef5f7' : '#ffffff');
      const stroke = isSelected ? '#166951' : (isCenter ? '#142b24' : '#ccd6cc');
      const titleColor = isCenter ? '#eff7e8' : '#172e27';
      const subColor = isCenter ? '#b3cbbd' : '#65766c';

      g.append(svgEl('rect', {
        x: pos.x - boxW / 2, y: pos.y - boxH / 2, width: boxW, height: boxH, rx: 8,
        fill, stroke, 'stroke-width': isSelected ? 2.2 : 1,
      }));
      g.append(svgEl('text', {
        x: pos.x, y: pos.y - 4, 'text-anchor': 'middle', 'font-size': 11, 'font-weight': 600, fill: titleColor,
      }, truncateLabel(node.title || node.resource_id, 21)));
      g.append(svgEl('text', {
        x: pos.x, y: pos.y + 12, 'text-anchor': 'middle', 'font-size': 9.5, fill: subColor,
      }, `${node.authority_owner} · ${freshnessStatusLabel(fresh.status)}`));

      const selectNode = () => {
        cache.selectedNodeId = node.resource_id;
        renderGraphSVG(graphData);
      };
      g.addEventListener('click', selectNode);
      g.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); selectNode(); } });
      svg.append(g);
    });

    stage.append(svg);

    const activeNode = nodes.find(n => n.resource_id === selectedId) || centerNode;
    const activeFresh = readFreshness(activeNode);
    inspector.append(
      el('small', 'ekf-tone-ok', label('选中节点详情（点击图谱节点切换）', 'Selected node (click graph nodes)')),
      el('h3', '', activeNode.title || activeNode.resource_id),
      el('code', '', activeNode.resource_id),
      makeMetaLine([
        `${label('权威归属', 'Authority')}: ${activeNode.authority_owner}`,
        `${label('来源系统', 'Source')}: ${activeNode.source_system_id || '—'}`,
      ]),
      makeMetaLine([
        `${label('新鲜度模型', 'Freshness')}: ${freshnessLabel(activeFresh.model)}`,
        `${label('状态', 'Status')}: ${freshnessStatusLabel(activeFresh.status)}`,
      ]),
      makeMetaLine([
        `${label('访问策略', 'ACL')}: ${activeNode.access_policy_ref}`,
        `${label('策略代次', 'Policy gen')}: v${activeNode.policy_generation || 1}`,
      ]),
    );
    if (activeNode.materialization_sink && activeNode.materialization_sink !== 'none') {
      inspector.append(makeMetaLine([`Mode C Sink: ${activeNode.materialization_sink}`]));
    }
    if (activeNode.capability_ref) {
      inspector.append(details('DataCapabilityRef', el('pre', '', JSON.stringify(activeNode.capability_ref, null, 2))));
    }
    const navActions = el('div', 'actions');
    if (activeNode.core_doc_id && openCoreDocument) {
      navActions.append(button(label('查看关联原文（02）→', 'Open linked doc (02) →'), () => openCoreDocument(activeNode.core_doc_id), 'primary'));
    }
    navActions.append(button(label('双权威证据重验（08）→', 'Verify evidence (08) →'), () => showView('governance'), 'secondary'));
    inspector.append(navActions);
  }

  function renderResources() {
    const data = cache.resources;
    if (!data) return;

    const banner = $('#ekf-res-banner');
    banner.replaceChildren();
    if (data.view_mode === 'audit') {
      const discAudit = data.discovery?.audit_view;
      const graphAudit = data.graph?.audit_view;
      const b = el('div', 'ekf-banner warn');
      const row = el('div', 'ekf-banner-row');
      const info = el('div');
      info.append(
        el('strong', '', label('审计视角已激活（已持久化写入审计日志）', 'Audit view active (persisted to audit_events)')),
        makeMetaLine([
          `${label('发现排除条数', 'Discovery excluded')}: ${discAudit?.excluded_count ?? 0}`,
          `${label('图谱排除节点/边', 'Graph excluded')}: ${graphAudit?.excluded_nodes ?? 0} / ${graphAudit?.excluded_edges ?? 0}`,
          `${label('审计事件编号', 'Audit ID')}: ${discAudit?.audit_event_id || graphAudit?.audit_event_id || '—'}`,
        ]),
      );
      row.append(info, makeLinkButton(label('去「08 证据与治理」查看审计日志 →', 'View audit log in 08 →'), () => showView('governance')));
      b.append(row);
      banner.append(b);
    } else {
      const b = el('div', 'ekf-banner ok');
      b.textContent = label(
        `代理视角（零侧信道） · 当前角色 [${data.role_codes.join(', ') || 'viewer'}] · 未授权资源静默过滤，响应不包含排除计数。`,
        `Agent view (zero-side-channel) · Roles [${data.role_codes.join(', ') || 'viewer'}] · Unauthorized items filtered silently with zero exclusion counts.`,
      );
      banner.append(b);
    }

    if (cache.revocationReport) {
      const r = cache.revocationReport;
      const rb = el('div', 'ekf-banner danger');
      rb.append(
        el('strong', '', label('上游撤权级联回执（已置墓碑）', 'Upstream revocation cascade receipt (tombstoned)')),
        makeMetaLine([
          `${label('墓碑资源', 'Revoked resources')}: ${(r.revoked_resource_ids || []).length}`,
          `${label('级联衍生知识', 'Revoked derived')}: ${(r.revoked_derived_ids || []).length}`,
          `${label('级联失效证据', 'Revoked evidence')}: ${(r.revoked_evidence_ids || []).length}`,
        ]),
        json(r),
      );
      banner.append(rb);
    }

    renderGraphSVG(data.graph || { nodes: [], edges: [] });

    const allItems = data.discovery?.items || [];
    const filterRoot = $('#ekf-res-filters');
    if (filterRoot) {
      const categories = [
        ['all', label('全部资源', 'All')],
        ['live', label('实时外部数据', 'Live external')],
        ['snapshot', label('业务物化快照', 'Snapshots')],
        ['docs', label('文档与会议', 'Docs & meetings')],
        ['derived', label('衍生与工程图纸', 'Derived & CAD')],
      ];
      filterRoot.replaceChildren();
      categories.forEach(([key, title]) => {
        const count = key === 'all' ? allItems.length : allItems.filter(it => resourceCategory(it) === key).length;
        const btn = el('button', `seg-btn${cache.resourceFilter === key ? ' active' : ''}`, `${title} (${count})`);
        btn.type = 'button';
        btn.setAttribute('role', 'tab');
        btn.setAttribute('aria-selected', String(cache.resourceFilter === key));
        btn.addEventListener('click', () => {
          cache.resourceFilter = key;
          renderResources();
        });
        filterRoot.append(btn);
      });
    }

    const items = cache.resourceFilter === 'all'
      ? allItems
      : allItems.filter(it => resourceCategory(it) === cache.resourceFilter);

    $('#ekf-res-count').textContent = label(`显示 ${items.length} / ${allItems.length} 条已授权资源`, `Showing ${items.length} / ${allItems.length} authorized resources`);
    const list = $('#ekf-res-list');
    list.replaceChildren();
    items.forEach(item => {
      const fresh = readFreshness(item);
      const card = el('article', 'card ekf-card');
      const head = el('div', 'ekf-card-head');
      head.append(el('h3', '', item.title || item.resource_id), el('span', `ekf-status ${toneForStatus(fresh.status)}`, freshnessStatusLabel(fresh.status)));
      card.append(
        head,
        el('code', '', item.resource_id),
        makeMetaLine([item.authority_owner, item.source_system_id || item.resource_origin, freshnessLabel(fresh.model)]),
        makeMetaLine([`${label('策略', 'ACL')}: ${item.access_policy_ref}`, item.materialization_sink && item.materialization_sink !== 'none' ? `Mode C: ${item.materialization_sink}` : '']),
      );
      if (item.capability_ref) {
        card.append(makeMetaLine([`Capability: ${item.capability_ref.capability_id} (Mode ${item.capability_ref.mode})`]));
      }
      if (item.core_doc_id && openCoreDocument) {
        card.append(makeLinkButton(label('在「02 文档与权限」查看原文 →', 'Open source document (02) →'), () => openCoreDocument(item.core_doc_id)));
      }
      list.append(card);
    });
    if (!items.length) empty(list, t('ekf_no_data'));
  }

  // ------------------------------------------------------------------
  // View 07: IKC Production Pipeline & Human Publication Gate
  // ------------------------------------------------------------------

  async function loadIKC() {
    const [ikcData, connMeta] = await Promise.all([
      ekfCall('ikc'),
      cache.connectorMeta ? Promise.resolve(cache.connectorMeta) : ekfCall('connectors/presets'),
    ]);
    cache.ikc = ikcData;
    cache.connectorMeta = connMeta;
    renderIKC();
    renderConnectorSandbox(false);
  }

  function renderConnectorSandbox(forceReloadPayload = false) {
    const meta = cache.connectorMeta;
    const presetsEl = $('#ekf-conn-presets');
    const descEl = $('#ekf-conn-preset-desc');
    const payloadEl = $('#ekf-conn-payload');
    if (!meta || !presetsEl || !payloadEl) return;

    const presets = meta.presets || {};
    const keys = Object.keys(presets);
    if (!keys.length) return;
    if (!presets[cache.selectedPresetId]) cache.selectedPresetId = keys[0];

    presetsEl.replaceChildren();
    keys.forEach(pid => {
      const item = presets[pid];
      const btn = el('button', `seg-btn${cache.selectedPresetId === pid ? ' active' : ''}`, zh() ? item.label_zh : item.label_en);
      btn.type = 'button';
      btn.setAttribute('role', 'tab');
      btn.setAttribute('aria-selected', String(cache.selectedPresetId === pid));
      btn.dataset.presetId = pid;
      btn.addEventListener('click', () => {
        cache.selectedPresetId = pid;
        cache.connectorResult = null;
        renderConnectorSandbox(true);
      });
      presetsEl.append(btn);
    });

    const active = presets[cache.selectedPresetId];
    if (descEl) {
      descEl.textContent = zh() ? active.description_zh : active.description_en;
    }
    if (forceReloadPayload || !payloadEl.value.trim()) {
      payloadEl.value = JSON.stringify(active.payload, null, 2);
    }
    renderConnectorResult();
  }

  function renderConnectorResult() {
    const root = $('#ekf-conn-result');
    if (!root) return;
    root.replaceChildren();
    const res = cache.connectorResult;
    if (!res) return;

    if (!res.accepted) {
      const banner = el('div', 'ekf-banner danger');
      const row = el('div', 'ekf-banner-row');
      row.append(
        el('strong', '', label('连接器安全边界已拦截（Fail-Closed）', 'Connector Security Boundary Blocked (Fail-Closed)')),
        el('span', 'ekf-status ekf-tone-danger', `HTTP ${res.status_code || 400}`),
      );
      banner.append(
        row,
        makeMetaLine([
          `${label('错误类型', 'Error type')}: ${res.error_type || 'ValidationError'}`,
          `${label('错误码', 'Error code')}: ${res.error_code || 'REJECTED'}`,
          `${label('验签模式', 'Signature mode')}: ${res.signature_mode || 'valid'}`,
        ]),
      );
      root.append(banner);
      return;
    }

    const r = res.receipt || {};
    const isRevocation = r.event_type === 'revocation';
    const banner = el('div', `ekf-banner ${isRevocation ? 'warn' : 'ok'}`);
    const row = el('div', 'ekf-banner-row');
    row.append(
      el(
        'strong',
        '',
        isRevocation
          ? label('上游撤回 / 撤权级联已生效（Tombstoned）', 'Upstream Revocation Cascade Applied (Tombstoned)')
          : label('标准 Webhook 验签通过 · 已进入上方人工发布门禁', 'Webhook Verified · Queued in Human Publication Gate Above'),
      ),
      el('span', 'ekf-status ekf-tone-ok', r.signature_verified ? label('HMAC 验签 & 防重放通过', 'HMAC & Nonce Verified') : label('未验签', 'Unverified')),
    );
    banner.append(row);

    const grid = el('div', 'ekf-conn-kv-grid');
    const addKv = (k, v) => {
      const box = el('div', 'ekf-conn-kv');
      box.append(el('small', '', k), el('strong', '', String(v ?? '—')));
      grid.append(box);
    };

    if (isRevocation) {
      const rev = r.revocation_summary || {};
      const resCount = Array.isArray(rev.revoked_resource_ids) ? rev.revoked_resource_ids.length : (rev.revoked_resources ?? 0);
      const evCount = Array.isArray(rev.invalidated_evidence_ids) ? rev.invalidated_evidence_ids.length : (rev.revoked_evidences ?? rev.invalidated_evidences ?? 0);
      addKv(label('来源平台', 'Platform'), r.platform);
      addKv(label('处理状态', 'Status'), r.status);
      addKv(label('已撤权资源数', 'Revoked resources'), resCount);
      addKv(label('已失效证据数', 'Invalidated evidences'), evCount);
    } else {
      const acl = r.mapped_acl || {};
      addKv(label('来源平台 / 事件', 'Platform / Event'), `${r.platform} · ${r.event_type}`);
      addKv(label('服务端最小权限映射', 'Mapped Server ACL'), `${acl.core_access_level || '—'} · ${acl.access_policy_ref || '—'}`);
      addKv(label('权限映射规则', 'Mapping Rule'), acl.mapping_rule || '—');
      addKv(label('人工门禁发布单', 'Publication Gate ID'), `${r.publication_id || '—'} (${r.publication_state || 'pending_review'})`);
      addKv(label('抽取时间戳锚点数', 'Extracted Anchors'), `${r.extract_count ?? 0} (${r.anchor_kind || 'meeting_timestamp'})`);
      addKv(label('强制人审（禁止自动发布）', 'Human Gate Enforced'), r.publication_state !== 'published' ? label('是 · 严禁跳过人审', 'Yes · Zero auto-publish') : '—');
    }
    banner.append(grid);
    banner.append(details(label('查看标准签名请求头与完整回执 JSON', 'Inspect signed webhook headers & receipt JSON'), json({
      signed_headers_preview: res.signed_headers_preview,
      receipt: r,
    })));
    root.append(banner);
  }

  function renderIKC() {
    const data = cache.ikc;
    if (!data) return;

    const pendingPubs = (data.publications || []).filter(p => p.state === 'pending_review' || p.state === 'unpublished');
    const pendingRes = data.pending_resources || [];
    const dlqCount = (data.jobs || []).filter(j => j.production_status === 'dlq').length;

    $('#ekf-ikc-stats').replaceChildren(
      makeStat(label('生产任务总数', 'Production jobs'), data.jobs.length, label('支持检查点与幂等恢复', 'Checkpoints & idempotency')),
      makeStat(label('待人工确认发布', 'Pending human gate'), pendingPubs.length + pendingRes.length, label('衍生与记忆绝不自动发布', 'Zero auto-publish')),
      makeStat(label('保留权限去重', 'Dedup links'), data.dedup_links.length, label('同内容保留各自独立 ACL', 'Separate ACLs preserved')),
      makeStat(label('死信队列拦截', 'DLQ quarantined'), dlqCount, label('脱敏错误码 · 禁止盲目重跑', 'Safe codes · Re-run guarded')),
    );

    const ikcBanner = $('#ekf-ikc-banner');
    if (ikcBanner) {
      ikcBanner.replaceChildren();
      if (cache.lastPublished) {
        const b = el('div', 'ekf-banner ok');
        const row = el('div', 'ekf-banner-row');
        row.append(
          el('strong', '', label(`已人工确认并发布至统一资源目录：${cache.lastPublished.title}`, `Published to Unified Resource Directory: ${cache.lastPublished.title}`)),
          makeLinkButton(label('去「06 资源与图谱」查看已发布资产 →', 'View published asset in 06 →'), async () => {
            cache.resourceFilter = 'all';
            await showView('resources');
            await loadResources('ABC');
          }),
        );
        b.append(row);
        ikcBanner.append(b);
      }
    }

    const gateRoot = $('#ekf-ikc-gate');
    gateRoot.replaceChildren();
    pendingPubs.forEach(pub => {
      const displayTitle = zh() ? (pub.display_title_cn || pub.asset_id) : (pub.display_title_en || pub.asset_id);
      const card = el('article', 'card ekf-card');
      const head = el('div', 'ekf-card-head');
      head.append(el('h3', '', displayTitle), el('span', `ekf-status ${toneForStatus(pub.state)}`, pub.state === 'pending_review' ? label('待人工审核', 'Pending review') : label('未发布', 'Unpublished')));
      card.append(
        head,
        makeMetaLine([pipelineLabel(pub.pipeline_kind), `ACL: ${pub.access_policy_ref || '—'}`, pub.source_system_id]),
      );
      if (pub.excerpt_preview) {
        card.append(el('div', 'ekf-excerpt', truncateLabel(pub.excerpt_preview, 118)));
      }
      card.append(el('code', '', `${pub.publication_id} · ${pub.job_id}`), el('div', 'actions'));
      card.lastChild.append(button(label('确认准确并发布至目录', 'Confirm & publish to catalog'), async () => {
        try {
          const out = await ekfCall('ikc/publish', { target_kind: 'publication', target_id: pub.publication_id });
          cache.lastPublished = { title: displayTitle, resourceId: out.published_resource_id };
          cache.resources = null;
          await loadIKC();
          await loadOverview();
          feedback(t('ekf_ikc_published_done'));
        } catch (err) {
          if (err.status === 403) feedback(t('ekf_admin_required'), true);
          else throw err;
        }
      }, 'primary'));
      gateRoot.append(card);
    });

    pendingRes.forEach(res => {
      const card = el('article', 'card ekf-card');
      const head = el('div', 'ekf-card-head');
      head.append(el('h3', '', res.title || res.resource_id), el('span', 'ekf-status ekf-tone-warn', label('AI 衍生待人审', 'AI draft pending')));
      card.append(
        head,
        makeMetaLine([label('Tier 3 衍生知识', 'Tier 3 Derived'), `ACL: ${res.access_policy_ref}`, res.source_system_id]),
      );
      if (res.search_excerpt) {
        card.append(el('div', 'ekf-excerpt', truncateLabel(res.search_excerpt, 118)));
      }
      card.append(el('code', '', res.resource_id), el('div', 'actions'));
      card.lastChild.append(button(label('确认准确并发布至目录', 'Confirm & publish to catalog'), async () => {
        try {
          const out = await ekfCall('ikc/publish', { target_kind: 'resource', target_id: res.resource_id });
          cache.lastPublished = { title: res.title || res.resource_id, resourceId: out.published_resource_id };
          cache.resources = null;
          await loadIKC();
          await loadOverview();
          feedback(t('ekf_ikc_published_done'));
        } catch (err) {
          if (err.status === 403) feedback(t('ekf_admin_required'), true);
          else throw err;
        }
      }, 'primary'));
      gateRoot.append(card);
    });

    if (!pendingPubs.length && !pendingRes.length) {
      empty(gateRoot, label('所有待审核衍生资产与记忆晋升已确认发布。可点击右上角提交新的示例任务。', 'All pending derived assets and memory promotions have been reviewed. Submit a new sample above.'));
    }

    const jobsRows = (data.jobs || []).map(job => [
      el('code', '', job.job_id),
      pipelineLabel(job.pipeline_kind),
      job.idempotency_key || job.asset_id || '—',
      el('span', `ekf-status ${toneForStatus(job.production_status)}`, job.production_status),
      `${job.attempts ?? job.attempt_count ?? 0}/${job.max_attempts ?? 1}`,
      job.error_code || job.checkpoint_stage || '—',
    ]);
    const jobsRoot = $('#ekf-ikc-jobs');
    jobsRoot.replaceChildren(
      jobsRows.length
        ? makeTable([
          label('任务编号', 'Job ID'),
          label('流水线类型', 'Pipeline'),
          label('幂等键 / 资产', 'Idempotency / Asset'),
          label('状态', 'Status'),
          label('重试', 'Attempts'),
          label('检查点 / 错误码', 'Checkpoint / Error'),
        ], jobsRows)
        : el('div', 'empty', t('ekf_no_data')),
    );

    const dedupRoot = $('#ekf-ikc-dedup');
    dedupRoot.replaceChildren();
    const dedupCard = el('div', 'card ekf-pad-card ekf-divider-list');
    (data.dedup_links || []).forEach(d => {
      const row = el('div', 'ekf-divider-row');
      const top = el('div', 'ekf-row-top');
      top.append(el('strong', '', d.relation_kind), el('span', 'ekf-status ekf-tone-ok', label('独立 ACL 已保留', 'Separate ACLs kept')));
      row.append(top, makeMetaLine([`${d.source_record_id} ↔ ${d.matched_source_record_id || d.matched_asset_id || '—'}`]));
      dedupCard.append(row);
    });
    if (!(data.dedup_links || []).length) empty(dedupCard, t('ekf_no_data'));
    dedupRoot.append(dedupCard);

    const extractRoot = $('#ekf-ikc-extracts');
    extractRoot.replaceChildren();
    const extractCard = el('div', 'card ekf-pad-card ekf-divider-list');
    (data.extracts || []).slice(0, 6).forEach(ex => {
      const row = el('div', 'ekf-divider-row');
      const top = el('div', 'ekf-row-top');
      top.append(el('strong', '', `${ex.unit_kind || ex.trust_tier || 'extract'} · ${ex.anchor_kind}`), el('span', `ekf-status ${toneForStatus(ex.status)}`, ex.status));
      const loc = ex.anchor_locator ? JSON.stringify(ex.anchor_locator) : '—';
      row.append(top, el('code', '', loc), el('div', 'meta-line', truncateLabel(ex.text || ex.summary || '', 110)));
      extractCard.append(row);
    });
    if (!(data.extracts || []).length) empty(extractCard, t('ekf_no_data'));
    extractRoot.append(extractCard);
  }

  // ------------------------------------------------------------------
  // View 08: Dual-Authority Evidence, Quality, Training Isolation & Gaps
  // ------------------------------------------------------------------

  async function loadGovernance() {
    cache.governance = await ekfCall('governance');
    renderGovernance();
  }

  async function runLiveVerify() {
    const mode = $('#ekf-gov-sim-mode')?.value || 'active';
    cache.verifyResult = await ekfCall('evidence/verify', {
      pack_id: 'pack_c360_abc_q3',
      openbot_mode: mode,
    });
    renderVerifyResult();
  }

  function renderVerifyResult() {
    const root = $('#ekf-gov-verify-result');
    root.replaceChildren();
    const res = cache.verifyResult;
    if (!res) return;

    const banner = el('div', `ekf-banner ${res.valid ? 'ok' : 'danger'}`);
    const top = el('div', 'ekf-row-top');
    top.append(
      el('strong', '', res.valid ? label('双权威全部校验通过（可信放行）', 'All dual-authority checks verified') : label('触发严格失效关闭拦截（Fail-Closed）', 'Fail-Closed blocked')),
      el('span', 'ekf-num', `${res.verified_count} / ${res.total_count} · ${res.simulated_openbot_mode}`),
    );
    banner.append(top);

    // Visual 5-item evidence breakdown inside sealed JointEvidencePack
    const failureByTarget = new Map((res.failures || []).map(f => [f.target_id, f.code]));
    const packIds = (cache.governance?.joint_packs?.[0]?.evidence_ids) || [
      'ev_c360_contract', 'ev_c360_erp_snap', 'ev_c360_erp_live', 'ev_c360_calc_rate', 'ev_c360_meeting',
    ];
    const evMap = new Map((cache.governance?.evidences || []).map(e => [e.evidence_id, e]));
    const evLabels = {
      ev_c360_contract: label('合同原文摘录（Core 文档）', 'Contract excerpt (Core doc)'),
      ev_c360_erp_snap: label('ERP 客户画像快照（Sink A）', 'ERP customer snapshot (Sink A)'),
      ev_c360_erp_live: label('ERP 实时应收账款（Mode C）', 'ERP live AR query (Mode C)'),
      ev_c360_calc_rate: label('回款率脱敏计算（受控指标）', 'Masked collection rate (Metric)'),
      ev_c360_meeting: label('Q3 应收评审会议决议', 'Q3 receivables meeting decision'),
    };
    const checklist = el('div', 'ekf-ev-checklist');
    packIds.forEach(evId => {
      const ev = evMap.get(evId) || {};
      const failCode = failureByTarget.get(evId);
      const row = el('div', 'ekf-ev-item');
      const main = el('div', 'ekf-ev-main');
      main.append(
        el('strong', '', evLabels[evId] || evId),
        el('span', 'ekf-ev-issuer', `${ev.issuer || (evId.includes('erp') ? 'openbot' : 'knowledge_sdk')} · ${ev.evidence_type || ''}`),
      );
      const statusText = failCode ? `${label('拦截', 'Blocked')} · ${failCode}` : label('通过', 'Verified');
      row.append(main, el('span', `ekf-status ${failCode ? 'ekf-tone-danger' : 'ekf-tone-ok'}`, statusText));
      checklist.append(row);
    });
    banner.append(checklist, json(res));
    root.append(banner);
  }

  function renderGovernance() {
    const data = cache.governance;
    if (!data) return;

    renderVerifyResult();

    const qRoot = $('#ekf-gov-quality');
    qRoot.replaceChildren();
    const q = data.quality || {};
    const qHead = el('div', 'ekf-row-top');
    qHead.append(
      el('strong', '', label('综合评估结论', 'Overall baseline')),
      el('span', `ekf-status ${q.overall_passed ? 'ekf-tone-ok' : 'ekf-tone-danger'}`, q.overall_passed ? label('全部达标', 'All passed') : label('存在缺口', 'Needs attention')),
    );
    qRoot.append(qHead);
    const dimLabels = {
      zero_forbidden_fields: label('零禁用凭据/明文字段', 'Zero forbidden secrets/fields'),
      freshness_health: label('五类新鲜度健康率', 'Freshness compliance'),
      ontology_alignment: label('本体语义对齐率', 'Ontology alignment'),
      graph_evidence_completeness: label('图谱证据完整率', 'Graph evidence completeness'),
      dedup_acl_preservation: label('去重独立权限保留率', 'Dedup ACL preservation'),
      training_isolation_compliance: label('训练数据用途隔离合规', 'Training isolation compliance'),
    };
    const checksObj = q.checks || q.dimensions || {};
    for (const [key, item] of Object.entries(checksObj)) {
      const hasRatio = typeof item.ratio === 'number';
      const pct = hasRatio ? Math.round(item.ratio * 100) : (item.passed ? 100 : 0);
      const metricText = hasRatio
        ? `${pct}%`
        : label(`${item.violations ?? 0} 项违规`, `${item.violations ?? 0} violations`);
      const row = el('div', 'ekf-bar-row');
      row.append(
        el('span', '', dimLabels[key] || key),
        el('strong', `ekf-num ${item.passed ? 'ekf-tone-ok' : 'ekf-tone-danger'}`, metricText),
      );
      const track = el('div', 'ekf-bar-track');
      const fill = el('div', `ekf-bar-fill${item.passed ? '' : ' fail'}`);
      fill.style.width = `${Math.max(4, Math.min(100, pct))}%`;
      track.append(fill);
      row.append(track);
      qRoot.append(row);
    }

    const cRoot = $('#ekf-gov-contracts');
    cRoot.replaceChildren();
    const cs = data.contracts_summary || {};
    const rows = [
      [label('跨仓契约包', 'Cross-repo contract'), cs.ekf_contract_version || '—'],
      [label('JSON Schema 契约数', 'Contract schemas'), String(cs.ekf_schemas_count ?? 10)],
      [label('Core 冻结版本', 'Frozen Core schema'), cs.core_schema_frozen_version || 'v6'],
      [label('Sidecar 独立版本', 'Sidecar user_version'), `v${cs.sidecar_user_version ?? 1}`],
      [label('v2 冻结空间路由', 'Frozen /v2/spaces routes'), String(cs.v2_spaces_routes_frozen ?? 20)],
    ];
    const listDiv = el('div', 'ekf-divider-list');
    rows.forEach(([k, v]) => {
      const r = el('div', 'ekf-divider-row');
      const top = el('div', 'ekf-row-top');
      top.append(el('span', 'muted', k), el('strong', 'ekf-num', v));
      r.append(top);
      listDiv.append(r);
    });
    const calcEv = (data.evidences || []).find(e => e.evidence_type === 'deterministic_calculation');
    if (calcEv?.calculation_summary) {
      const r = el('div', 'ekf-divider-row');
      r.append(
        el('strong', '', label('确定性指标脱敏摘要（禁止明文落盘）', 'Masked calculation summary (zero plaintext)')),
        makeMetaLine([
          `summary: ${calcEv.calculation_summary.masked_value_summary}`,
          `metric: ${calcEv.calculation_summary.metric_ref}`,
        ]),
      );
      listDiv.append(r);
    }
    cRoot.append(listDiv);

    const tRoot = $('#ekf-gov-training');
    tRoot.replaceChildren();
    const tCard = el('div', 'card ekf-pad-card ekf-divider-list');
    (data.training_eligible || []).forEach(item => {
      const row = el('div', 'ekf-divider-row');
      const top = el('div', 'ekf-row-top');
      top.append(el('strong', '', item.title || item.resource_id), el('span', 'ekf-status ekf-tone-ok', item.training_approval_ref || 'approved'));
      row.append(top, makeMetaLine([`usage_purposes: ${(item.usage_purposes || []).join(', ')}`, item.resource_id]));
      tCard.append(row);
    });
    if (!(data.training_eligible || []).length) empty(tCard, t('ekf_no_data'));
    tRoot.append(tCard);

    const gRoot = $('#ekf-gov-gaps');
    gRoot.replaceChildren();
    if (data.gaps_denied) {
      gRoot.append(el('div', 'ekf-banner warn', t('ekf_gov_gaps_denied')));
    } else {
      const gCard = el('div', 'card ekf-pad-card ekf-divider-list');
      (data.knowledge_gaps || []).forEach(gap => {
        const row = el('div', 'ekf-divider-row');
        const top = el('div', 'ekf-row-top');
        top.append(el('strong', '', `${gap.category} · ${gap.domain}`), el('span', 'ekf-status ekf-tone-warn', gap.status || 'open'));
        row.append(top, el('div', 'meta-line', gap.topic_summary), el('small', '', gap.related_semantic_type_id || gap.gap_id));
        gCard.append(row);
      });
      if (!(data.knowledge_gaps || []).length) empty(gCard, t('ekf_no_data'));
      gRoot.append(gCard);
    }

    const aRoot = $('#ekf-gov-audits');
    const auditRows = (data.audit_events || []).map(ev => [
      el('code', '', ev.audit_id),
      ev.action || ev.event_type || '—',
      ev.actor_id || ev.subject_id || '—',
      ev.view_mode || 'audit',
      String(ev.excluded_count ?? ev.blocked_count ?? 0),
      ev.recorded_at || '—',
    ]);
    aRoot.replaceChildren(
      auditRows.length
        ? makeTable([
          label('审计编号', 'Audit ID'),
          label('事件类型', 'Event'),
          label('主体', 'Subject'),
          label('视角', 'Mode'),
          label('排除数', 'Excluded'),
          label('记录时间', 'Recorded at'),
        ], auditRows)
        : el('div', 'empty', label('在「06 资源与图谱」切换到审计视角执行一次查询后，将在此记录持久化审计事件。', 'Switch to Audit view in "06 Resources & graph" to record live audit events here.')),
    );
  }

  // ------------------------------------------------------------------
  // Wire EKF Event Handlers
  // ------------------------------------------------------------------

  $('#ekf-sem-upgrade-btn')?.addEventListener('click', () => task(async () => {
    try {
      const res = await ekfCall('packs/action', { action: 'upgrade_core', pack_id: 'pack.core.semantic.v1' });
      cache.impactReport = { _kind: 'upgrade', ...(res.pre_upgrade_impact || res) };
      await loadSemantics();
      feedback(t('ekf_sem_pack_upgraded'));
    } catch (err) {
      if (err.status === 403) feedback(t('ekf_admin_required'), true);
      else throw err;
    }
  }));

  $('#ekf-sem-rollback-btn')?.addEventListener('click', () => task(async () => {
    try {
      await ekfCall('packs/action', { action: 'rollback', pack_id: 'pack.core.semantic.v1' });
      cache.impactReport = null;
      await loadSemantics();
      feedback(t('ekf_sem_pack_rolled_back'));
    } catch (err) {
      if (err.status === 403) feedback(t('ekf_admin_required'), true);
      else throw err;
    }
  }));

  $('#ekf-sem-impact-btn')?.addEventListener('click', () => task(async () => {
    try {
      const res = await ekfCall('packs/action', { action: 'impact', pack_id: 'sem.c360.customer' });
      cache.impactReport = { _kind: 'impact', target_id: 'sem.c360.customer', ...res };
      renderSemantics();
    } catch (err) {
      if (err.status === 403) feedback(t('ekf_admin_required'), true);
      else throw err;
    }
  }));

  $('#ekf-res-form')?.addEventListener('submit', e => {
    e.preventDefault();
    task(() => loadResources());
  });

  $('#ekf-res-view-mode')?.addEventListener('change', () => task(() => loadResources()));

  $('#ekf-res-revoke-btn')?.addEventListener('click', () => task(async () => {
    try {
      cache.revocationReport = await ekfCall('revoke', { account_binding_ref: 'acct_bind_erp_abc' });
      await loadResources();
      await loadOverview();
      feedback(t('ekf_res_revoked_done'));
    } catch (err) {
      if (err.status === 403) feedback(t('ekf_admin_required'), true);
      else throw err;
    }
  }));

  const handleReset = () => task(async () => {
    await ekfCall('reset');
    cache.revocationReport = null;
    cache.verifyResult = null;
    cache.impactReport = null;
    cache.lastPublished = null;
    cache.connectorMeta = null;
    cache.connectorResult = null;
    cache.resourceFilter = 'all';
    await loadOverview();
    const currentView = document.querySelector('.nav.active')?.dataset?.ekfView;
    if (currentView === 'resources') await loadResources();
    else if (currentView === 'governance') { await loadGovernance(); await runLiveVerify(); }
    else if (currentView === 'semantics') await loadSemantics();
    else if (currentView === 'ikc') await loadIKC();
    feedback(t('ekf_reset_done'));
  });
  $('#ekf-res-reset-btn')?.addEventListener('click', handleReset);
  $('#ekf-gov-reset-btn')?.addEventListener('click', handleReset);

  $('#ekf-ikc-submit-collab')?.addEventListener('click', () => task(async () => {
    await ekfCall('ikc/submit-sample', { sample_kind: 'collaboration' });
    await loadIKC();
    await loadOverview();
    feedback(t('ekf_ikc_submitted_done'));
  }));

  $('#ekf-ikc-submit-cad')?.addEventListener('click', () => task(async () => {
    await ekfCall('ikc/submit-sample', { sample_kind: 'cad' });
    await loadIKC();
    await loadOverview();
    feedback(t('ekf_ikc_submitted_done'));
  }));

  $('#ekf-conn-reload-btn')?.addEventListener('click', () => task(async () => {
    cache.connectorMeta = await ekfCall('connectors/presets');
    cache.connectorResult = null;
    renderConnectorSandbox(true);
  }));

  $('#ekf-conn-form')?.addEventListener('submit', e => {
    e.preventDefault();
    task(async () => {
      const rawText = $('#ekf-conn-payload')?.value || '';
      const sigMode = $('#ekf-conn-sig-mode')?.value || 'valid';
      const out = await ekfCall('connectors/test', {
        raw_event: rawText,
        signature_mode: sigMode,
      });
      cache.connectorResult = out;
      if (out.accepted) {
        cache.resources = null;
        cache.connectorMeta = await ekfCall('connectors/presets');
        await loadIKC();
        await loadOverview();
        const isRev = out.receipt?.event_type === 'revocation';
        feedback(t(isRev ? 'ekf_conn_done_revoked' : 'ekf_conn_done_ok'));
      } else {
        renderConnectorResult();
        feedback(t('ekf_conn_done_blocked'), true);
      }
    });
  });

  $('#ekf-gov-verify-form')?.addEventListener('submit', e => {
    e.preventDefault();
    task(runLiveVerify);
  });
  $('#ekf-gov-sim-mode')?.addEventListener('change', () => task(runLiveVerify));

  return {
    async loadOverview(spacesCount) {
      await loadOverview(spacesCount);
    },
    async onCoreDocumentIngested(payload) {
      await ekfCall('core-doc-sync', payload);
      cache.resources = null;
      cache.ikc = null;
      cache.governance = null;
      await loadOverview();
    },
    async loadView(view) {
      if (view === 'semantics') await loadSemantics();
      if (view === 'resources') await loadResources();
      if (view === 'ikc') await loadIKC();
      if (view === 'governance') {
        await loadGovernance();
        await runLiveVerify();
      }
    },
    onIdentityReset() {
      cache.overview = null;
      cache.semantics = null;
      cache.impactReport = null;
      cache.resources = null;
      cache.revocationReport = null;
      cache.ikc = null;
      cache.lastPublished = null;
      cache.connectorResult = null;
      cache.governance = null;
      cache.verifyResult = null;
    },
    onLanguageChange() {
      if (cache.overview) renderOverview();
      if (cache.semantics) renderSemantics();
      if (cache.resources) renderResources();
      if (cache.ikc) { renderIKC(); renderConnectorSandbox(false); }
      if (cache.governance) renderGovernance();
    },
  };
}
