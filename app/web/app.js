'use strict';

/* CPIO multi-segment workbench front end (vanilla JS, no build step). */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  samples: [],
  versions: [],
  currentId: null,
  manifest: null,
  sourceTab: 'sample',
  sampleFilter: 'all',
  selectedSampleId: null,
  uploadFile: null,
  patchTab: 'sample',
  patchSelectedSampleId: null,
  patchUploadFile: null,
  activeTab: 'summary',
  treeQuery: '',
  segQuery: '',
  collapsedTree: new Set(),
};

/* ------------------------------ utilities ------------------------------ */

function esc(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function fmtBytes(n) {
  n = Number(n || 0);
  if (n < 1024) return `${n} B`;
  const units = ['KiB', 'MiB', 'GiB', 'TiB'];
  let v = n / 1024; let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(v >= 100 ? 0 : 1)} ${units[i]}`;
}

function fmtTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return esc(iso);
  const p = (x) => String(x).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function shortSha(sha) { return sha ? `${sha.slice(0, 10)}…${sha.slice(-6)}` : '—'; }

function toast(message, kind = 'info') {
  const host = $('#toastHost');
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = message;
  host.appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; }, 3600);
  setTimeout(() => el.remove(), 4000);
}

async function api(path, options = {}) {
  const resp = await fetch(path, options);
  const ctype = resp.headers.get('Content-Type') || '';
  const data = ctype.includes('application/json') ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const err = (data && data.error) || { code: `http_${resp.status}`, reason: typeof data === 'string' ? data : `HTTP ${resp.status}` };
    err.httpStatus = resp.status;
    throw err;
  }
  return data;
}

function errorDetailHtml(err) {
  const e = err || {};
  const fields = [];
  if (e.code) fields.push(['错误码', `<span class="v">${esc(e.code)}</span>`]);
  if (e.segment != null) fields.push(['段号', `<span class="v">第 ${e.segment} 段</span>`]);
  if (e.offset != null) fields.push(['段内偏移', `<span class="v">${e.offset_hex || ('0x' + Number(e.offset).toString(16))} <small>(${e.offset})</small></span>`]);
  if (e.source_offset != null) fields.push(['源文件偏移', `<span class="v">${e.source_offset_hex || ('0x' + Number(e.source_offset).toString(16))}</span>`]);
  if (e.field) fields.push(['字段', `<span class="v">${esc(e.field)}</span>`]);
  if (e.expected || e.got) fields.push(['期望/实际', `<span class="v">${esc(e.expected || '—')} / ${esc(e.got || '—')}</span>`]);
  const grid = fields.length ? `<div class="error-grid">${fields.map(([k, v]) =>
    `<div class="error-field"><span class="k">${k}</span>${v}</div>`).join('')}</div>` : '';
  return `${grid}<div class="error-reason">${esc(e.reason || e.message || '未知错误')}</div>`;
}

function showErrorBanner(err, title = '归档被拒收 · 未发布新版本') {
  $('#errorTitle').textContent = title;
  $('#errorBody').innerHTML = errorDetailHtml(err);
  $('#errorBanner').classList.remove('hidden');
  $('#errorBanner').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function hideErrorBanner() { $('#errorBanner').classList.add('hidden'); }

function setButtonLoading(btn, loading, label) {
  if (loading) {
    btn.dataset.original = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner"></span> ${esc(label || '处理中…')}`;
  } else {
    btn.disabled = false;
    if (btn.dataset.original) btn.innerHTML = btn.dataset.original;
  }
}

const TYPE_BADGE = {
  dir: '<span class="badge badge-type-dir">目录</span>',
  regular: '<span class="badge badge-type-regular">普通文件</span>',
  symlink: '<span class="badge badge-type-symlink">符号链接</span>',
};
const SOURCE_LABEL = { sample: '内置样本', upload: '上传归档', reimport: '重导入镜像' };

/* ------------------------------ samples ------------------------------ */

function sampleMatches(s, q, filter) {
  if (filter === 'legal' && s.group !== 'legal') return false;
  if (filter === 'malformed' && s.group !== 'malformed') return false;
  if (filter === 'patch' && !s.patch_candidate) return false;
  if (q) {
    const hay = `${s.id} ${s.name} ${s.description} ${(s.tags || []).join(' ')} ${s.expect_code || ''}`.toLowerCase();
    if (!hay.includes(q.toLowerCase())) return false;
  }
  return true;
}

function renderSampleList() {
  const q = $('#sampleSearch').value.trim();
  const list = $('#sampleList');
  const items = state.samples.filter((s) => sampleMatches(s, q, state.sampleFilter));
  if (!items.length) {
    list.innerHTML = '<p class="muted small" style="padding:8px 4px">没有匹配的样本。</p>';
    return;
  }
  list.innerHTML = items.map((s) => {
    const selected = state.selectedSampleId === s.id ? ' selected' : '';
    const badges = [
      s.group === 'legal'
        ? '<span class="badge badge-legal">合法</span>'
        : '<span class="badge badge-malformed">畸形</span>',
      s.patch_candidate ? '<span class="badge badge-patch">补丁候选</span>' : '',
      s.expect_code ? `<span class="badge badge-code">${esc(s.expect_code)}</span>` : '',
    ].join('');
    return `<div class="sample-item${selected}" data-sample-id="${esc(s.id)}" role="button" tabindex="0">
      <div class="si-name">${esc(s.name)}</div>
      <div class="si-desc">${esc(s.description)}</div>
      <div class="si-meta">${badges}<span class="si-size">${fmtBytes(s.size)}</span></div>
    </div>`;
  }).join('');
}

function renderPatchSampleList() {
  const q = $('#patchSampleSearch').value.trim();
  const list = $('#patchSampleList');
  const items = state.samples.filter((s) => sampleMatches(s, q, 'all'));
  list.innerHTML = items.map((s) => {
    const selected = state.patchSelectedSampleId === s.id ? ' selected' : '';
    const badges = [
      s.group === 'legal' ? '<span class="badge badge-legal">合法</span>' : '<span class="badge badge-malformed">畸形</span>',
      s.patch_candidate ? '<span class="badge badge-patch">补丁候选</span>' : '',
      s.expect_code ? `<span class="badge badge-code">${esc(s.expect_code)}</span>` : '',
    ].join('');
    return `<div class="sample-item${selected}" data-patch-sample-id="${esc(s.id)}" role="button" tabindex="0">
      <div class="si-name">${esc(s.name)}</div>
      <div class="si-desc">${esc(s.description)}</div>
      <div class="si-meta">${badges}<span class="si-size">${fmtBytes(s.size)}</span></div>
    </div>`;
  }).join('');
}

async function loadSamples() {
  const data = await api('/api/samples');
  state.samples = data.samples;
  renderSampleList();
  renderPatchSampleList();
}

/* ------------------------------ versions ----------------------------- */

async function loadVersions(selectId) {
  const data = await api('/api/versions');
  state.versions = data.versions;
  $('#versionCount').textContent = state.versions.length;
  renderVersionList();
  if (selectId) await selectVersion(selectId);
  else if (state.currentId && state.versions.some((v) => v.id === state.currentId)) {
    await selectVersion(state.currentId);
  }
}

function versionName(id) {
  const v = state.versions.find((x) => x.id === id);
  return v ? v.name : id;
}

function renderVersionList() {
  const host = $('#versionList');
  if (!state.versions.length) {
    host.innerHTML = '<p class="muted">尚无版本，先在上方选择样本或上传归档建版。</p>';
    return;
  }
  const ordered = [...state.versions].reverse();
  host.innerHTML = ordered.map((v) => {
    const st = v.stats || {};
    const active = v.id === state.currentId ? ' active' : '';
    const parent = v.parent_id
      ? `<div class="vi-parent">↳ 补丁基于：${esc(versionName(v.parent_id))}</div>` : '';
    const src = v.source || {};
    return `<div class="version-item${active}" data-version-id="${esc(v.id)}" role="button" tabindex="0">
      <div class="vi-top">
        <span class="vi-name">${esc(v.name)}</span>
        <span class="vi-id">${esc(v.id.slice(0, 10))}</span>
      </div>
      <div class="vi-meta">
        <span>${fmtTime(v.created_at)}</span>
        <span class="badge badge-source">${esc(SOURCE_LABEL[src.type] || src.type || '归档')}${src.sample_id ? ' · ' + esc(src.sample_id) : ''}</span>
        <span>${st.segment_count ?? 0} 段</span>
        <span>${st.path_count ?? 0} 路径</span>
        <span>${st.active_link_group_count ?? 0} 活跃链接组</span>
      </div>
      ${parent}
    </div>`;
  }).join('');
}

async function selectVersion(id) {
  try {
    const data = await api(`/api/versions/${encodeURIComponent(id)}`);
    state.currentId = id;
    state.manifest = data.version;
    state.treeQuery = '';
    state.segQuery = '';
    state.collapsedTree = new Set();
    $('#treeSearch').value = '';
    $('#segSearch').value = '';
    $('#reimportResult').classList.add('hidden');
    $('#reimportResult').innerHTML = '';
    renderVersionList();
    renderDetail();
    $('#emptyState').classList.add('hidden');
    $('#versionDetail').classList.remove('hidden');
    if (window.innerWidth <= 1080) {
      $('#versionDetail').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  } catch (err) {
    showErrorBanner(err, '加载版本失败');
  }
}

/* ------------------------------ detail ------------------------------- */

function renderDetail() {
  const m = state.manifest;
  if (!m) return;
  $('#vdName').textContent = m.name;
  $('#vdId').textContent = m.id;
  $('#vdTime').textContent = `创建于 ${fmtTime(m.created_at)}`;
  const src = m.source || {};
  $('#vdSource').textContent = `${SOURCE_LABEL[src.type] || '归档'}：${src.label || src.filename || ''}`;
  $('#downloadBtn').href = `/api/versions/${encodeURIComponent(m.id)}/download`;
  $('#downloadBtn').setAttribute('download', `${m.name}-compacted.cpio`);

  // chain breadcrumb
  const chain = m.chain || [];
  const chainHtml = chain.map((c, i) =>
    `<span class="chain-node" data-chain-id="${esc(c.id)}" title="${esc(c.name)}">${i + 1}. ${esc(c.name)}</span><span class="chain-arrow">→</span>`
  ).join('');
  $('#vdChain').innerHTML = `${chainHtml}<span class="chain-node current" title="${esc(m.name)}">${chain.length + 1}. ${esc(m.name)}</span>`;

  const s = m.stats || {};
  const chips = [
    [s.segment_count ?? 0, '段', ''],
    [s.path_count ?? 0, `路径（目录 ${s.dir_count ?? 0} / 文件 ${s.regular_count ?? 0} / 链接 ${s.symlink_count ?? 0}）`, ''],
    [`${s.active_link_group_count ?? 0}/${s.link_group_count ?? 0}`, '存活/累计硬链接组', 'purple'],
    [fmtBytes(s.logical_body_bytes), '逻辑正文总量', 'green'],
    [s.unique_blob_count ?? 0, '去重正文块', 'accent'],
  ];
  $('#statChips').innerHTML = chips.map(([v, k, cls]) =>
    `<div class="stat-chip ${cls}"><div class="v">${esc(String(v))}</div><div class="k">${k}</div></div>`).join('');

  $('#tabSegCount').textContent = s.segment_count || '';
  $('#tabLinkCount').textContent = m.links ? m.links.length : '';

  renderSummary();
  renderSegments();
  renderTree();
  renderLinks();
  switchTab(state.activeTab);
}

function renderSummary() {
  const m = state.manifest;
  const src = m.source || {};
  const kv = (k, v) => `<div class="k">${k}</div><div class="v">${v}</div>`;
  $('#summaryBody').innerHTML = `
    <div class="summary-grid">
      <div class="card info-card">
        <h3>版本信息</h3>
        <div class="kv">
          ${kv('版本 ID', `<span class="mono">${esc(m.id)}</span>`)}
          ${kv('名称', esc(m.name))}
          ${kv('创建时间', esc(fmtTime(m.created_at)))}
          ${kv('父版本', m.parent_id ? `<span class="mono">${esc(m.parent_id)}</span>` : '—（根版本）')}
          ${kv('来源类型', esc(SOURCE_LABEL[src.type] || src.type || '—'))}
          ${kv('来源标识', esc(src.sample_id || src.filename || src.label || '—'))}
          ${kv('源归档大小', src.size != null ? fmtBytes(src.size) : '—')}
          ${kv('解析条目数', m.occurrence_count ?? '—')}
        </div>
      </div>
      <div class="card info-card">
        <h3>合并摘要</h3>
        <div class="kv">
          ${kv('段数', m.stats.segment_count)}
          ${kv('目录 / 普通 / 符号链接', `${m.stats.dir_count} / ${m.stats.regular_count} / ${m.stats.symlink_count}`)}
          ${kv('最终路径数', m.stats.path_count)}
          ${kv('硬链接组', `累计 ${m.stats.link_group_count}，当前存活 ≥2 成员 ${m.stats.active_link_group_count}`)}
          ${kv('逻辑正文', fmtBytes(m.stats.logical_body_bytes))}
          ${kv('内容寻址块', m.stats.unique_blob_count)}
          ${kv('压实镜像', '单段 · 无压缩 · 070701 newc · 4 字节对齐')}
        </div>
      </div>
      <div class="card info-card">
        <h3>校验与下载</h3>
        <div class="kv">
          ${kv('下载格式', 'streaming 输出，Content-Length 由条目布局精确计算')}
          ${kv('重导入', '下载镜像可再次上传/重导入，树、正文与链接组一致')}
          ${kv('并发模型', '每连接一线程；版本不可变，慢下载不阻塞新合入')}
          ${kv('内存策略', '头部定长读取，正文/gzip 分块落盘，64 MiB 解压上限')}
        </div>
        <div style="display:flex;gap:9px;margin-top:12px;flex-wrap:wrap">
          <a class="btn btn-primary" href="/api/versions/${encodeURIComponent(m.id)}/download" download>下载 .cpio</a>
          <button class="btn btn-secondary" id="summaryReimport" type="button">重导入校验</button>
        </div>
      </div>
    </div>
    <div class="rule-note">
      <strong>合并规则：</strong>路径先去掉前导 <code>/</code> 与重复的 <code>./</code>，再按出现顺序「后出现覆盖」；
      仅收目录、普通文件与符号链接。同段、同设备与同 inode 的多链接普通文件共用<strong>末条正文</strong>并钉住到组内各路径；
      即便末条路径被后段或补丁覆盖，同组其余路径仍保留该原正文。任一畸形（坏魔数 / 非十六进制头 / 名缺尾零 /
      <code>..</code> 越界 / 目录带正文 / 截断 / 缺 TRAILER!!! / gzip 损坏 / 解压超 64 MiB）都会立即报段号、偏移与原因并整包拒收。
    </div>`;
  const btn = $('#summaryReimport');
  if (btn) btn.addEventListener('click', runReimport);
}

/* ----------------------------- segments ------------------------------ */

function buildMemberIndex(m) {
  // key `${segment}:${seg_entry_index}` -> {group, member}
  const idx = new Map();
  for (const g of m.links || []) {
    for (const mem of g.members) {
      idx.set(`${mem.segment}:${mem.seg_entry_index}`, { group: g, member: mem });
    }
  }
  return idx;
}

function renderSegments() {
  const m = state.manifest;
  const host = $('#segmentsBody');
  const q = state.segQuery.trim().toLowerCase();
  const memberIndex = buildMemberIndex(m);
  let visibleRows = 0;
  let totalRows = 0;

  host.innerHTML = (m.segments || []).map((seg, si) => {
    const rows = seg.entries.map((e) => {
      totalRows += 1;
      const hit = !q || `${e.path} ${e.offset_hex} ${e.ino} ${e.sha256 || ''} ${e.type}`.toLowerCase().includes(q);
      if (hit) visibleRows += 1;
      const linkInfo = memberIndex.get(`${seg.index}:${e.index}`);
      let linkTag = '';
      let rowCls = '';
      if (linkInfo) {
        const g = linkInfo.group;
        const mem = linkInfo.member;
        const shortGid = g.id.slice(-6);
        linkTag = `<span class="link-tag" title="链接组 ${esc(g.id)} (dev ${esc(g.device)}, ino ${g.inode})；成员角色：${mem.role === 'last' ? '末条' : '链接'}；${mem.survives ? '当前存活' : '已被覆盖'}">🔗 ${esc(shortGid)}·${mem.role === 'last' ? '末体' : '链接'}</span>`;
        if (!mem.survives) rowCls = 'row-overridden';
      }
      return `<tr class="${rowCls} ${hit ? '' : 'tree-filter-hidden'}" data-path="${esc(e.path)}">
        <td class="off">${e.index}</td>
        <td class="off" title="段内偏移 ${e.offset}">${esc(e.offset_hex)}</td>
        <td class="path-cell">${esc(e.path)}${linkTag}</td>
        <td>${TYPE_BADGE[e.type] || esc(e.type)}</td>
        <td class="mono">${esc(e.mode)}</td>
        <td class="mono">${e.size}</td>
        <td class="mono">${e.ino}</td>
        <td class="mono">${esc(e.dev)}</td>
        <td class="mono">${e.nlink}</td>
        <td class="hash" title="${esc(e.sha256 || '')}">${e.sha256 ? esc(shortSha(e.sha256)) : '—'}</td>
      </tr>`;
    }).join('');

    const compBadge = seg.compression === 'gzip'
      ? '<span class="badge badge-comp-gzip">gzip 压缩</span>'
      : '<span class="badge badge-comp-none">未压缩</span>';
    return `<section class="seg-card ${si === 0 ? 'open' : ''}" data-seg="${seg.index}">
      <div class="seg-head" role="button" tabindex="0">
        <span class="seg-caret">▶</span>
        <span class="seg-title">第 ${seg.index} 段</span>
        ${compBadge}
        <div class="seg-stats">
          <span>源偏移 <code>${esc(seg.source_offset_hex)}</code></span>
          <span>占用 <code>${seg.source_length != null ? fmtBytes(seg.source_length) : '—'}</code></span>
          <span>CPIO 流 <code>${esc(seg.stream_length_hex)}</code></span>
          <span>条目 <code>${seg.entry_count}</code></span>
        </div>
      </div>
      <div class="seg-entries">
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr>
              <th>#</th><th>偏移</th><th>路径 / 链接组</th><th>类型</th><th>模式</th>
              <th>大小</th><th>inode</th><th>设备</th><th>nlink</th><th>正文 SHA-256</th>
            </tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    </section>`;
  }).join('');
  $('#segFilterInfo').textContent = q ? `显示 ${visibleRows} / ${totalRows} 条` : `共 ${totalRows} 个条目`;

  $$('.seg-head', host).forEach((head) => {
    const toggle = () => head.parentElement.classList.toggle('open');
    head.addEventListener('click', toggle);
    head.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggle(); } });
  });
  $$('tr[data-path]', host).forEach((tr) => {
    tr.addEventListener('click', () => {
      const p = tr.dataset.path;
      const entry = state.manifest.paths.find((e) => e.path === p);
      if (entry) openFileDrawer(entry);
    });
  });
}

/* -------------------------------- tree ------------------------------- */

function renderTree() {
  const m = state.manifest;
  const host = $('#treeBody');
  const q = state.treeQuery.trim().toLowerCase();

  // Determine visible node paths under filter.
  const visible = new Set();
  if (q) {
    const walk = (node, ancestors) => {
      const selfHit = node.path && node.path.toLowerCase().includes(q);
      let childHit = false;
      for (const c of node.children || []) if (walk(c, ancestors.concat(node.path))) childHit = true;
      if (selfHit || childHit) {
        visible.add(node.path || '');
        ancestors.forEach((p) => visible.add(p));
      }
      return selfHit || childHit;
    };
    walk(m.tree, []);
  }

  const iconFor = (node) => {
    if (node.type === 'dir') return '<span class="tree-icon" style="color:#d48806">📁</span>';
    if (node.type === 'symlink') return '<span class="tree-icon" style="color:#722ed1">🔗</span>';
    return '<span class="tree-icon" style="color:#2f54eb">📄</span>';
  };

  const renderNode = (node, depth) => {
    if (q && !visible.has(node.path || '')) return '';
    const hasChildren = node.children && node.children.length;
    const collapsed = state.collapsedTree.has(node.path) && !q;
    const caret = hasChildren
      ? `<span class="tree-caret">${collapsed ? '▶' : '▼'}</span>` : '<span class="tree-caret"></span>';
    const entry = node.entry;
    const meta = entry
      ? `<span class="tree-meta">${entry.type === 'dir' ? esc(entry.mode_text || '') : fmtBytes(entry.body_size || entry.size || 0)}</span>`
      : '<span class="tree-meta"></span>';
    const linkMark = entry && entry.link_group ? '<span class="tree-mark" title="属于硬链接组">🔗</span>' : '';
    const virtualMark = node.virtual ? '<span class="tree-mark" title="由路径推导的隐式目录">虚拟目录</span>' : '';
    const row = `<div class="tree-row" data-path="${esc(node.path)}" data-has-children="${hasChildren ? 1 : 0}" style="padding-left:${depth * 2 + 8}px">
      ${caret}${iconFor(node)}
      <span class="tree-label">${node.name === '' ? '/' : esc(node.name)}</span>
      ${virtualMark}${linkMark}${meta}
    </div>`;
    const children = hasChildren
      ? `<div class="tree-children ${collapsed ? '' : ''}">${node.children.map((c) => renderNode(c, depth + 1)).join('')}</div>`
      : '';
    return `<div class="tree-node ${collapsed ? 'collapsed' : ''}" data-node-path="${esc(node.path)}">${row}${children}</div>`;
  };

  host.innerHTML = renderNode(m.tree, 0) || '<p class="muted" style="padding:12px">没有匹配的节点。</p>';

  $$('.tree-row', host).forEach((row) => {
    row.addEventListener('click', (ev) => {
      const nodePath = row.dataset.path;
      const nodeEl = row.closest('.tree-node');
      const isCaret = ev.target.classList.contains('tree-caret');
      const hasChildren = row.dataset.hasChildren === '1';
      const entry = findEntryByPath(nodePath);
      if (isCaret || (entry && entry.type === 'dir') || (!entry && hasChildren)) {
        if (state.collapsedTree.has(nodePath)) state.collapsedTree.delete(nodePath);
        else state.collapsedTree.add(nodePath);
        renderTree();
        return;
      }
      if (entry) openFileDrawer(entry);
    });
  });
}

function findEntryByPath(path) {
  return state.manifest.paths.find((e) => e.path === path) || null;
}

/* -------------------------------- links ------------------------------ */

function renderLinks() {
  const m = state.manifest;
  const host = $('#linksBody');
  const groups = m.links || [];
  if (!groups.length) {
    host.innerHTML = `<div class="card"><p class="muted" style="margin:0">
      该版本链中没有解析到任何「同段 + 同设备 + 同 inode 的多链接普通文件」组。
      可创建内置样本「合法 · 单段三链接硬链接组」或「合法 · 三段拼接…」查看链接关系。</p></div>`;
    return;
  }
  host.innerHTML = groups.map((g) => {
    const members = g.members.map((mem) => {
      const status = mem.survives
        ? '<span class="badge badge-ok">存活</span>'
        : '<span class="badge badge-bad">路径已覆盖</span>';
      const role = mem.role === 'last'
        ? '<span class="badge badge-warn">末条正文</span>'
        : '<span class="badge badge-source">链接成员</span>';
      const overridden = mem.overridden_by
        ? `<div class="small muted" style="margin-top:3px">被后续路径条目 <span class="mono">${esc(mem.overridden_by.path)}</span> 覆盖`
           + `${mem.overridden_by.source_segment ? `（来源第 ${mem.overridden_by.source_segment} 段${mem.overridden_by.source_offset != null ? ' · 偏移 0x' + Number(mem.overridden_by.source_offset).toString(16) : ''}）` : '（补丁叠版）'}</div>`
        : '';
      const pathEntry = findEntryByPath(mem.path);
      return `<tr>
        <td class="path-cell" data-link-path="${esc(mem.path)}" style="${pathEntry ? 'cursor:pointer;color:var(--primary-dark)' : ''}">${esc(mem.path)}</td>
        <td>${role}</td>
        <td class="off">第 ${mem.segment} 段 · #${mem.seg_entry_index}</td>
        <td class="off">${esc(mem.offset_hex)}</td>
        <td>${status}${overridden}</td>
      </tr>`;
    }).join('');
    const activeCount = g.members.filter((x) => x.survives).length;
    return `<section class="link-card">
      <div class="link-card-head">
        <h3>🔗 链接组 ${esc(g.id)}</h3>
        <span class="badge badge-source">定义于版本 ${esc((g.version_id || m.id).slice(0, 12))}</span>
        <span class="badge ${activeCount >= 2 ? 'badge-ok' : 'badge-warn'}">当前存活成员 ${activeCount}/${g.members.length}</span>
      </div>
      <div class="link-body-row">
        <span>段 <code>${g.segment}</code></span>
        <span>设备 <code>${esc(g.device)}</code></span>
        <span>inode <code>${g.inode}</code></span>
        <span>组正文 <code title="${esc(g.body_sha256 || '')}">${esc(shortSha(g.body_sha256))}</code></span>
        <span>正文大小 <code>${fmtBytes(g.body_size)}</code></span>
      </div>
      <div class="table-wrap">
        <table class="data-table member-table">
          <thead><tr><th>成员路径</th><th>角色</th><th>位置</th><th>偏移</th><th>当前状态</th></tr></thead>
          <tbody>${members}</tbody>
        </table>
      </div>
    </section>`;
  }).join('');

  $$('[data-link-path]', host).forEach((td) => {
    td.addEventListener('click', () => {
      const entry = findEntryByPath(td.dataset.linkPath);
      if (entry) openFileDrawer(entry);
    });
  });
}

/* ------------------------------ file drawer -------------------------- */

async function openFileDrawer(entry) {
  $('#drawerTitle').textContent = entry.path;
  const m = state.manifest;
  const meta = `
    <div class="meta-grid">
      <span class="k">类型</span><span class="v">${entry.type}</span>
      <span class="k">模式</span><span class="v">${esc(entry.mode_text || ('0o' + (entry.mode & 0o7777).toString(8)))}</span>
      <span class="k">UID/GID</span><span class="v">${entry.uid} / ${entry.gid}</span>
      <span class="k">mtime</span><span class="v">${entry.mtime}（${esc(fmtTime(new Date(entry.mtime * 1000).toISOString()))}）</span>
      <span class="k">inode / nlink</span><span class="v">${entry.ino} / ${entry.nlink}</span>
      <span class="k">设备</span><span class="v">${entry.devmajor}:${entry.devminor}</span>
      <span class="k">正文 SHA-256</span><span class="v" style="font-size:11px">${esc(entry.sha256 || '—')}</span>
      <span class="k">正文大小</span><span class="v">${fmtBytes(entry.body_size || entry.size || 0)}</span>
      ${entry.link_group ? `<span class="k">链接组</span><span class="v">${esc(entry.link_group)}</span>` : ''}
      <span class="k">来源位置</span><span class="v">第 ${entry.source?.segment ?? '?'} 段 · 偏移 ${entry.source?.offset != null ? '0x' + Number(entry.source.offset).toString(16) : '?'}</span>
    </div>`;
  $('#drawerBody').innerHTML = `${meta}<p class="preview-note">加载正文…</p>`;
  $('#fileDrawer').classList.remove('hidden');

  if (entry.type === 'dir') {
    $('#drawerBody').innerHTML = `${meta}<div class="rule-note" style="margin-top:0">目录条目按规范 filesize=0，不携带正文；文件树中的虚拟目录由其下路径推导。</div>`;
    return;
  }

  const url = `/api/versions/${encodeURIComponent(m.id)}/file?path=${encodeURIComponent(entry.path)}`;
  try {
    const resp = await fetch(url);
    if (!resp.ok) {
      const j = await resp.json().catch(() => null);
      throw j?.error || { reason: `HTTP ${resp.status}` };
    }
    const buf = await resp.arrayBuffer();
    const bytes = new Uint8Array(buf);
    const dlUrl = `${url}&download=1`;
    let preview = '';
    const isSymlink = entry.type === 'symlink';
    const targetHeader = resp.headers.get('X-Symlink-Target');
    if (isSymlink) {
      const target = targetHeader ? decodeURIComponent(targetHeader) : new TextDecoder().decode(bytes);
      preview = `<p class="preview-note">符号链接目标（正文即目标字符串，无 NUL）：</p>
        <pre>${esc(target)}</pre>`;
    } else if (bytes.length <= 512 * 1024 && !bytes.some((b) => b === 0)) {
      const text = new TextDecoder('utf-8', { fatal: false }).decode(bytes);
      preview = `<p class="preview-note">文本预览（${fmtBytes(bytes.length)}）：</p><pre>${esc(text)}</pre>`;
    } else {
      preview = `<p class="preview-note">二进制正文（${fmtBytes(bytes.length)}），不做内联预览。</p>`;
    }
    $('#drawerBody').innerHTML = `${meta}${preview}
      <p style="margin-top:12px"><a class="btn btn-secondary btn-small" href="${dlUrl}" download>下载此正文</a></p>`;
  } catch (err) {
    $('#drawerBody').innerHTML = `${meta}<div class="inline-error">${esc(err.reason || err.message || '正文加载失败')}</div>`;
  }
}

function closeDrawer() { $('#fileDrawer').classList.add('hidden'); }

/* -------------------------------- tabs ------------------------------- */

function switchTab(name) {
  state.activeTab = name;
  $$('.tab').forEach((t) => t.classList.toggle('active', t.dataset.tab === name));
  $$('.tab-panel').forEach((p) => p.classList.toggle('hidden', p.dataset.panel !== name));
}

/* --------------------------- create / patch -------------------------- */

async function createVersionFromCurrentSource(btn) {
  hideErrorBanner();
  try {
    if (state.sourceTab === 'sample') {
      if (!state.selectedSampleId) { showErrorBanner({ code: 'no_sample', reason: '请先在样本列表中选择一个样本（合法或畸形均可）。' }, '未选择样本'); return; }
      const name = $('#versionName').value.trim();
      setButtonLoading(btn, true, '解析并建版中…');
      const data = await api('/api/versions', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sample_id: state.selectedSampleId, name: name || undefined }),
      });
      toast(`版本「${data.version.name}」已发布`, 'ok');
      $('#versionName').value = '';
      await loadVersions(data.version.id);
    } else {
      if (!state.uploadFile) { showErrorBanner({ code: 'no_file', reason: '请先选择或拖入一个归档文件。' }, '未选择归档'); return; }
      const name = $('#versionName').value.trim();
      setButtonLoading(btn, true, '上传解析中…');
      const headers = { 'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(state.uploadFile.name) };
      if (name) headers['X-Version-Name'] = encodeURIComponent(name);
      const data = await api('/api/versions', { method: 'POST', headers, body: state.uploadFile });
      toast(`上传版本「${data.version.name}」已发布`, 'ok');
      state.uploadFile = null;
      $('#uploadInput').value = '';
      $('#uploadFileInfo').textContent = '';
      $('#versionName').value = '';
      await loadVersions(data.version.id);
    }
  } catch (err) {
    showErrorBanner(err);
    toast('建版被拒收', 'err');
  } finally {
    setButtonLoading(btn, false);
  }
}

function openPatchModal() {
  if (!state.manifest) return;
  $('#patchTarget').innerHTML = `将以 <strong>${esc(state.manifest.name)}</strong>（<span class="mono">${esc(state.currentId)}</span>）为父版本追加补丁版。`;
  $('#patchError').classList.add('hidden');
  $('#patchError').textContent = '';
  $('#patchName').value = '';
  state.patchSelectedSampleId = null;
  state.patchUploadFile = null;
  $('#patchUploadInput').value = '';
  $('#patchUploadInfo').textContent = '';
  setPatchTab('sample');
  renderPatchSampleList();
  $('#patchModal').classList.remove('hidden');
}

function closePatchModal() { $('#patchModal').classList.add('hidden'); }

function setPatchTab(tab) {
  state.patchTab = tab;
  $$('[data-patch-tab]').forEach((b) => b.classList.toggle('active', b.dataset.patchTab === tab));
  $('#patchSamplePane').classList.toggle('hidden', tab !== 'sample');
  $('#patchUploadPane').classList.toggle('hidden', tab !== 'upload');
}

async function submitPatch(btn) {
  const errBox = $('#patchError');
  errBox.classList.add('hidden');
  const name = $('#patchName').value.trim();
  try {
    setButtonLoading(btn, true, '应用补丁中…');
    let data;
    if (state.patchTab === 'sample') {
      if (!state.patchSelectedSampleId) {
        errBox.textContent = '请选择一个补丁样本（或切换到上传）。';
        errBox.classList.remove('hidden');
        return;
      }
      data = await api(`/api/versions/${encodeURIComponent(state.currentId)}/patches`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sample_id: state.patchSelectedSampleId, name: name || undefined }),
      });
    } else {
      if (!state.patchUploadFile) {
        errBox.textContent = '请选择补丁归档文件。';
        errBox.classList.remove('hidden');
        return;
      }
      const headers = { 'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(state.patchUploadFile.name) };
      if (name) headers['X-Version-Name'] = encodeURIComponent(name);
      data = await api(`/api/versions/${encodeURIComponent(state.currentId)}/patches`, {
        method: 'POST', headers, body: state.patchUploadFile,
      });
    }
    closePatchModal();
    toast(`补丁版「${data.version.name}」已发布`, 'ok');
    await loadVersions(data.version.id);
  } catch (err) {
    errBox.innerHTML = errorDetailHtml(err);
    errBox.classList.remove('hidden');
  } finally {
    setButtonLoading(btn, false);
  }
}

async function runReimport() {
  const btn = $('#reimportBtn');
  setButtonLoading(btn, true, '重导入校验中…');
  try {
    const data = await api(`/api/versions/${encodeURIComponent(state.currentId)}/reimport`, { method: 'POST' });
    const c = data.comparison;
    const box = $('#reimportResult');
    box.classList.remove('hidden');
    if (c.equal) {
      box.className = 'reimport-result equal';
      box.innerHTML = `<h4>✔ 重导入一致</h4>
        压实镜像重导入后路径集合、类型、模式、正文 SHA-256 与活跃链接组完全一致（${c.original_path_count} 个路径）。
        <div style="margin-top:8px"><button class="btn btn-small btn-secondary" id="openReimportVersion" type="button">打开重导入版本 ${esc(data.version.id.slice(0, 12))}</button></div>`;
      $('#openReimportVersion').addEventListener('click', () => loadVersions(data.version.id));
      toast('重导入一致性校验通过', 'ok');
    } else {
      box.className = 'reimport-result diff';
      box.innerHTML = `<h4>✘ 重导入存在差异</h4>
        <ul>
        ${c.only_in_original.length ? `<li>仅原版本有：${c.only_in_original.slice(0, 20).map(esc).join(', ')}</li>` : ''}
        ${c.only_in_reimported.length ? `<li>仅重导入有：${c.only_in_reimported.slice(0, 20).map(esc).join(', ')}</li>` : ''}
        ${c.changed.map((x) => `<li>内容/元数据变化：${esc(x.path)} ${esc(JSON.stringify(x.differences))}</li>`).join('')}
        ${c.link_groups_missing_after_reimport.length ? `<li>链接组丢失：${c.link_groups_missing_after_reimport.map((g) => esc(g.members.join(' | '))).join('；')}</li>` : ''}
        </ul>`;
      toast('重导入校验发现差异', 'err');
    }
    // Refresh the version list (the reimport created a new version) without
    // re-selecting the current detail, which would wipe the result panel.
    const listData = await api('/api/versions');
    state.versions = listData.versions;
    $('#versionCount').textContent = state.versions.length;
    renderVersionList();
  } catch (err) {
    showErrorBanner(err, '重导入失败');
  } finally {
    setButtonLoading(btn, false);
  }
}

/* ------------------------------ health ------------------------------- */

async function pollHealth() {
  try {
    const h = await api('/api/health');
    const dot = $('#healthDot');
    dot.className = 'health-dot ok';
    $('#healthText').textContent = `服务正常 · ${h.version_count} 版本 · ${h.sample_count} 样本`;
  } catch {
    $('#healthDot').className = 'health-dot bad';
    $('#healthText').textContent = '服务不可达';
  }
}

/* ------------------------------ binding ------------------------------ */

function bindDragDrop(zone, input, onFile) {
  zone.addEventListener('click', (e) => { if (e.target === zone) input.click(); });
  input.addEventListener('change', () => {
    if (input.files && input.files[0]) onFile(input.files[0]);
  });
  ['dragenter', 'dragover'].forEach((ev) => zone.addEventListener(ev, (e) => {
    e.preventDefault(); zone.classList.add('dragover');
  }));
  ['dragleave', 'drop'].forEach((ev) => zone.addEventListener(ev, (e) => {
    e.preventDefault(); zone.classList.remove('dragover');
  }));
  zone.addEventListener('drop', (e) => {
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) onFile(f);
  });
}

function init() {
  // source tabs
  $$('[data-source-tab]').forEach((b) => b.addEventListener('click', () => {
    state.sourceTab = b.dataset.sourceTab;
    $$('[data-source-tab]').forEach((x) => x.classList.toggle('active', x === b));
    $('#samplePane').classList.toggle('hidden', state.sourceTab !== 'sample');
    $('#uploadPane').classList.toggle('hidden', state.sourceTab !== 'upload');
  }));
  $$('[data-sample-filter]').forEach((b) => b.addEventListener('click', () => {
    state.sampleFilter = b.dataset.sampleFilter;
    $$('[data-sample-filter]').forEach((x) => x.classList.toggle('active', x === b));
    renderSampleList();
  }));
  $('#sampleSearch').addEventListener('input', renderSampleList);
  $('#patchSampleSearch').addEventListener('input', renderPatchSampleList);

  // event delegation for sample lists
  $('#sampleList').addEventListener('click', (e) => {
    const item = e.target.closest('[data-sample-id]');
    if (!item) return;
    state.selectedSampleId = item.dataset.sampleId;
    renderSampleList();
  });
  $('#sampleList').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const item = e.target.closest('[data-sample-id]');
    if (item) { state.selectedSampleId = item.dataset.sampleId; renderSampleList(); }
  });
  $('#patchSampleList').addEventListener('click', (e) => {
    const item = e.target.closest('[data-patch-sample-id]');
    if (!item) return;
    state.patchSelectedSampleId = item.dataset.patchSampleId;
    renderPatchSampleList();
  });

  // uploads
  bindDragDrop($('#dropZone'), $('#uploadInput'), (f) => {
    state.uploadFile = f;
    $('#uploadFileInfo').textContent = `${f.name} · ${fmtBytes(f.size)}`;
  });
  bindDragDrop($('#patchUploadPane .drop-zone'), $('#patchUploadInput'), (f) => {
    state.patchUploadFile = f;
    $('#patchUploadInfo').textContent = `${f.name} · ${fmtBytes(f.size)}`;
  });

  $('#createBtn').addEventListener('click', (e) => createVersionFromCurrentSource(e.currentTarget));
  $('#errorClose').addEventListener('click', hideErrorBanner);

  // version list delegation
  $('#versionList').addEventListener('click', (e) => {
    const item = e.target.closest('[data-version-id]');
    if (item) selectVersion(item.dataset.versionId);
  });

  // chain clicks
  $('#vdChain').addEventListener('click', (e) => {
    const node = e.target.closest('[data-chain-id]');
    if (node) selectVersion(node.dataset.chainId);
  });

  // tabs
  $$('.tab').forEach((t) => t.addEventListener('click', () => switchTab(t.dataset.tab)));

  // tree controls
  $('#treeSearch').addEventListener('input', (e) => { state.treeQuery = e.target.value; renderTree(); });
  $('#treeExpandAll').addEventListener('click', () => { state.collapsedTree.clear(); renderTree(); });
  $('#treeCollapseAll').addEventListener('click', () => {
    state.collapsedTree = new Set(collectDirPaths(state.manifest.tree));
    renderTree();
  });
  $('#segSearch').addEventListener('input', (e) => { state.segQuery = e.target.value; renderSegments(); });

  // patch modal
  $('#patchBtn').addEventListener('click', openPatchModal);
  $('#patchClose').addEventListener('click', closePatchModal);
  $('#patchCancel').addEventListener('click', closePatchModal);
  $('#patchModal').addEventListener('click', (e) => { if (e.target === $('#patchModal')) closePatchModal(); });
  $$('[data-patch-tab]').forEach((b) => b.addEventListener('click', () => setPatchTab(b.dataset.patchTab)));
  $('#patchSubmit').addEventListener('click', (e) => submitPatch(e.currentTarget));
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closePatchModal(); closeDrawer(); } });

  // drawer
  $('#drawerClose').addEventListener('click', closeDrawer);
  $('#fileDrawer').addEventListener('click', (e) => { if (e.target === $('#fileDrawer')) closeDrawer(); });

  // reimport
  $('#reimportBtn').addEventListener('click', runReimport);

  // empty-state quick actions
  $('#quickLegal').addEventListener('click', async () => {
    state.sourceTab = 'sample';
    $$('[data-source-tab]').forEach((x) => x.classList.toggle('active', x.dataset.sourceTab === 'sample'));
    $('#samplePane').classList.remove('hidden');
    $('#uploadPane').classList.add('hidden');
    state.sampleFilter = 'all';
    $$('[data-sample-filter]').forEach((x) => x.classList.toggle('active', x.dataset.sampleFilter === 'all'));
    $('#sampleSearch').value = '';
    state.selectedSampleId = 'legal-multiseg';
    renderSampleList();
    await createVersionFromCurrentSource($('#createBtn'));
  });
  $('#quickMalformed').addEventListener('click', () => {
    state.sourceTab = 'sample';
    $$('[data-source-tab]').forEach((x) => x.classList.toggle('active', x.dataset.sourceTab === 'sample'));
    $('#samplePane').classList.remove('hidden');
    $('#uploadPane').classList.add('hidden');
    state.sampleFilter = 'malformed';
    $$('[data-sample-filter]').forEach((x) => x.classList.toggle('active', x.dataset.sampleFilter === 'malformed'));
    renderSampleList();
    $('#sourceCard')?.scrollIntoView({ behavior: 'smooth' });
    $('#sampleList').scrollIntoView({ behavior: 'smooth', block: 'center' });
  });

  pollHealth();
  setInterval(pollHealth, 10000);

  (async () => {
    try {
      await loadSamples();
      await loadVersions();
      if (state.versions.length && !state.currentId) {
        // Select the newest version for immediate inspection.
        await selectVersion(state.versions[state.versions.length - 1].id);
      }
    } catch (err) {
      showErrorBanner(err, '初始化失败：无法连接服务端');
    }
  })();
}

function collectDirPaths(node) {
  const out = [];
  const walk = (n) => {
    if (n.path && n.children && n.children.length) out.push(n.path);
    (n.children || []).forEach(walk);
  };
  walk(node);
  return out;
}

document.addEventListener('DOMContentLoaded', init);
