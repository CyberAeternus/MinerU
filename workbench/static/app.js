/* MinerU 表格复核工作台前端：原生 JS，无构建依赖 */
'use strict';

// ---------------------------------------------------------------------------
// 基础工具
// ---------------------------------------------------------------------------
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
const fmtMs = (ms) => (ms == null || Number.isNaN(Number(ms))) ? '' : (Number(ms) < 1000 ? `${Math.round(Number(ms))} ms` : `${(Number(ms) / 1000).toFixed(1)} s`);
const fmtBytes = (n) => {
  if (!n) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
};
const fmtTime = (iso) => {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19).replace('T', ' ');
  const p = (x) => String(x).padStart(2, '0');
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};
const pretty = (value) => {
  try { return JSON.stringify(value, null, 2); } catch { return String(value); }
};
const shortText = (value, n = 60) => {
  const s = value == null ? '' : (typeof value === 'string' ? value : pretty(value));
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
};

// ---------------------------------------------------------------------------
// 多边形（IR polygon，归一化 [0,1]）：[[x,y],...] / [{x,y},...] / 平铺偶数数组 → [[x,y],...]
// ---------------------------------------------------------------------------
function normalizePolygon(raw) {
  if (raw == null) return null;
  let pts = null;
  if (Array.isArray(raw)) {
    if (raw.length >= 3 && raw.every((p) => Array.isArray(p) && p.length >= 2)) {
      pts = raw.map((p) => [Number(p[0]), Number(p[1])]);
    } else if (raw.length >= 3 && raw.every((p) => p && typeof p === 'object' && !Array.isArray(p) && 'x' in p && 'y' in p)) {
      pts = raw.map((p) => [Number(p.x), Number(p.y)]);
    } else if (raw.length >= 6 && raw.length % 2 === 0 && raw.every((v) => typeof v === 'number')) {
      pts = [];
      for (let i = 0; i < raw.length; i += 2) pts.push([Number(raw[i]), Number(raw[i + 1])]);
    }
  }
  if (!pts) return null;
  pts = pts.filter(([x, y]) => Number.isFinite(x) && Number.isFinite(y) && x >= 0 && x <= 1 && y >= 0 && y <= 1);
  if (pts.length < 3) return null;
  // 面积退化（共线/重合）视为无效
  let area2 = 0;
  for (let i = 0; i < pts.length; i += 1) {
    const [x1, y1] = pts[i]; const [x2, y2] = pts[(i + 1) % pts.length];
    area2 += x1 * y2 - x2 * y1;
  }
  return Math.abs(area2) / 2 > 1e-12 ? pts : null;
}

function polygonPointsAttr(pts) {
  return pts.map(([x, y]) => `${x.toFixed(5)},${y.toFixed(5)}`).join(' ');
}

/** 详情面板的多边形信息：点数 + 可折叠归一化坐标 + 来源说明。 */
function polygonDetailHtml(obj, sourceLabel = 'IR 多边形（output/ocr_ir.json）') {
  const pts = normalizePolygon(obj && obj.polygon);
  if (!pts) return '';
  const coords = pts.map(([x, y]) => `[${x.toFixed(4)}, ${y.toFixed(4)}]`).join(', ');
  return `<dt>多边形（polygon）</dt><dd>${pts.length} 点 <span class="muted small">（归一化 [0,1]，叠加以多边形实线为主，bbox 细虚线为参考）</span>
    <details class="fold" style="margin-top:4px"><summary>归一化坐标（${pts.length} 点）</summary><div class="mono small" style="white-space:pre-wrap;max-width:380px;margin-top:4px">${esc(coords)}</div></details>
    <div class="muted small" style="margin-top:2px">来源：${esc(sourceLabel)}</div></dd>`;
}

const STATUS_META = {
  green: { icon: '✓', label: '确定' },
  yellow: { icon: '!', label: '待复核' },
  red: { icon: '✕', label: '冲突/无效' },
  neutral: { icon: '·', label: '空/无需复核' },
};
const TASK_STATUS_LABEL = {
  planned: '待确认方案', queued: '排队中', running: '解析中', succeeded: '已完成',
  failed: '失败', cancelled: '已取消', timed_out: '超时',
};
const ALIGN_LABEL = { grid_aligned: '逐格对齐', grid_mismatch: '网格不一致·按文本对比', no_counterpart: '无对应表', only_reference: '仅参考侧有表' };

function badge(status, small = false) {
  const meta = STATUS_META[status] || STATUS_META.neutral;
  return `<span class="badge ${esc(status)} ${small ? 'small' : ''}"><span class="ic">${meta.icon}</span>${esc(meta.label)}</span>`;
}
function ruleBadge(status) {
  const map = { pass: ['green', '✓', '通过'], fail: ['red', '✕', '失败'], skipped: ['neutral', '·', '跳过'] };
  const [cls, icon, label] = map[status] || map.skipped;
  return `<span class="badge ${cls} small"><span class="ic">${icon}</span>${label}</span>`;
}
function okBadge(ok) {
  return ok
    ? '<span class="badge green small"><span class="ic">✓</span>成功</span>'
    : '<span class="badge red small"><span class="ic">✕</span>失败</span>';
}
function reasonsList(reasons, limit = 99) {
  if (!reasons || !reasons.length) return '<span class="muted small">（无）</span>';
  const icon = { ok: '✓', warn: '!', error: '✕', info: 'i' };
  return `<ul class="reason-list">${reasons.slice(0, limit).map((r) => `<li class="${esc(r.level || 'info')}"><span class="lv">${icon[r.level] || 'i'}</span><span>${esc(r.text)}</span></li>`).join('')}</ul>`;
}

function toast(message, type = 'info', ms = 3800) {
  const box = $('#toasts');
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = message;
  box.appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .25s'; setTimeout(() => el.remove(), 260); }, ms);
}
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制到剪贴板', 'info', 1600);
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); toast('已复制到剪贴板', 'info', 1600); } catch { toast('复制失败，请手动复制', 'error'); }
    ta.remove();
  }
}
async function api(path, { method = 'GET', body, form, allowError = false } = {}) {
  const opts = { method, headers: {} };
  if (form) opts.body = form;
  else if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  let resp;
  try { resp = await fetch(path, opts); } catch (err) { throw new Error('无法连接到工作台服务，请确认服务仍在运行'); }
  const text = await resp.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
  if (!resp.ok) {
    if (allowError) return { __httpError: true, status: resp.status, ...data };
    const msg = (data && data.error && data.error.message) || `请求失败（HTTP ${resp.status}）`;
    throw new Error(msg);
  }
  return data;
}

// ---------------------------------------------------------------------------
// 全局状态
// ---------------------------------------------------------------------------
const PRESETS = {
  invoice: {
    prompt: '提取发票号码、开票日期、购买方、销售方、金额、税额、价税合计（小写与大写）以及明细行，输出结构化 JSON；找不到的字段填 null。',
    example: {
      invoice_number: '发票号码', invoice_date: '开票日期', buyer: '购买方名称', seller: '销售方名称',
      amount: 0, tax: 0, total: 0, total_in_words: '价税合计（大写）',
      line_items: [{ name: '项目名称', amount: 0 }],
    },
  },
  waybill: {
    prompt: '提取运单号、集装箱号、发货人、收货人、发站、到站与合计金额，输出结构化 JSON；找不到的字段填 null。',
    example: {
      waybill_number: '运单号', container_number: '集装箱号', consignor: '发货人', consignee: '收货人',
      dispatch_station: '发站', destination_station: '到站', total_amount: 0,
    },
  },
  invoice_blocks: {
    prompt: '从非表格内容块（text/doc_title/header 等）中提取发票号码、开票日期、购买方、销售方、抬头与交货条件，输出结构化 JSON；找不到的字段填 null。',
    example: {
      invoice_number: '发票号码', invoice_date: '开票日期', buyer: '购买方', seller: '销售方',
      issuer_header: '抬头', delivery_term: '交货条件',
    },
    template: {
      invoice_number: '{{regex:Invoice\\s*No\\.?\\s*([A-Za-z0-9]{6,20})|group:1|source:block}}',
      invoice_date: '{{regex:Date\\s+(\\d{1,2}/\\d{1,2}/\\d{4})|group:1|source:block}}',
      buyer: '{{regex:(Symtake Chemical\\s*\\(HK\\)[^\\n]{0,60})|group:1|source:block}}',
      seller: '{{regex:(ARLANXEO Emulsion Rubber[^\\n]{0,60})|group:1|source:block}}',
      issuer_header: '{{block:p0-b0}}',
      delivery_term: '{{block:p0-b11}}',
    },
  },
};

const state = {
  tasks: [],
  currentId: null,
  task: null,
  view: null,
  artifacts: null,
  planData: null,
  logic: null,
  activeTab: 'locate',
  // 定位页
  blocksView: null,
  pageIdx: 0, zoom: 0.75, tableFilter: 'all', showTables: true, showCells: true, showBlocks: true, contentMode: 'all', colorByStatus: true,
  selectedCellId: null, selectedBlockId: null, selectedTableKey: null, tablePanelKey: null,
  blockPageFilter: 'all', blockTypeFilter: 'all', blockStatusFilter: 'all', blockSearch: '',
  // 提示词页
  promptFormTaskId: null,
  promptRunning: false, promptError: null, promptResult: null,
  promptEditorText: null, promptEditorDirty: false,
  promptForm: {
    mode: 'offline', prompt: '', example: '', schema: '', template: '', templateNotes: [],
    profile: 'auto', context: { max_chars: 12000, include_markdown: true, include_table_html: true, include_cells: true, include_blocks: true },
    llm: { base_url: '', model: '', api_key: '', timeout_s: 90 }, maxAttempts: 2, profileTouched: false,
  },
  // 复核页
  review: null, reviewRunning: false, reviewError: null,
  referenceId: '', profile: 'auto', reviewer: localStorage.getItem('wf.reviewer') || '',
  rulesDefault: null, rulesText: '', rulesDirty: false,
  fieldFilter: 'all', fieldSearch: '', editingField: null, editingCell: null, editingBlock: null,
  cellFilter: 'all', cellTableFilter: 'all', cellSearch: '', reviewBucket: 'primary',
  blockBucket: 'primary', blockReviewFilter: 'all', blockReviewType: 'all', blockReviewSearch: '',
  // 输出页
  mdMode: 'rendered', mdCache: {}, mdLoading: false,
  // 上传
  pendingFiles: [], uploading: false,
  // 识别后端注册表
  backends: [], backendLabels: null, backendId: 'mineru',
  // 抽屉
  drawer: { open: false, tab: 'task', ctx: null, logTimer: null, planCache: {} },
  llmStatus: null,
  pollTimer: null,
  tasksRefreshAt: 0,
  // 每个标签页离开时的滚动快照（用于页内点选/定位返回时恢复列表滚动位置；切换任务/筛选时清空）
  tabScroll: { locate: null, review: null },
};

// ---------------------------------------------------------------------------
// 初始化
// ---------------------------------------------------------------------------
async function init() {
  bindGlobalEvents();
  await Promise.all([loadBackends(), loadLlmStatus(), loadTasks(), loadRulesDefault(), loadLogic()]);
  const qs = new URLSearchParams(location.search);
  const wanted = qs.get('task');
  if (wanted && state.tasks.some((t) => t.id === wanted)) {
    await selectTask(wanted);
  }
}

function bindGlobalEvents() {
  // 统一按钮点击委托
  document.addEventListener('click', (ev) => {
    const el = ev.target.closest('[data-act]');
    if (!el) return;
    const act = el.dataset.act;
    if (el.disabled) return;
    handleAction(act, el, ev).catch((err) => { console.error(err); toast(err.message || String(err), 'error'); });
  });
  document.addEventListener('change', (ev) => {
    const el = ev.target.closest('[data-change]');
    if (!el) return;
    handleChange(el.dataset.change, el, ev).catch((err) => { console.error(err); toast(err.message || String(err), 'error'); });
  });
  document.addEventListener('input', (ev) => {
    const el = ev.target.closest('[data-input]');
    if (!el) return;
    handleInput(el.dataset.input, el);
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') { closeDrawer(); toggleDownloadMenu(false); }
  });
  document.addEventListener('click', (ev) => {
    if (!ev.target.closest('.dropdown')) toggleDownloadMenu(false);
  });
  // 上传区
  const dz = $('#dropzone');
  const fi = $('#file-input');
  dz.addEventListener('click', (ev) => { if (ev.target !== fi) fi.click(); });
  dz.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); fi.click(); } });
  dz.addEventListener('dragover', (ev) => { ev.preventDefault(); dz.classList.add('drag'); });
  dz.addEventListener('dragleave', () => dz.classList.remove('drag'));
  dz.addEventListener('drop', (ev) => {
    ev.preventDefault(); dz.classList.remove('drag');
    addPendingFiles(Array.from(ev.dataTransfer.files || []));
  });
  fi.addEventListener('change', () => { addPendingFiles(Array.from(fi.files || [])); fi.value = ''; });
  $('#btn-upload').addEventListener('click', () => uploadPending().catch((e) => toast(e.message, 'error')));
  const backendSel = $('#backend-select');
  if (backendSel) backendSel.addEventListener('change', () => { state.backendId = backendSel.value; renderProfileSelector(); });
  const tierSel = $('#tier-select');
  if (tierSel) tierSel.addEventListener('change', () => renderBackendCaps());
  const importBtn = $('#btn-import-ir');
  if (importBtn) importBtn.addEventListener('click', () => importIrDirectory().catch((e) => toast(e.message, 'error')));
  $('#btn-refresh-tasks').addEventListener('click', () => loadTasks().then(() => toast('任务列表已刷新', 'info', 1500)));
  $('#btn-llm-recheck').addEventListener('click', () => loadLlmStatus(true));
  $('#btn-global-logic').addEventListener('click', () => openDrawer('parse', { scope: 'global' }));
  $('#llm-pill').addEventListener('click', () => openDrawer('llm', { scope: 'global' }));
  $('#btn-task-plan').addEventListener('click', () => openDrawer('task', { taskId: state.currentId }));
  $('#btn-task-log').addEventListener('click', () => openDrawer('log', { taskId: state.currentId }));
  $('#btn-task-cancel').addEventListener('click', () => cancelTask(state.currentId));
  $('#btn-download').addEventListener('click', (ev) => { ev.stopPropagation(); toggleDownloadMenu(); });
  $('#tabs').addEventListener('click', (ev) => {
    const tab = ev.target.closest('.tab');
    if (tab) switchTab(tab.dataset.tab);
  });
  $('#drawer-close').addEventListener('click', closeDrawer);
  $('#drawer-mask').addEventListener('click', closeDrawer);
  // 强制 OCR 复选框与 OCR 模式联动
  const force = $('#force-ocr');
  const ocrSel = $('#ocr-mode');
  force.addEventListener('change', () => { if (force.checked) ocrSel.value = 'ocr'; else if (ocrSel.value === 'ocr') ocrSel.value = 'auto'; });
  ocrSel.addEventListener('change', () => { force.checked = ocrSel.value === 'ocr'; });
}

// ---------------------------------------------------------------------------
// 识别后端与能力矩阵
// ---------------------------------------------------------------------------
const CONFIDENCE_TEXT = { full: '完整置信度', layout_only: '仅布局级弱信号', none: '无置信度' };
const CONFIDENCE_SAFE = (level) => CONFIDENCE_TEXT[level || 'none'] || String(level || '无置信度');
const CONFIDENCE_SOURCE_TEXT = { layout_model: '版面检测分（弱信号）', ocr_rec_mean: 'OCR 识别分均值（弱信号）' };
function confidenceLabel(obj, level) {
  const src = obj && obj.confidence_source;
  if (src && CONFIDENCE_SOURCE_TEXT[src]) return `置信度（${CONFIDENCE_SOURCE_TEXT[src]}）`;
  return `置信度（${CONFIDENCE_TEXT[level] || level || '弱信号'}）`;
}
function postprocessPlanHtml(pp) {
  if (!pp) return '';
  const feats = (pp.features || []).map((f) => `<li>${f.requested ? '☑' : '☐'} <b>${esc(f.label)}</b> — ${esc(f.description)}${f.requested && !f.available ? `（不可用：${esc(f.reason || '')}）` : ''}</li>`).join('');
  return `<dt>多页后处理</dt><dd>${esc(pp.summary || (pp.enabled ? '已开启' : '未开启'))}${feats ? `<ul class="plan-list small" style="margin:4px 0 0">${feats}</ul>` : ''}${pp.notes && pp.notes.length ? `<div class="muted small">${pp.notes.map(esc).join(' ')}</div>` : ''}</dd>`;
}
function renderPostprocessHint(data) {
  const hint = $('#pp-hint');
  const llm = data || state.llmStatus || {};
  const available = !!llm.available;
  const rec = llm.recommended || {};
  const disabled = !available;
  ['#pp-title-leveling', '#pp-cell-merge'].forEach((sel) => { const el = $(sel); if (el) { el.disabled = disabled; if (disabled) el.checked = false; } });
  if (!hint) return;
  if (available) {
    hint.innerHTML = `<span class="ok-text">可用：</span>LLM ${esc(rec.base_url || '已探测')}${rec.model ? ' · ' + esc(rec.model) : ''}（API Key ${rec.api_key_set ? '已设置' : '未设置'}）；勾选后解析完成前执行并写入 IR capabilities.multi_page_postprocess。`;
  } else {
    hint.innerHTML = `<span class="warn-text">不可用：</span>未探测到可用 LLM（需 OpenAI 兼容服务；配置 WORKBENCH_LLM_BASE_URL/OPENAI_BASE_URL 与 WORKBENCH_LLM_MODEL/OPENAI_MODEL 后重试）。未配置时服务端会明确拒绝开启请求并给出原因，不会静默跳过。`;
  }
}

/** 能力徽标（单元格级定位 / 阅读顺序 / HTML 表格 / 置信度级别 / 多页后处理等）。 */
function capabilityBadgesHtml(caps) {
  const c = caps || {};
  const conf = c.confidence || 'none';
  const mp = Array.isArray(c.multi_page_postprocess) ? c.multi_page_postprocess : [];
  const items = [
    ['cell_bbox', '单元格级定位', c.cell_bbox ? '支持' : '不支持', !!c.cell_bbox],
    ['block_bbox', '块级定位', c.block_bbox ? '支持' : '不支持', !!c.block_bbox],
    ['reading_order', '阅读顺序', c.reading_order ? '支持' : '不支持', !!c.reading_order],
    ['html_tables', 'HTML 表格', c.html_tables ? '支持' : '不支持', !!c.html_tables],
    ['confidence', '置信度', CONFIDENCE_TEXT[conf] || conf, conf !== 'none'],
    ['multi_page_postprocess', '多页后处理', mp.length ? mp.join('、') : '不启用', mp.length > 0],
    ['polygon', '多边形', c.polygon ? '支持' : '仅矩形 bbox', !!c.polygon],
    ['page_image', '页图', c.page_image ? '可用' : '不可用', !!c.page_image],
    ['image_crops', '图像裁图', c.image_crops ? '可用' : '不可用', !!c.image_crops],
  ];
  return `<div class="cap-badges">${items.map(([key, label, text, on]) => `<span class="cap-badge ${on ? 'on' : 'off'}" data-cap="${esc(key)}" title="${esc(label)}：${esc(text)}"><b>${esc(label)}</b>${esc(text)}</span>`).join('')}</div>`;
}

function backendChip(t) {
  const id = (t && (t.backend || (t.backend_info && t.backend_info.id))) || 'mineru';
  const label = (t && (t.backend_label || (t.backend_info && t.backend_info.label))) || (id === 'paddleocr_vl' ? 'PaddleOCR-VL' : 'MinerU');
  return `<span class="chip backend chip-${esc(id)}" title="识别后端">${esc(label)}</span>`;
}

async function loadBackends(force = false) {
  try {
    const data = await api('/api/backends');
    state.backends = data.backends || [];
    state.backendLabels = data.labels || null;
    if (!state.backends.some((b) => b.id === state.backendId)) state.backendId = (state.backends[0] && state.backends[0].id) || 'mineru';
    renderBackendSelector();
  } catch (err) {
    // 注册表加载失败不阻塞页面；保留默认 MinerU 选项
    const box = $('#backend-caps');
    if (box) box.innerHTML = `<div class="notice warn small">后端注册表加载失败：${esc(err.message)}</div>`;
  }
}

function currentBackend() {
  return state.backends.find((b) => b.id === state.backendId) || state.backends[0] || null;
}

function currentBackendProfile() {
  const b = currentBackend();
  if (!b) return null;
  const sel = $('#tier-select');
  const tier = sel ? sel.value : '';
  return (b.profiles || []).find((p) => p.id === tier) || (b.profiles || [])[0] || null;
}

function renderBackendSelector() {
  const sel = $('#backend-select');
  if (sel) {
    if (state.backends.length) {
      sel.innerHTML = state.backends.map((b) => `<option value="${esc(b.id)}" ${b.id === state.backendId ? 'selected' : ''}>${esc(b.label)}${b.available ? '' : '（不可用）'}</option>`).join('');
    }
    sel.value = state.backendId;
  }
  renderProfileSelector();
}

function renderProfileSelector() {
  const sel = $('#tier-select');
  const b = currentBackend();
  if (sel && b) {
    const prev = sel.value;
    const profiles = b.profiles || [];
    if (profiles.length) {
      sel.innerHTML = profiles.map((p) => `<option value="${esc(p.id)}">${esc(p.label)}${p.description ? ' — ' + esc(p.description) : ''}</option>`).join('');
      if (profiles.some((p) => p.id === prev)) sel.value = prev;
    }
  }
  renderBackendCaps();
}

function renderBackendCaps() {
  const box = $('#backend-caps');
  const b = currentBackend();
  const profile = currentBackendProfile();
  const uploadBtn = $('#btn-upload');
  if (!b) { if (box) box.innerHTML = ''; if (uploadBtn) uploadBtn.disabled = false; return; }
  const caps = (profile && profile.capabilities) || {};
  const degs = (profile && profile.degradations) || [];
  const unavailable = !b.available;
  if (box) {
    box.innerHTML = `
      <div class="cap-head"><b>${esc(b.label)}</b>${profile ? ` · <span class="muted">${esc(profile.label)}</span>` : ''}${unavailable ? ' <span class="badge red small"><span class="ic">✕</span>不可用</span>' : ' <span class="badge green small"><span class="ic">✓</span>可用</span>'}</div>
      ${unavailable ? `<div class="notice warn small" style="margin:6px 0"><b>未配置 / 不可用：</b>${esc(b.unavailable_reason || '未配置')}${b.configure_hint ? `<br><span class="muted">${esc(b.configure_hint)}</span>` : ''}</div>` : ''}
      ${capabilityBadgesHtml(caps)}
      ${degs.length ? `<details class="fold small"><summary>该后端/档位的预期降级项（${degs.length}）</summary><ul class="plan-list small">${degs.map((d) => `<li>${esc(d)}</li>`).join('')}</ul></details>` : ''}`;
  }
  if (uploadBtn) uploadBtn.disabled = unavailable || state.uploading;
  if (uploadBtn && unavailable) uploadBtn.title = b.unavailable_reason || '该后端未配置';
  else if (uploadBtn) uploadBtn.title = '';
}

async function importIrDirectory() {
  const input = $('#ir-import-path');
  const path = input ? input.value.trim() : '';
  if (!path) { toast('请填写 ocr_ir.json 所在本地目录或文件路径', 'warn'); return; }
  const btn = $('#btn-import-ir');
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/import-ir', { method: 'POST', body: { path } });
    toast('已导入 IR（只读预览任务）', 'info');
    await loadTasks();
    await selectTask(res.id);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// 当前任务的能力矩阵（优先用视图里的实际能力，其次任务摘要里的静态能力）
function taskCapabilities() {
  if (state.view && state.view.capabilities) return state.view.capabilities;
  if (state.task && state.task.capabilities) return state.task.capabilities;
  return state.blocksView && state.blocksView.capabilities ? state.blocksView.capabilities : {};
}

function cellBboxSupported() {
  const c = taskCapabilities();
  return c.cell_bbox !== false;
}

// ---------------------------------------------------------------------------
// 任务列表与上传
// ---------------------------------------------------------------------------
async function loadTasks() {
  try {
    const data = await api('/api/tasks');
    state.tasks = data.tasks || [];
    renderTaskList();
  } catch (err) {
    $('#task-list').innerHTML = `<div class="notice error">${esc(err.message)}</div>`;
  }
}

function addPendingFiles(files) {
  const allowed = new Set(['pdf', 'png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'tif', 'tiff', 'jp2', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'rtf', 'odt', 'ods', 'odp', 'wps', 'et', 'dps', 'pages', 'numbers', 'key', 'html', 'htm', 'shtml', 'mhtml', 'mht', 'csv', 'tsv', 'epub', 'ofd', 'tex', 'latex']);
  for (const file of files) {
    const ext = (file.name.includes('.') ? file.name.split('.').pop() : '').toLowerCase();
    if (!allowed.has(ext)) { toast(`不支持的文件类型：${file.name}（.${ext}）`, 'warn'); continue; }
    if (state.pendingFiles.some((f) => f.file.name === file.name && f.file.size === file.size)) continue;
    state.pendingFiles.push({ file, status: 'pending', message: '' });
  }
  renderUploadQueue();
}

function renderUploadQueue() {
  const el = $('#upload-queue');
  el.innerHTML = state.pendingFiles.map((item, i) => `<div class="upload-item"><span class="name" title="${esc(item.file.name)}">${esc(item.file.name)}</span><span class="muted">${fmtBytes(item.file.size)}</span><span class="chip ${item.status === 'done' ? 'succeeded' : item.status === 'error' ? 'failed' : ''}">${item.status === 'done' ? '已创建' : item.status === 'error' ? '失败' : item.status === 'uploading' ? '上传中' : '待上传'}</span><button class="btn tiny ghost" data-act="remove-pending" data-idx="${i}" ${state.uploading ? 'disabled' : ''}>✕</button></div>`).join('');
}

async function uploadPending() {
  if (state.uploading) return;
  const pending = state.pendingFiles.filter((p) => p.status === 'pending' || p.status === 'error');
  if (!pending.length) { toast('请先选择要上传的 PDF / 图片文件', 'warn'); return; }
  state.uploading = true;
  $('#btn-upload').disabled = true;
  let firstTaskId = null; let failed = 0; let lastError = '';
  const tier = $('#tier-select').value;
  const pageRange = $('#page-range').value.trim();
  const ocrMode = $('#ocr-mode').value;
  const postprocess = [];
  if ($('#pp-title-leveling') && $('#pp-title-leveling').checked) postprocess.push('title_leveling');
  if ($('#pp-cell-merge') && $('#pp-cell-merge').checked) postprocess.push('cross_page_table_cell_merge');
  for (const item of pending) {
    item.status = 'uploading'; item.message = ''; renderUploadQueue();
    const fd = new FormData();
    fd.append('file', item.file, item.file.name);
    fd.append('backend', state.backendId || 'mineru');
    fd.append('tier', tier); fd.append('page_range', pageRange); fd.append('ocr_mode', ocrMode); fd.append('postprocess', JSON.stringify(postprocess)); fd.append('auto_start', 'false');
    try {
      const res = await api('/api/tasks', { method: 'POST', form: fd });
      item.status = 'done'; item.message = res.id;
      if (!firstTaskId) firstTaskId = res.id;
    } catch (err) {
      item.status = 'error'; item.message = err.message; failed += 1; lastError = err.message;
    }
    renderUploadQueue();
  }
  state.uploading = false;
  renderBackendCaps();
  await loadTasks();
  if (firstTaskId) {
    // 打开最近创建的任务（展示执行方案）
    const newest = state.tasks.find((t) => t.id === item_last_id(pending)) || state.tasks.find((t) => t.id === firstTaskId);
    await selectTask((newest && newest.id) || firstTaskId);
  }
  if (failed) toast(`${failed} 个文件上传失败：${lastError}`, 'error'); else toast('已上传并生成执行方案，请确认后开始解析', 'info');
  setTimeout(() => { state.pendingFiles = state.pendingFiles.filter((p) => p.status !== 'done'); renderUploadQueue(); }, 1200);
}
function item_last_id(pending) {
  const last = pending[pending.length - 1];
  return last && last.message ? last.message : null;
}

function taskMetaLine(t) {
  const s = t.summary || {};
  const bits = [backendChip(t), `<span class="chip tier">${esc(t.tier_actual || t.tier)}${t.tier_actual && t.tier_actual !== t.tier ? '（请求 ' + esc(t.tier) + '）' : ''}</span>`];
  if (t.postprocess && t.postprocess.length) bits.push(`<span class="chip" title="MinerU llm_aided 多页后处理">多页后处理 ${t.postprocess_applied ? '已执行' : '已请求'}</span>`);
  if (t.ir_import) bits.push('<span class="chip">导入IR</span>');
  if (t.parse_mode) bits.push(`<span class="chip">${esc(t.parse_mode)}</span>`);
  if (s.pages != null) bits.push(`<span class="chip">${s.pages} 页</span>`);
  if (s.tables != null) bits.push(`<span class="chip">表格 ${s.tables}</span>`);
  if (s.cells != null) bits.push(`<span class="chip">单元格 ${s.cells}${s.cell_source ? '（' + esc(s.cells_label || s.cell_source) + '）' : ''}</span>`);
  if (s.blocks != null) bits.push(`<span class="chip">非表格内容块 ${s.blocks}</span>`);
  if (t.elapsed_ms != null) bits.push(`<span class="chip">${fmtMs(t.elapsed_ms)}</span>`);
  bits.push(`<span class="chip">${esc(fmtTime(t.created_at))}</span>`);
  return bits.join('');
}

function renderTaskList() {
  const el = $('#task-list');
  const prevScrollTop = el ? el.scrollTop : 0;
  if (!state.tasks.length) { el.innerHTML = '<div class="muted pad">还没有任务，先在左侧上传一个 PDF / 图片。</div>'; el.scrollTop = 0; return; }
  el.innerHTML = state.tasks.map((t) => {
    const active = t.id === state.currentId ? 'active' : '';
    const p = t.progress || {};
    let actions = '';
    if (t.status === 'planned') {
      actions = `<button class="btn tiny primary" data-act="start-task" data-id="${esc(t.id)}">确认并开始</button>
                 <button class="btn tiny ghost" data-act="show-task-plan" data-id="${esc(t.id)}">方案</button>
                 <button class="btn tiny ghost danger" data-act="cancel-task" data-id="${esc(t.id)}">取消</button>`;
    } else if (t.status === 'queued' || t.status === 'running') {
      actions = `<button class="btn tiny ghost danger" data-act="cancel-task" data-id="${esc(t.id)}">取消</button>`;
    } else {
      actions = `<button class="btn tiny ghost" data-act="show-task-plan" data-id="${esc(t.id)}">方案</button>
                 <button class="btn tiny ghost" data-act="show-log" data-id="${esc(t.id)}">日志</button>
                 <button class="btn tiny ghost danger" data-act="delete-task" data-id="${esc(t.id)}">删除</button>`;
    }
    const prog = (t.status === 'queued' || t.status === 'running')
      ? `<div class="mini-progress"><i style="width:${Number(p.percent || 0)}%"></i></div><div class="muted small">${esc(p.message || '')}</div>` : '';
    const errLine = t.error && t.status !== 'succeeded' ? `<div class="small" style="color:var(--red);margin-top:4px">${esc(String(t.error).slice(0, 140))}</div>` : '';
    return `<div class="task-item ${active}" data-act="select-task" data-id="${esc(t.id)}">
      <div class="ti-top"><span class="ti-name" title="${esc(t.filename)}">${esc(t.filename)}</span><span class="chip ${esc(t.status)}">${esc(TASK_STATUS_LABEL[t.status] || t.status)}</span></div>
      <div class="ti-meta">${taskMetaLine(t)}</div>
      ${prog}${errLine}
      <div class="ti-actions">${actions}</div>
    </div>`;
  }).join('');
  // 任务列表重绘后保持原滚动位置（点选任务/轮询刷新不跳回顶部；切换任务只重置内容区列表）
  el.scrollTop = prevScrollTop;
  requestAnimationFrame(() => { el.scrollTop = prevScrollTop; });
}

async function loadLlmStatus(force = false) {
  const pill = $('#llm-pill');
  try {
    const data = await api(`/api/llm/status${force ? '?refresh=1' : ''}`);
    state.llmStatus = data;
    if (data.available) {
      pill.className = 'pill pill-ok';
      pill.textContent = `LLM 可用 · ${data.recommended && data.recommended.model ? data.recommended.model : '已探测'}`;
      pill.title = `推荐：${data.recommended ? data.recommended.base_url + ' / ' + data.recommended.model : ''}`;
    } else {
      pill.className = 'pill pill-warn';
      pill.textContent = 'LLM 未配置 · 使用离线模板';
      pill.title = '未探测到可用的 OpenAI 兼容 LLM；仍可使用离线模板映射模式';
    }
    renderLlmSummary(data);
    renderPostprocessHint(data);
    // 若表单尚未填写且探测到可用 LLM，自动预填
    const f = state.promptForm.llm;
    if (data.recommended) {
      if (!f.base_url) f.base_url = data.recommended.base_url || '';
      if (!f.model) f.model = data.recommended.model || '';
    }
    const bu = $('#pf-base-url'); const md = $('#pf-model');
    if (bu && !bu.value) bu.value = f.base_url; if (md && !md.value) md.value = f.model;
  } catch (err) {
    pill.className = 'pill pill-err';
    pill.textContent = 'LLM 探测失败';
    $('#llm-summary').innerHTML = `<div class="notice error">${esc(err.message)}</div>`;
  }
}

function renderLlmSummary(data) {
  const env = data.configured || {};
  const rows = (data.providers || []).map((p) => `<div class="llm-provider"><span><span class="dot ${p.reachable && p.models.length ? 'ok' : 'off'}"></span>${esc(p.name)}</span><span class="muted mono">${esc(p.base_url)}</span></div>`).join('');
  const envLine = env.base_url
    ? `<div class="small" style="margin-bottom:4px">环境变量：<code>${esc(env.base_url)}</code>${env.model ? ' · 模型 <code>' + esc(env.model) + '</code>' : ''} · API Key ${env.api_key_set ? '已设置' : '未设置'}</div>`
    : '<div class="small muted" style="margin-bottom:4px">环境变量 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL 未配置（也可在页面临时填写，密钥不落盘）。</div>';
  const hint = data.available
    ? `<div class="notice ok small" style="margin-top:6px">LLM 可用：${esc(data.recommended ? `${data.recommended.base_url} · ${data.recommended.model || '（未指定模型）'}` : '')}。提示词页可切换为 LLM 模式；没有可用 LLM 时可用离线模板兜底。</div>`
    : `<div class="notice warn small" style="margin-top:6px">未探测到可用 LLM：<br>· 可启动 Ollama（127.0.0.1:11434）或 LM Studio（127.0.0.1:1234）后点“重新探测”；<br>· 或设置 <code>OPENAI_BASE_URL</code> / <code>OPENAI_API_KEY</code> / <code>OPENAI_MODEL</code>；<br>· 离线模板模式不依赖 LLM，可直接生成带来源的结构化 JSON。</div>`;
  $('#llm-summary').className = 'llm-summary';
  $('#llm-summary').innerHTML = envLine + rows + hint;
}

async function loadRulesDefault() {
  try {
    const data = await api('/api/rules/default');
    state.rulesDefault = data.config;
    if (!state.rulesText) state.rulesText = pretty(data.config);
  } catch { /* 忽略 */ }
}

async function loadLogic() {
  if (state.logic) return state.logic;
  try { state.logic = await api('/api/plan/logic'); } catch { state.logic = { parse: [], prompt: [], review: [] }; }
  return state.logic;
}

// ---------------------------------------------------------------------------
// 任务选择 / 轮询 / 头部
// ---------------------------------------------------------------------------
function clearPolling() {
  if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
}

async function selectTask(id) {
  if (!id) return;
  clearPolling();
  if (state.currentId !== id) {
    state.currentId = id;
    state.view = null; state.blocksView = null; state.artifacts = null; state.planData = null;
    state.selectedCellId = null; state.selectedBlockId = null; state.pageIdx = 0; state.zoom = 0.75; state.tableFilter = 'all'; state.tablePanelKey = null;
    state.showTables = true; state.showCells = true; state.showBlocks = true; state.contentMode = 'all';
    state.blockPageFilter = 'all'; state.blockTypeFilter = 'all'; state.blockStatusFilter = 'all'; state.blockSearch = '';
    state.review = null; state.reviewError = null; state.editingField = null; state.editingCell = null; state.editingBlock = null;
    state.blockBucket = 'primary'; state.blockReviewFilter = 'all'; state.blockReviewType = 'all'; state.blockReviewSearch = '';
    state.promptResult = null; state.promptEditorText = null; state.promptEditorDirty = false; state.promptError = null;
    state.promptFormTaskId = null; state.mdCache = {};
    Object.assign(state.promptForm, { prompt: '', example: '', schema: '', template: '', templateNotes: [], profile: 'auto', profileTouched: false });
    state.referenceId = ''; state.fieldFilter = 'all'; state.fieldSearch = ''; state.cellFilter = 'all'; state.cellTableFilter = 'all'; state.cellSearch = '';
    state.reviewBucket = 'primary';
    state.rulesDirty = false;
    state.tabScroll = { locate: null, review: null };
    if (state.rulesDefault) state.rulesText = pretty(state.rulesDefault);
  }
  renderTaskList();
  await loadCurrentTask();
}

async function loadCurrentTask() {
  const id = state.currentId;
  if (!id) return;
  let task;
  try { task = await api(`/api/tasks/${id}`); } catch (err) { toast(err.message, 'error'); return; }
  if (state.currentId !== id) return;
  state.task = task;
  renderWorkspace();
  if (task.status === 'succeeded') {
    await loadSucceededData();
    if (state.currentId !== id) return;
    renderWorkspace();
  } else if (task.status === 'queued' || task.status === 'running') {
    schedulePoll();
  }
}

function schedulePoll() {
  clearPolling();
  state.pollTimer = setTimeout(async () => {
    const id = state.currentId;
    if (!id) return;
    try {
      const task = await api(`/api/tasks/${id}`);
      if (state.currentId !== id) return;
      state.task = task;
      await loadTasks();
      if (task.status === 'succeeded') {
        await loadSucceededData();
        renderWorkspace();
        toast('解析完成', 'info');
      } else if (task.status === 'queued' || task.status === 'running') {
        renderWorkspace();
        schedulePoll();
      } else {
        renderWorkspace();
        if (task.status === 'failed' || task.status === 'timed_out') toast(`解析${TASK_STATUS_LABEL[task.status]}：${task.error || ''}`, 'error', 6000);
      }
    } catch {
      schedulePoll();
    }
  }, 1300);
}

async function loadSucceededData() {
  const id = state.currentId;
  const [view, blocksView, structured, artifacts, planData] = await Promise.all([
    api(`/api/tasks/${id}/cells`).catch((e) => ({ __error: e.message })),
    api(`/api/tasks/${id}/blocks`).catch((e) => ({ __error: e.message })),
    api(`/api/tasks/${id}/structured`).catch(() => ({ present: false, data: null, meta: null, runs: [] })),
    api(`/api/tasks/${id}/artifacts`).catch(() => null),
    api(`/api/tasks/${id}/plan`).catch(() => null),
  ]);
  if (state.currentId !== id) return;
  state.view = view && !view.__error ? view : null;
  state.viewError = view && view.__error ? view.__error : null;
  state.blocksView = blocksView && !blocksView.__error ? blocksView : null;
  state.artifacts = artifacts;
  state.planData = planData;
  state.structured = structured;
  if (structured && structured.present) {
    state.promptEditorText = pretty(structured.data);
    state.promptEditorDirty = false;
    const meta = structured.meta || {};
    if (meta.run_id) {
      try {
        const rec = await api(`/api/tasks/${id}/runs/${meta.run_id}`);
        if (state.currentId === id) state.promptResult = rec;
      } catch { /* 运行记录可能缺失，忽略 */ }
    }
    prefillPromptFormFromRun(state.promptResult || {}, meta);
  }
  // 上次复核结果
  try {
    const last = await api(`/api/tasks/${id}/review/last`);
    if (state.currentId === id && last && last.present) {
      state.review = last;
      state.reviewError = null;
      state.rulesText = last.rules_config_text || state.rulesText;
      if (last.profile && state.profile === 'auto') state.profile = 'auto';
      if (last.reference_task_id && !state.referenceId) state.referenceId = last.reference_task_id;
    }
  } catch { /* 尚未复核 */ }
  if (state.view && state.view.pages && state.view.pages.length && !state.view.pages.some((p) => p.page_idx === state.pageIdx)) {
    state.pageIdx = state.view.pages[0].page_idx;
  }
  // 未手动选择参考任务时，自动选同一源文件（SHA-256 相同）的另一后端/另一档位成功任务，便于直接运行跨后端/跨档位交叉复核
  if (!state.referenceId) {
    const candidates = (state.tasks || []).filter((t) => t.id !== id && t.status === 'succeeded' && t.sha256 === state.task.sha256);
    const curBackend = state.task.backend || 'mineru';
    const curTier = state.task.tier_actual || state.task.tier;
    const prefer = candidates.find((t) => (t.backend || 'mineru') !== curBackend)
      || candidates.find((t) => (t.tier_actual || t.tier) !== curTier)
      || candidates[0];
    if (prefer) state.referenceId = prefer.id;
  }
  renderDownloadMenu();
}

function renderWorkspace() {
  const empty = $('#empty-state');
  const ws = $('#workspace');
  if (!state.task) { empty.classList.remove('hidden'); ws.classList.add('hidden'); return; }
  empty.classList.add('hidden'); ws.classList.remove('hidden');
  if (state.pendingFocus && state.view) applyPendingFocus();
  renderTaskHeader();
  renderPlanBanner();
}

function renderTaskHeader() {
  const t = state.task;
  if (!t) return;
  $('#task-name').textContent = t.filename;
  const chip = $('#task-status');
  chip.className = `status-chip ${t.status}`;
  chip.textContent = TASK_STATUS_LABEL[t.status] || t.status;
  const bits = [`识别后端 ${t.backend_label || t.backend || 'MinerU'}`, `档位 ${t.tier_actual || t.tier}${t.tier_actual && t.tier_actual !== t.tier ? `（请求 ${t.tier}）` : ''}${t.ir_import ? '（导入 IR）' : ''}`];
  if (t.backend_info && (t.backend_info.engine || t.backend_info.version)) bits.push(`引擎 ${[t.backend_info.engine, t.backend_info.version].filter(Boolean).join(' ')}`);
  if (t.parse_mode) bits.push(`parse_mode=${t.parse_mode}`);
  if (t.summary) { if (t.summary.pages != null) bits.push(`${t.summary.pages} 页`); if (t.summary.tables != null) bits.push(`表格 ${t.summary.tables}`); if (t.summary.cells != null) bits.push(`单元格 ${t.summary.cells}`); if (t.summary.blocks != null) bits.push(`非表格内容块 ${t.summary.blocks}`); }
  if (t.elapsed_ms != null) bits.push(`耗时 ${fmtMs(t.elapsed_ms)}`);
  bits.push(`任务 ${t.id}`);
  $('#task-meta').textContent = bits.join(' · ');
  const cancelBtn = $('#btn-task-cancel');
  if (t.status === 'queued' || t.status === 'running' || t.status === 'planned') cancelBtn.classList.remove('hidden'); else cancelBtn.classList.add('hidden');
  // 进度条
  const pb = $('#progress-bar');
  if (t.status === 'queued' || t.status === 'running') {
    pb.classList.remove('hidden');
    const p = t.progress || {};
    $('.progress-inner', pb).style.width = `${Math.max(2, Number(p.percent || 0))}%`;
    $('.progress-text', pb).textContent = `${TASK_STATUS_LABEL[t.status]} · ${p.message || ''} (${p.percent || 0}%)`;
  } else if (t.status === 'succeeded') {
    pb.classList.add('hidden');
  } else if (t.status === 'failed' || t.status === 'timed_out') {
    pb.classList.remove('hidden');
    $('.progress-inner', pb).style.width = '100%';
    $('.progress-inner', pb).style.background = 'linear-gradient(90deg,#ef4444,#b91c1c)';
    $('.progress-text', pb).textContent = `${TASK_STATUS_LABEL[t.status]}：${t.error || ''}`;
  } else if (t.status === 'planned') {
    pb.classList.add('hidden');
  } else {
    pb.classList.add('hidden');
  }
  // 标签页只对已完成任务显示
  const tabsEl = $('#tabs');
  const panels = ['#tab-locate', '#tab-prompt', '#tab-review', '#tab-output'];
  if (t.status === 'succeeded') {
    tabsEl.classList.remove('hidden');
    panels.forEach((p) => $(p).classList.remove('hidden'));
    renderActiveTab();
  } else {
    tabsEl.classList.add('hidden');
    panels.forEach((p) => { $(p).classList.add('hidden'); $(p).innerHTML = ''; });
    const msg = t.status === 'planned' ? '请确认下方“本次执行方案”后开始解析。' :
      t.status === 'failed' || t.status === 'timed_out' ? `解析失败：${t.error || '未知错误'}。可查看任务日志或重新上传。` :
        t.status === 'cancelled' ? '任务已取消。' : '解析进行中，请稍候…解析完成后将自动展示单元格与结构化结果。';
    $('#tab-locate').innerHTML = '';
    $('#tab-locate').classList.remove('hidden');
    $('#tab-locate').innerHTML = `<div class="card"><div class="notice ${t.status === 'failed' || t.status === 'timed_out' ? 'error' : 'info'}">${esc(msg)}</div>${t.error_detail ? `<pre class="raw" style="margin-top:10px;max-height:40vh">${esc(t.error_detail)}</pre>` : ''}</div>`;
  }
}

function renderPlanBanner() {
  const banner = $('#plan-banner');
  const t = state.task;
  if (!t || t.status !== 'planned' || !t.plan) { banner.classList.add('hidden'); banner.innerHTML = ''; return; }
  const plan = t.plan;
  banner.classList.remove('hidden');
  banner.innerHTML = `
    <div class="pb-head">
      <h3>📋 本次执行方案（开始前确认）<span class="muted small">任务 ${esc(t.id)}</span></h3>
      <div class="flex gap-8">
        <button class="btn primary" data-act="start-task" data-id="${esc(t.id)}">确认并开始解析</button>
        <button class="btn ghost danger" data-act="cancel-task" data-id="${esc(t.id)}">取消</button>
      </div>
    </div>
    <div class="plan-section">
      <div class="kv">
        <dt>识别后端 / 档位</dt><dd><b>${esc(plan.backend_label || plan.backend || 'MinerU')}</b> · <b>${esc(plan.tier_label || plan.tier)}</b> · ${esc((plan.engines || []).join('；'))}${plan.uses_vlm ? ' · 使用 VLM' : ' · 不使用 VLM'}</dd>
        <dt>后端能力</dt><dd>${capabilityBadgesHtml(plan.capabilities)}</dd>
        ${(plan.degradations || []).length ? `<dt>预期降级项</dt><dd><ul class="plan-list small">${plan.degradations.map((d) => `<li>${esc(d)}</li>`).join('')}</ul></dd>` : ''}
        ${postprocessPlanHtml(plan.postprocess)}
        ${plan.adapter ? `<dt>外部适配器</dt><dd>${plan.adapter.available ? `已配置：<code>${esc(plan.adapter.command || '')}</code>` : `未配置/不可用：${esc(plan.adapter.reason || '')}${plan.adapter.hint ? ' · ' + esc(plan.adapter.hint) : ''}`}</dd>` : ''}
        <dt>页码范围</dt><dd>${esc(plan.page_range || '全部页')}${plan.input && plan.input.pdf_text_layer_pages != null ? `（PDF 共 ${plan.input.pdf_page_count ?? '?'} 页，所选页含文本层 ${plan.input.pdf_text_layer_pages} 页 / ${plan.input.pdf_text_layer_chars} 字符${plan.input.scanned ? '，判定为扫描件' : ''}）` : ''}</dd>
        <dt>OCR 模式</dt><dd>${esc(plan.ocr_mode)} → 预计 <b>${esc(plan.expected_parse_mode)}</b>：${esc(plan.parse_mode_reason || '')}</dd>
        <dt>单元格来源</dt><dd>${esc(plan.cell_path || '')}</dd>
        <dt>输出位置</dt><dd><code>.orca/workbench/${esc(t.id)}/</code>（output/ 与 plan.json、run_log.json、task.log）</dd>
      </div>
      ${(plan.notes || []).length ? `<div class="notice info small" style="margin-top:8px">${plan.notes.map(esc).join('<br>')}</div>` : ''}
    </div>
    <details class="fold" style="margin-top:8px">
      <summary>查看执行步骤与判定逻辑（为什么这样选档位 / 单元格坐标如何换算 / 置信度规则）</summary>
      <div class="plan-section"><h4>预计步骤</h4><ol class="plan-list">${(plan.steps_plan || []).map((s) => `<li><b>${esc(s.step)}</b> — <span class="muted">${esc(s.expected || '')}</span></li>`).join('')}</ol></div>
      ${(plan.logic || []).map((sec) => `<div class="plan-section"><h4>${esc(sec.title)}</h4><ul class="plan-list">${sec.items.map((it) => `<li>${esc(it)}</li>`).join('')}</ul></div>`).join('')}
    </details>
    ${plan.deviations && plan.deviations.length ? `<div class="notice warn small" style="margin-top:8px">计划偏差：${plan.deviations.map(esc).join('；')}</div>` : ''}
  `;
}

function toggleDownloadMenu(force) {
  const menu = $('#download-menu');
  if (!menu) return;
  const show = force === undefined ? menu.classList.contains('hidden') : force;
  menu.classList.toggle('hidden', !show);
  if (show) renderDownloadMenu();
}

function renderDownloadMenu() {
  const menu = $('#download-menu');
  if (!menu || !state.task) return;
  const id = state.task.id;
  const a = state.artifacts;
  const link = (url, label, size, download = true) => `<a href="${esc(url)}" ${download ? '' : 'target="_blank" rel="noopener"'}><span>${esc(label)}</span><span class="size">${size != null ? fmtBytes(size) : '↗'}</span></a>`;
  const files = (a && a.files) || [];
  const logs = (a && a.logs) || [];
  const byKey = Object.fromEntries(files.map((f) => [f.key, f]));
  const logByKey = Object.fromEntries(logs.map((f) => [f.key, f]));
  const exists = (k) => byKey[k] && byKey[k].exists;
  const sections = [];
  const orig = [];
  if (exists('ocr_ir')) orig.push(link(byKey.ocr_ir.url, 'ocr_ir.json（公共识别 IR ocr-ir/1）', byKey.ocr_ir.size));
  if (exists('markdown')) orig.push(link(byKey.markdown.url, 'markdown.md（原始 Markdown）', byKey.markdown.size));
  if (exists('middle_json')) orig.push(link(byKey.middle_json.url, 'middle_json.json（Middle JSON 2.1）', byKey.middle_json.size));
  if (exists('structured_content')) orig.push(link(byKey.structured_content.url, 'structured_content.json', byKey.structured_content.size));
  if (exists('images')) orig.push(link(byKey.images.url, 'images.zip（表格/公式裁图）', null));
  if (orig.length) sections.push(`<h5>原始输出</h5>${orig.join('')}`);
  const cells = [];
  cells.push(link(`/api/tasks/${id}/files/table_cells`, 'table_cells.json（单元格块）', null));
  sections.push(`<h5>表格单元格</h5>${cells.join('')}`);
  const docBlocks = [];
  docBlocks.push(link(`/api/tasks/${id}/files/document_blocks`, 'document_blocks.json（非表格内容块）', exists('document_blocks') ? byKey.document_blocks.size : null));
  sections.push(`<h5>非表格内容块</h5>${docBlocks.join('')}`);
  const st = [];
  if (exists('structured')) st.push(link(byKey.structured.url, '_structured.json（结构化结果）', byKey.structured.size));
  if (exists('structured_final')) st.push(link(byKey.structured_final.url, '_structured_final.json（最终确认版，含来源 block_id/bbox）', byKey.structured_final.size));
  if (!st.length) st.push('<div class="muted small" style="padding:4px 8px">尚未生成结构化 JSON（在 ② 提示词结构化页生成）</div>');
  sections.push(`<h5>结构化 JSON</h5>${st.join('')}`);
  const logsHtml = [];
  if (logByKey.plan && logByKey.plan.exists) logsHtml.push(link(logByKey.plan.url, 'plan.json（执行方案）', logByKey.plan.size));
  if (logByKey.run_log && logByKey.run_log.exists) logsHtml.push(link(logByKey.run_log.url, 'run_log.json（实际执行记录）', logByKey.run_log.size));
  if (logByKey.task_log && logByKey.task_log.exists) logsHtml.push(link(logByKey.task_log.url, 'task.log（任务日志）', logByKey.task_log.size));
  if (logByKey.review && logByKey.review.exists) logsHtml.push(link(logByKey.review.url, 'review.json（人工复核记录）', logByKey.review.size));
  if (logsHtml.length) sections.push(`<h5>执行记录</h5>${logsHtml.join('')}`);
  const overlays = (a && a.overlays) || [];
  if (overlays.length) {
    sections.push(`<h5>叠加图 PNG（overlays/）</h5>${overlays.slice(0, 12).map((o) => `<a href="${esc(o.url)}" target="_blank" rel="noopener"><span>${esc(o.name)}</span><span class="size">↗</span></a>`).join('')}`);
  }
  menu.innerHTML = sections.join('');
}

async function refreshArtifacts() {
  if (!state.task || state.task.status !== 'succeeded') return;
  try {
    state.artifacts = await api(`/api/tasks/${state.currentId}/artifacts`);
    renderDownloadMenu();
  } catch { /* 忽略 */ }
}

// ---------------------------------------------------------------------------
// 列表 / 页图滚动位置保持：点选列表项触发重绘时不让滚动条回到顶部
// ---------------------------------------------------------------------------

/** 记录作用域内所有 [data-scroll-key] 容器的 scrollTop、<details> 展开状态与页面 window 滚动位置。 */
function scrollSnapshot(scopeSel) {
  const scope = typeof scopeSel === 'string' ? document.querySelector(scopeSel) : scopeSel;
  if (!scope) return null;
  const containers = {};
  scope.querySelectorAll('[data-scroll-key]').forEach((node) => {
    if (node.dataset.scrollKey) containers[node.dataset.scrollKey] = node.scrollTop;
  });
  const details = Array.from(scope.querySelectorAll('details')).map((d) => d.open);
  return { windowY: window.scrollY, containers, details };
}

/** 把快照应用到当前 DOM；opts.keys 可限定只恢复指定容器（其它容器按新内容复位）。 */
function applyScrollSnapshot(scopeSel, snap, opts = {}) {
  if (!snap) return;
  const scope = typeof scopeSel === 'string' ? document.querySelector(scopeSel) : scopeSel;
  if (!scope) return;
  if (opts.details !== false) {
    const dEls = scope.querySelectorAll('details');
    snap.details.forEach((open, i) => { if (dEls[i]) dEls[i].open = open; });
  }
  const allowed = Array.isArray(opts.keys) ? new Set(opts.keys) : null;
  for (const [key, top] of Object.entries(snap.containers)) {
    if (allowed && !allowed.has(key)) continue;
    const el = scope.querySelector(`[data-scroll-key="${CSS.escape(key)}"]`);
    if (el) el.scrollTop = top;
  }
  if (opts.window !== false) window.scrollTo(0, snap.windowY);
}

/** 重绘后立即及后续帧/图片加载完成时恢复滚动（页图高度在图片 decode 后才稳定）。 */
function restoreScrollSnapshot(scopeSel, snap, opts = {}) {
  if (!snap) return;
  applyScrollSnapshot(scopeSel, snap, opts);
  requestAnimationFrame(() => {
    applyScrollSnapshot(scopeSel, snap, opts);
    requestAnimationFrame(() => applyScrollSnapshot(scopeSel, snap, opts));
  });
  const img = document.querySelector(`${scopeSel} #page-img`);
  if (img && !img.complete) img.addEventListener('load', () => applyScrollSnapshot(scopeSel, snap, opts), { once: true });
}

/** 同步重绘并保持滚动位置（用于点选单元格/内容块等局部状态变化）。 */
function withScrollPreservedSync(scopeSel, fn, opts = {}) {
  const snap = scrollSnapshot(scopeSel);
  const out = fn();
  restoreScrollSnapshot(scopeSel, snap, opts);
  return out;
}

/** 异步重绘并保持滚动位置（用于人工复核决策等请求后重绘）。 */
async function withScrollPreserved(scopeSel, fn, opts = {}) {
  const snap = scrollSnapshot(scopeSel);
  const out = await fn();
  restoreScrollSnapshot(scopeSel, snap, opts);
  return out;
}

/** 保存当前标签页的滚动快照（在跳转到其它标签/任务前调用，返回时按上下文键恢复）。 */
function saveTabScrollFor(tab) {
  if (tab !== 'locate' && tab !== 'review') return;
  const snap = scrollSnapshot(`#tab-${tab}`);
  if (snap) state.tabScroll[tab] = { contextKey: tabScrollContext(tab), snap };
}

/** 标签页滚动快照的上下文键：任务/页码/显示方式/筛选变化时旧快照失效，按预期复位。 */
function tabScrollContext(tab) {
  if (tab === 'locate') {
    return [state.currentId, state.pageIdx, state.contentMode, state.tableFilter, state.showTables ? 1 : 0, state.showCells ? 1 : 0, state.showBlocks ? 1 : 0, state.zoom].join('|');
  }
  if (tab === 'review') {
    const r = state.review || {};
    return [state.currentId, r.generated_at || '', state.referenceId || '', state.fieldFilter, state.fieldSearch, state.cellFilter, state.cellTableFilter, state.cellSearch, state.reviewBucket, state.blockBucket, state.blockReviewFilter, state.blockReviewType, state.blockReviewSearch].join('|');
  }
  return '';
}

function switchTab(tab) {
  const prev = state.activeTab;
  if (prev && prev !== tab) saveTabScrollFor(prev);
  state.activeTab = tab;
  $$('#tabs .tab').forEach((el) => el.classList.toggle('active', el.dataset.tab === tab));
  ['locate', 'prompt', 'review', 'output'].forEach((name) => {
    const panel = $(`#tab-${name}`);
    if (panel) panel.classList.toggle('hidden', name !== tab);
  });
  renderActiveTab();
  // 返回“定位/复核”标签时恢复上次离开时的滚动位置（同任务同筛选上下文）；上下文变化则复位
  if (tab === 'locate' || tab === 'review') {
    const saved = state.tabScroll[tab];
    if (saved && saved.contextKey === tabScrollContext(tab)) restoreScrollSnapshot(`#tab-${tab}`, saved.snap);
    else state.tabScroll[tab] = null;
  }
}

function renderActiveTab() {
  if (!state.task || state.task.status !== 'succeeded') return;
  switch (state.activeTab) {
    case 'locate': renderLocate(); break;
    case 'prompt':
      if (state.promptFormTaskId !== state.currentId) renderPromptTab();
      else renderPromptResult();
      break;
    case 'review': renderReviewTab(); break;
    case 'output': renderOutputTab(); break;
    default: break;
  }
}

// ---------------------------------------------------------------------------
// ① 单元格定位
// ---------------------------------------------------------------------------
function statusMapForTask(taskId) {
  const map = {};
  const r = state.review;
  if (!r) return map;
  for (const bucket of ['cells', 'reference_cells']) {
    for (const c of (r[bucket] || [])) {
      if (c.task_id === taskId && c.cell_id) map[c.cell_id] = c.status;
    }
  }
  return map;
}

function currentTableKey() {
  if (state.tablePanelKey) return state.tablePanelKey;
  const view = state.view;
  if (!view || !view.tables.length) return null;
  const onPage = view.tables.filter((t) => t.page_idx === state.pageIdx);
  const t = onPage[0] || view.tables[0];
  return `${t.page_idx}:${t.table_index}`;
}

function renderLocate() {
  const panel = $('#tab-locate');
  const view = state.view;
  if (!view) {
    panel.innerHTML = `<div class="card"><div class="notice error">${esc(state.viewError || '尚未加载单元格视图')}</div></div>`;
    return;
  }
  const pages = view.pages || [];
  const pageMeta = pages.find((p) => p.page_idx === state.pageIdx) || pages[0];
  if (pageMeta && pageMeta.page_idx !== state.pageIdx) state.pageIdx = pageMeta.page_idx;
  const caps = view.capabilities || {};
  const cellSupported = view.cell_bbox !== false && caps.cell_bbox !== false;
  const confLevel = view.confidence_level || caps.confidence || 'none';
  const statusMap = state.colorByStatus ? statusMapForTask(state.currentId) : {};
  const blockStatusMap = state.colorByStatus ? blockStatusMapForTask(state.currentId) : {};
  const cellById = Object.fromEntries((view.cells || []).map((c) => [c.id, c]));
  const blocksView = state.blocksView || { blocks: [], stats: {} };
  const allBlocks = blocksView.blocks || [];
  const blockById = Object.fromEntries(allBlocks.map((b) => [b.block_id, b]));
  const selectedBlock = state.selectedBlockId ? blockById[state.selectedBlockId] : null;
  const selected = !selectedBlock && state.selectedCellId ? cellById[state.selectedCellId] : null;
  const cellsOnPage = (view.cells || []).filter((c) => c.page_idx === state.pageIdx && (state.tableFilter === 'all' || String(c.table_index) === String(state.tableFilter)));
  const tablesOnPage = (view.tables || []).filter((t) => t.page_idx === state.pageIdx && (state.tableFilter === 'all' || String(t.table_index) === String(state.tableFilter)));
  const blocksOnPage = allBlocks.filter((b) => b.page_idx === state.pageIdx);
  const stats = view.stats || {};
  const bstats = blocksView.stats || {};
  const mode = state.contentMode === 'cells' && !cellSupported ? 'all' : (state.contentMode || 'all');
  const showTables = mode !== 'blocks' && state.showTables;
  const showCells = cellSupported && mode !== 'blocks' && state.showCells;
  const showBlocks = mode !== 'cells' && state.showBlocks;

  // 工具栏
  const pageOptions = pages.map((p) => `<option value="${p.page_idx}" ${p.page_idx === state.pageIdx ? 'selected' : ''}>第 ${p.page_idx + 1} 页${p.has_transform ? '（已矫正）' : ''}${p.has_text_layer ? ' · 文本层 ' + p.text_layer_chars + ' 字' : ''}</option>`).join('');
  const tableFilterOptions = ['<option value="all">全部表格</option>'].concat((view.tables || []).map((t) => `<option value="${esc(String(t.table_index))}" ${String(t.table_index) === String(state.tableFilter) ? 'selected' : ''}>p${t.page_idx + 1} 表${esc(t.table_index)} · ${t.rows || '?'}×${t.cols || '?'}${t.has_cells ? '' : (t.format === 'plain_text' ? '（纯文本）' : '（仅HTML）')}</option>`)).join('');
  const modeOptions = (cellSupported
    ? [['all', '全部（表格单元格 + 内容块）'], ['cells', '仅表格单元格'], ['blocks', '仅非表格内容块']]
    : [['all', '全部（表格块区域 + 内容块）'], ['blocks', '仅非表格内容块']]
  ).map(([v, label]) => `<option value="${v}" ${mode === v ? 'selected' : ''}>${label}</option>`).join('');

  let pageHtml = '';
  if (pageMeta && pageMeta.image_url && pageMeta.render_kind !== 'none') {
    const pxw = pageMeta.px_w || 900; const pxh = pageMeta.px_h || 1270;
    const stageW = Math.round(pxw * state.zoom);
    const boxes = [];
    const polyShapes = [];
    const addPolygonShape = ({ obj, bb, cls, act, id, title, tag }) => {
      const pts = normalizePolygon(obj && obj.polygon);
      if (!pts) return false;
      if (bb) polyShapes.push(`<rect class="poly-bbox-rect" x="${Number(bb[0]).toFixed(5)}" y="${Number(bb[1]).toFixed(5)}" width="${(Number(bb[2]) - Number(bb[0])).toFixed(5)}" height="${(Number(bb[3]) - Number(bb[1])).toFixed(5)}" />`);
      polyShapes.push(`<polygon class="poly-shape ${cls}" points="${polygonPointsAttr(pts)}" data-act="${act}" data-id="${esc(id)}"><title>${esc(title)}</title></polygon>`);
      const tx = bb ? Number(bb[0]) : pts[0][0];
      const ty = bb ? Number(bb[1]) : pts[0][1];
      polyShapes.push(`<text class="poly-tag" x="${tx.toFixed(5)}" y="${ty.toFixed(5)}" dx="0.004" dy="0.014">${esc(tag)}</text>`);
      return true;
    };
    if (showTables) {
      tablesOnPage.forEach((t, i) => {
        const bb = t.source_bbox || t.bbox;
        if (!bb) return;
        boxes.push(`<div class="table-box" style="left:${bb[0] * 100}%;top:${bb[1] * 100}%;width:${(bb[2] - bb[0]) * 100}%;height:${(bb[3] - bb[1]) * 100}%"><span class="tb-label">表 ${esc(String(t.table_index))}</span></div>`);
      });
    }
    if (showBlocks) {
      blocksOnPage.forEach((b) => {
        const bb = b.source_bbox || b.bbox;
        const st = blockStatusMap[b.block_id] || '';
        const icon = st ? STATUS_META[st].icon + ' ' : '';
        const title = `${b.type_label || b.type} ${b.block_id} · ${shortText(b.text, 40)}${st ? ' · ' + STATUS_META[st].label : ''}`;
        const polyCls = `poly-block ${st ? 's-' + st : ''} ${state.selectedBlockId === b.block_id ? 'selected' : ''}`.replace(/\s+/g, ' ').trim();
        if (addPolygonShape({ obj: b, bb, cls: polyCls, act: 'select-block', id: b.block_id, title, tag: `${icon}${blockAbbr(b)} ${b.block_id}` })) return;
        if (!bb) return;
        const cls = `block-box ${st ? 's-' + st : ''} ${state.selectedBlockId === b.block_id ? 'selected' : ''}`;
        boxes.push(`<div class="${cls}" data-act="select-block" data-id="${esc(b.block_id)}" title="${esc(title)}" style="left:${bb[0] * 100}%;top:${bb[1] * 100}%;width:${(bb[2] - bb[0]) * 100}%;height:${(bb[3] - bb[1]) * 100}%"><span class="cb-label">${icon}${esc(blockAbbr(b))} ${esc(b.block_id)}</span></div>`);
      });
    }
    if (showCells) {
      cellsOnPage.forEach((c) => {
        const bb = c.source_bbox || c.bbox;
        const st = statusMap[c.id] || '';
        const icon = st ? STATUS_META[st].icon + ' ' : '';
        const title = `r${c.row}c${c.col} · ${shortText(c.text, 40)}${st ? ' · ' + STATUS_META[st].label : ''}`;
        const polyCls = `poly-cell ${st ? 's-' + st : ''} ${state.selectedCellId === c.id ? 'selected' : ''}`.replace(/\s+/g, ' ').trim();
        if (addPolygonShape({ obj: c, bb, cls: polyCls, act: 'select-cell', id: c.id, title, tag: `${icon}r${c.row}c${c.col}` })) return;
        if (!bb) return;
        const cls = `cell-box ${st ? 's-' + st : ''} ${state.selectedCellId === c.id ? 'selected' : ''}`;
        boxes.push(`<div class="${cls}" data-act="select-cell" data-id="${esc(c.id)}" title="${esc(title)}" style="left:${bb[0] * 100}%;top:${bb[1] * 100}%;width:${(bb[2] - bb[0]) * 100}%;height:${(bb[3] - bb[1]) * 100}%"><span class="cb-label">${icon}r${c.row}c${c.col}</span></div>`);
      });
    }
    const polyLayer = polyShapes.length ? `<svg class="poly-layer" viewBox="0 0 1 1" preserveAspectRatio="none" aria-label="IR 多边形叠加层">${polyShapes.join('')}</svg>` : '';
    pageHtml = `<div class="page-viewport" data-scroll-key="locate-page"><div class="page-stage" style="width:${stageW}px"><img id="page-img" src="${esc(pageMeta.image_url)}" alt="第 ${pageMeta.page_idx + 1} 页" draggable="false" style="width:${stageW}px;height:auto" /><div class="bbox-layer">${boxes.join('')}${polyLayer}</div></div></div>`;
  } else {
    pageHtml = `<div class="no-page-msg">该输入无法生成页图预览（仅 PDF / 图片支持页图叠加）；仍可在右侧浏览表格、单元格与内容块文本。</div>`;
  }

  // 汇总说明
  let sourceLine = '';
  if (view.source === 'middle_json') sourceLine = `单元格来源：<b>middle_json.extensions.mineru_table_cells</b>（basic TSR 或解析器产出）`;
  else if (view.source === 'sidecar') sourceLine = `单元格来源：<b>附加文件 ${esc((view.source_files || []).join('、'))}</b>（VLM 附加产出，字段语义同单元格块）`;
  else if (view.source === 'ocr_ir') sourceLine = `单元格来源：<b>output/ocr_ir.json（公共 IR table_cells）</b>`;
  else sourceLine = cellSupported ? '未找到单元格坐标' : '该后端不提供单元格级坐标（capabilities.cell_bbox=false）';
  const totalOnPage = cellSupported ? (view.cells || []).filter((c) => c.page_idx === state.pageIdx).length : 0;
  const summaryHtml = `<div class="cells-summary">
      ${backendChip(view)}
      <span class="chip tier">${esc(view.tier_actual || view.tier || '')}</span>
      ${view.backend_info && (view.backend_info.engine || view.backend_info.version) ? `<span class="chip" title="backend.engine / backend.version（来自 IR）">引擎 ${esc([view.backend_info.engine, view.backend_info.version].filter(Boolean).join(' '))}</span>` : ''}
      <span class="chip">parse_mode ${esc(view.parse_mode || '—')}</span>
      <span class="chip">单元格 ${cellSupported ? (stats.cell_count ?? 0) : '不支持'}</span>
      <span class="chip">表格 ${stats.table_count ?? 0}${cellSupported ? `（有坐标 ${stats.tables_with_cells ?? 0}）` : '（整表 HTML 只读）'}</span>
      <span class="chip">内容块 ${bstats.block_count ?? 0}</span>
      <span class="muted">${sourceLine}</span>
      <span class="muted">本页 ${cellSupported ? totalOnPage + ' 格 · ' : ''}${blocksOnPage.length} 块${cellSupported && cellsOnPage.length !== totalOnPage ? `（当前筛选 ${cellsOnPage.length} 格）` : ''}</span>
    </div>
    <div class="cap-line">${capabilityBadgesHtml(caps)}${confLevel === 'layout_only' ? '<span class="notice warn small" style="margin:0">置信度仅布局级弱信号（confidence=layout_only），不作为校准置信度，不参与绿/黄/红判定。</span>' : ''}</div>`;
  const noCellsNotice = !cellSupported
    ? `<div class="notice warn" style="margin-bottom:10px"><b>该后端不提供单元格级坐标</b>（capabilities.cell_bbox=false）：单元格叠加、单元格浏览器与单元格复核已停用；页面仅做块级定位（表格区域 + 非表格内容块），表格仅以整表 HTML 只读浏览。非表格/块级定位、块级复核、提示词结构化与输出下载继续可用。${allBlocks.length ? `本任务有 ${allBlocks.length} 个非表格内容块可定位。` : ''}</div>`
    : (!view.source
      ? `<div class="notice warn" style="margin-bottom:10px"><b>未识别到可定位的单元格</b>：${esc(view.reason || '本次解析没有单元格坐标')}${(view.warnings || []).length ? '<br>附加文件告警：' + esc(view.warnings.join('；')) : ''}${allBlocks.length ? `<br>本任务仍有 ${allBlocks.length} 个非表格内容块可在页图上定位（见下方内容块列表）。` : ''}${view.tables && view.tables.length ? `<br>右侧仍可浏览 ${view.tables.length} 张整表（HTML 栅格），但无法在页图上逐格定位。` : ''}</div>`
      : '');

  // 内容块 / 单元格详情
  let detailHtml = `<div class="cd-empty">点击页图上的<b>点虚线框（非表格内容块）</b>或<b>实线框（单元格）</b>，或点击右侧列表查看详情。</div>`;
  if (selectedBlock) {
    const st = blockStatusMap[selectedBlock.block_id];
    const reviewBlock = findReviewBlock(selectedBlock.block_id);
    const bb = selectedBlock.bbox; const sb = selectedBlock.source_bbox || bb;
    const img = selectedBlock.image_path ? `<img class="cd-image" src="/api/tasks/${state.currentId}/output/${esc(selectedBlock.image_path)}" alt="内容块图像" />` : '';
    detailHtml = `
      <div class="flex items-center gap-8 wrap" style="margin-bottom:6px">
        ${st ? badge(st) : '<span class="muted small">未复核（可在 ③ 复核页运行复核后按状态着色）</span>'}
        <span class="chip">${esc(selectedBlock.type_label || selectedBlock.type)}</span>
        <span class="muted small mono">${esc(selectedBlock.block_id)}</span>
      </div>
      <div class="cd-text">${esc(selectedBlock.text) || '<span class="muted">（无文本，图像/印章块）</span>'}</div>
      <dl class="cd-grid">
        <dt>类型</dt><dd>${esc(selectedBlock.type)}${selectedBlock.sub_type ? ' / ' + esc(selectedBlock.sub_type) : ''}（${esc(selectedBlock.type_label || '')}）</dd>
        <dt>页码</dt><dd>第 ${selectedBlock.page_idx + 1} 页（page_idx=${selectedBlock.page_idx}）</dd>
        ${selectedBlock.parent_table_index != null ? `<dt>所属表格</dt><dd>table_index=${esc(String(selectedBlock.parent_table_index))}（表题/表注子块）</dd>` : ''}
        <dt>bbox（布局）</dt><dd class="mono">${bb ? '[' + bb.map((v) => v.toFixed(4)).join(', ') + ']' : '无 bbox'}</dd>
        <dt>叠加坐标</dt><dd class="mono">${sb ? '[' + sb.map((v) => v.toFixed(4)).join(', ') + ']' + (bb && JSON.stringify(sb) !== JSON.stringify(bb) ? '（已按逆变换投影回原文页）' : '') : '无 bbox'}</dd>
        ${polygonDetailHtml(selectedBlock)}
        <dt>来源</dt><dd>${esc(selectedBlock.origin || 'middle_json')} · ${selectedBlock.origin === 'ocr_ir' ? 'output/ocr_ir.json' : 'output/document_blocks.json'}</dd>
        ${selectedBlock.confidence != null ? `<dt>${esc(confidenceLabel(selectedBlock, confLevel))}</dt><dd>${selectedBlock.confidence} <span class="muted small">（弱信号，不作为校准置信度）</span></dd>` : ''}
        ${selectedBlock.level != null ? `<dt>标题层级</dt><dd>level=${esc(String(selectedBlock.level))}</dd>` : ''}
        ${selectedBlock.image_path ? `<dt>图像路径</dt><dd class="mono">${esc(selectedBlock.image_path)}</dd>` : ''}
      </dl>
      ${img}
      ${reviewBlock ? `<div style="margin-top:8px"><div class="small muted">复核依据（来自最近一次复核）：</div>${reasonsList(reviewBlock.reasons)}</div>` : ''}
      <div class="action-row">
        <button class="btn tiny" data-act="copy-text" data-text="${esc(selectedBlock.text || '')}">复制文本</button>
        <button class="btn tiny" data-act="copy-text" data-text="${esc(selectedBlock.block_id)}">复制 block_id</button>
        <button class="btn tiny ghost" data-act="content-mode-set" data-mode="blocks">只看非表格块</button>
      </div>`;
  } else if (selected) {
    const st = statusMap[selected.id];
    const reviewCell = findReviewCell(selected.id);
    const html = selected.html || '';
    detailHtml = `
      <div class="flex items-center gap-8 wrap" style="margin-bottom:6px">
        ${st ? badge(st) : '<span class="muted small">未复核（可在 ③ 复核页运行复核后按状态着色）</span>'}
        <span class="muted small mono">${esc(selected.id)}</span>
      </div>
      <div class="cd-text">${esc(selected.text) || '<span class="muted">（空文本）</span>'}</div>
      <dl class="cd-grid">
        <dt>页码</dt><dd>第 ${selected.page_idx + 1} 页（page_idx=${selected.page_idx}）</dd>
        <dt>表格</dt><dd>table_index=${esc(String(selected.table_index))}</dd>
        <dt>行列 / 跨度</dt><dd>row=${selected.row}, col=${selected.col}, row_span=${selected.row_span || 1}, col_span=${selected.col_span || 1}</dd>
        <dt>bbox（布局）</dt><dd class="mono">[${(selected.bbox || []).map((v) => v.toFixed(4)).join(', ')}]</dd>
        <dt>叠加坐标</dt><dd class="mono">[${(selected.source_bbox || selected.bbox || []).map((v) => v.toFixed(4)).join(', ')}]${selected.source_bbox && JSON.stringify(selected.source_bbox) !== JSON.stringify(selected.bbox) ? '（已按逆变换投影回原文页）' : ''}</dd>
        ${polygonDetailHtml(selected)}
        <dt>来源</dt><dd>${esc(selected.origin || '')}</dd>
        ${selected.confidence != null ? `<dt>${esc(confidenceLabel(selected, confLevel))}</dt><dd>${selected.confidence} <span class="muted small">（弱证据，不作为校准置信度，不单独决定状态）</span></dd>` : ''}
        ${selected.signals ? `<dt>识别信号</dt><dd>${esc(signalsText(selected))} <span class="muted small">（原始、未校准，仅作弱证据）</span></dd>` : ''}
      </dl>
      ${html ? `<div class="small muted" style="margin-top:8px">HTML 片段：</div><div class="cd-html">${esc(html)}</div>` : ''}
      ${reviewCell ? `<div style="margin-top:8px"><div class="small muted">复核依据（来自最近一次复核）：</div>${reasonsList(reviewCell.reasons)}</div>` : ''}
      <div class="action-row">
        <button class="btn tiny" data-act="copy-text" data-text="${esc(selected.text || '')}">复制文本</button>
        <button class="btn tiny" data-act="copy-text" data-text="${esc(html)}">复制 HTML</button>
        ${selected.table_index != null ? `<button class="btn tiny ghost" data-act="filter-table" data-table="${esc(String(selected.table_index))}">只看该表</button>` : ''}
        ${state.tableFilter !== 'all' ? `<button class="btn tiny ghost" data-act="filter-table" data-table="all">显示全部表</button>` : ''}
      </div>`;
  }

  // 表格浏览器
  const tables = view.tables || [];
  const tkey = currentTableKey();
  const activeTable = tables.find((t) => `${t.page_idx}:${t.table_index}` === tkey) || null;
  let tableBrowserHtml = '';
  if (!tables.length) {
    tableBrowserHtml = '<div class="notice">本次解析结果中没有识别到表格。</div>';
  } else {
    const tableOptions = tables.map((t) => `<option value="${t.page_idx}:${esc(String(t.table_index))}" ${`${t.page_idx}:${t.table_index}` === tkey ? 'selected' : ''}>p${t.page_idx + 1} · 表${esc(String(t.table_index))} · ${t.rows || '?'}×${t.cols || '?'}${Number(t.rotation_deg) ? ` · 旋转${Number(t.rotation_deg)}°` : ''}${t.has_cells ? ` · ${t.cell_ids.length} 格` : (t.format === 'plain_text' ? ' · 纯文本' : ' · 整表HTML')}</option>`).join('');
    let gridHtml = '';
    if (activeTable) {
      const gridCells = activeTable.has_cells ? (activeTable.cells || []) : (activeTable.html_cells || []);
      const rowsN = activeTable.rows || activeTable.html_rows || 0;
      const colsN = activeTable.cols || activeTable.html_cols || 0;
      const cellIdByPos = {};
      if (activeTable.has_cells) {
        for (const c of (view.cells || [])) if (c.page_idx === activeTable.page_idx && String(c.table_index) === String(activeTable.table_index)) cellIdByPos[`${c.row}:${c.col}`] = c.id;
      }
      if (rowsN <= 0 || colsN <= 0) {
        // n_row/n_col 为 null 且 HTML 也无法解析：不渲染栅格，只读 HTML 源码
        gridHtml = `<div class="notice warn small" style="margin-top:6px">该表格行列数未知（n_row/n_col 为 null 或 HTML 无法解析），无法渲染只读栅格；仍可复制表格 HTML 或查看下方源码。</div>`;
      } else {
      const grid = Array.from({ length: rowsN }, () => Array(colsN).fill(null));
      for (const gc of gridCells) {
        const r = gc.row; const c = gc.col;
        if (r == null || c == null) continue;
        if (r < rowsN && c < colsN) grid[r][c] = gc;
        for (let dr = 0; dr < (gc.row_span || 1); dr += 1) for (let dc = 0; dc < (gc.col_span || 1); dc += 1) {
          if (dr === 0 && dc === 0) continue;
          if (r + dr < rowsN && c + dc < colsN) grid[r + dr][c + dc] = { __covered: true };
        }
      }
      let rowsHtml = '';
      for (let r = 0; r < rowsN; r += 1) {
        rowsHtml += '<tr>';
        for (let c = 0; c < colsN; c += 1) {
          const gc = grid[r][c];
          if (gc && gc.__covered) continue;
          if (!gc) { rowsHtml += '<td></td>'; continue; }
          const cellId = cellIdByPos[`${r}:${c}`];
          const st = cellId ? statusMap[cellId] : '';
          const classes = [`${cellId ? 'has-cell' : ''}`, st ? `s-${st}` : '', state.selectedCellId && cellId === state.selectedCellId ? 'cell-selected' : ''].filter(Boolean).join(' ');
          const spanAttrs = `${(gc.row_span || 1) > 1 ? ` rowspan="${gc.row_span}"` : ''}${(gc.col_span || 1) > 1 ? ` colspan="${gc.col_span}"` : ''}`;
          const stLabel = st ? `<span class="td-status">${STATUS_META[st].icon} ${STATUS_META[st].label}</span>` : (cellId ? '<span class="td-status muted">· 未复核</span>' : '');
          const clickAttr = cellId ? ` data-act="select-cell" data-id="${esc(cellId)}"` : '';
          rowsHtml += `<td class="${classes}"${spanAttrs}${clickAttr}>${stLabel}${esc(gc.text || '')}</td>`;
        }
        rowsHtml += '</tr>';
      }
      gridHtml = `<div class="table-grid-wrap" data-scroll-key="table-grid"><table class="table-grid">${rowsHtml}</table></div>`;
      }
    }
    const tsvBtn = activeTable ? `<button class="btn tiny" data-act="copy-table-tsv" data-key="${esc(tkey)}">复制表格 TSV</button><button class="btn tiny" data-act="copy-table-html" data-key="${esc(tkey)}">复制 HTML</button>` : '';
    const note = activeTable && (!activeTable.has_cells || !cellSupported)
      ? `<div class="notice small" style="margin-top:8px">${!cellSupported
        ? '该后端不提供单元格级坐标（capabilities.cell_bbox=false）：表格仅以整表 HTML 只读浏览（HTML 栅格文本，不可逐格定位/复核）；跨后端对比按块级/表格文本进行。'
        : (activeTable.format === 'plain_text' ? '该表格为纯文本栅格（flash/原生解析），无单元格坐标' : '该表格为整表 HTML（无单元格坐标）') + '，只读展示文本栅格；单元格坐标需 basic 档或附加 *table_cells*.json。'}</div>`
      : '';
    const htmlSource = activeTable && activeTable.html ? `<details class="fold" style="margin-top:6px"><summary>表格 HTML 源码（只读${activeTable.cells_source ? ' · ' + esc(activeTable.cells_source) : ''}）</summary><pre class="raw" style="max-height:28vh;white-space:pre-wrap">${esc(activeTable.html)}</pre></details>` : '';
    const htmlVl18 = activeTable && activeTable.html_vl18 ? `<details class="fold" style="margin-top:6px"><summary>1.8 原 VLM HTML 对照（html_vl18，只读）</summary><pre class="raw" style="max-height:28vh;white-space:pre-wrap">${esc(activeTable.html_vl18)}</pre></details>` : '';
    const rotDeg = activeTable && Number(activeTable.rotation_deg) ? Number(activeTable.rotation_deg) : 0;
    const rotChip = rotDeg ? `<span class="chip" title="表格单元格检测前方向分类 + 逆旋转映射回原页坐标">旋转矫正 ${rotDeg}°${activeTable.rotation_source ? '（' + esc(activeTable.rotation_source) + '）' : ''}</span>` : '';
    const contBits = [];
    if (activeTable && activeTable.continued_from) contBits.push(`续表自 ${activeTable.continued_from}（MinerU continues_prev 确定性标记）`);
    if (activeTable && activeTable.merged_across_pages) contBits.push('LLM 确认跨页单元格续接（merged_across_pages=true）');
    const contNotice = contBits.length ? `<div class="notice info small" style="margin-top:6px">${esc(contBits.join(' · '))}</div>` : '';
    tableBrowserHtml = `
      <div class="tb-toolbar"><select data-change="table-panel" style="max-width:100%">${tableOptions}</select>${rotChip}${tsvBtn}</div>
      ${gridHtml}${note}${contNotice}${htmlSource}${htmlVl18}`;
  }

  panel.innerHTML = `
    ${noCellsNotice}
    <div class="locate-grid">
      <div class="card page-panel">
        <div class="page-toolbar">
          <button class="btn tiny" data-act="prev-page" ${pages.length <= 1 ? 'disabled' : ''}>◀ 上一页</button>
          <select data-change="page-select">${pageOptions}</select>
          <button class="btn tiny" data-act="next-page" ${pages.length <= 1 ? 'disabled' : ''}>下一页 ▶</button>
          <span class="muted small">${pageMeta ? `第 ${pageMeta.page_idx + 1} / ${pages.length} 页${pageMeta.has_transform ? ' · 已矫正（框已投影回原页）' : ''}` : ''}</span>
          <span class="grow-spacer"></span>
          <label class="small muted">显示 <select data-change="content-mode">${modeOptions}</select></label>
          <label class="small muted">表格 <select data-change="table-filter">${tableFilterOptions}</select></label>
          <label class="checkbox"><input type="checkbox" data-change="toggle-tables" ${state.showTables ? 'checked' : ''} /> 表格框</label>
          ${cellSupported ? `<label class="checkbox"><input type="checkbox" data-change="toggle-cells" ${state.showCells ? 'checked' : ''} /> 单元格框</label>` : ''}
          <label class="checkbox"><input type="checkbox" data-change="toggle-blocks" ${state.showBlocks ? 'checked' : ''} /> 非表格块</label>
          <label class="checkbox"><input type="checkbox" data-change="toggle-status-color" ${state.colorByStatus ? 'checked' : ''} ${state.review ? '' : 'disabled title="先在 ③ 复核页运行复核"'} /> 按复核状态着色</label>
          <span class="zoom">缩放 <input type="range" min="40" max="220" step="10" value="${Math.round(state.zoom * 100)}" data-change="zoom" /> <span class="muted small">${Math.round(state.zoom * 100)}%</span></span>
          <button class="btn tiny soft-blue" data-act="open-overlay">保存叠加图 PNG</button>
        </div>
        <div style="margin-top:8px">${summaryHtml}</div>
        <div class="legend" style="margin:8px 0">
          <span><span class="box" style="border:2px solid #16a34a;background:#f0fdf4"></span>✓ 确定（绿）</span>
          <span><span class="box" style="border:2px dashed #d97706;background:#fffbeb"></span>! 待复核（黄，虚线）</span>
          <span><span class="box" style="border:3px solid #dc2626;background:#fef2f2"></span>✕ 冲突/无效（红）</span>
          <span><span class="box" style="border:2px solid #2563eb;background:#eff6ff"></span>未复核/默认（蓝）</span>
          <span><span class="box" style="border:2px dotted #7c3aed;background:#f5f3ff"></span>非表格内容块（点虚线，标类型+block_id）</span>
          <span><span class="box poly-legend"></span>多边形（IR polygon 实线为主；同时有 bbox 时细虚线为参考矩形；无 polygon 回退 bbox）</span>
          <span class="muted">· 实线框=表格单元格（r行c列）；点框/多边形查看详情</span>
        </div>
        ${pageHtml}
      </div>
      <div class="cell-side">
        <div class="card cell-detail"><div class="section-title"><h3>内容块 / 单元格详情</h3></div>${detailHtml}</div>
        <div class="card table-browser">
          <div class="section-title"><h3>表格浏览器</h3><span class="muted small">按表格/行列展示每个单元格块，可复制</span></div>
          ${tableBrowserHtml}
        </div>
        <div class="card block-browser">
          <div class="section-title"><h3>非表格内容块（列表）</h3><span class="muted small">按页/类型/状态筛选，点击定位；可复制</span></div>
          <div id="block-list-box">${blockListHtml()}</div>
        </div>
      </div>
    </div>`;
}

function blockStatusMapForTask(taskId) {
  const map = {};
  const r = state.review;
  if (!r) return map;
  for (const bucket of ['blocks', 'reference_blocks']) {
    for (const b of (r[bucket] || [])) {
      if (b.task_id === taskId && b.block_id) map[b.block_id] = b.status;
    }
  }
  return map;
}

function blockAbbr(b) {
  const map = { text: 'TXT', paragraph: 'TXT', doc_title: 'TITLE', title: 'TITLE', header: 'HDR', footer: 'FTR', page_number: 'PGN', list: 'LIST', code: 'CODE', image: 'IMG', seal: 'SEAL', chart: 'CHART', equation: 'EQ', interline_equation: 'EQ', table_caption: 'CAP', table_footnote: 'FNT', caption: 'CAP', footnote: 'FNT' };
  const key = b.sub_type === 'seal' ? 'seal' : String(b.type || '');
  return map[key] || key.slice(0, 4).toUpperCase() || 'BLK';
}

function filteredBlocksForList() {
  const bv = state.blocksView || {};
  const blocks = bv.blocks || [];
  const statusMap = state.colorByStatus ? blockStatusMapForTask(state.currentId) : {};
  const filtered = blocks.filter((b) => {
    if (state.blockPageFilter !== 'all' && String(b.page_idx) !== String(state.blockPageFilter)) return false;
    if (state.blockTypeFilter !== 'all') { const key = b.sub_type === 'seal' ? 'seal' : String(b.type); if (key !== state.blockTypeFilter) return false; }
    if (state.blockStatusFilter !== 'all') {
      const st = statusMap[b.block_id] || 'unreviewed';
      if (state.blockStatusFilter === 'unreviewed') { if (st !== 'unreviewed') return false; }
      else if (st !== state.blockStatusFilter) return false;
    }
    if (state.blockSearch && !`${b.text || ''} ${b.block_id || ''} ${b.type || ''} ${b.type_label || ''}`.toLowerCase().includes(state.blockSearch.toLowerCase())) return false;
    return true;
  });
  return { bv, blocks, statusMap, filtered };
}

function blockListHtml() {
  const bv = state.blocksView;
  if (!bv) return state.view ? '<div class="notice">尚未加载非表格内容块视图（仅支持带 middle_json 的任务）。</div>' : '';
  const { blocks, statusMap, filtered } = filteredBlocksForList();
  const stats = bv.stats || {};
  if (!blocks.length) return '<div class="notice">本任务未识别到非表格内容块（middle_json 中没有 text/title/header/page_number/list/image/seal/table_caption 等块；若整页被识别为表格，其内容在「表格浏览器」与单元格中）。</div>';
  const pages = [...new Set(blocks.map((b) => b.page_idx))].sort((a, b) => a - b);
  const types = Object.entries(stats.by_type || {});
  const rows = filtered.slice(0, 300).map((b) => {
    const st = statusMap[b.block_id];
    const hasB = !!(b.source_bbox || b.bbox);
    return `<tr class="${state.selectedBlockId === b.block_id ? 'row-selected' : ''}" data-act="select-block" data-id="${esc(b.block_id)}" style="cursor:pointer">
      <td>${st ? badge(st, true) : '<span class="muted small">未复核</span>'}</td>
      <td class="mono small nowrap">${esc(b.block_id)}<div class="muted">${esc(b.type_label || b.type)}${hasB ? '' : ' · 无bbox'}</div></td>
      <td class="field-value">${esc(shortText(b.text, 120)) || '<span class="muted">（无文本，图像/印章块）</span>'}</td>
      <td class="nowrap"><button class="btn tiny ghost" data-act="copy-text" data-text="${esc(b.text || '')}">复制</button></td>
    </tr>`;
  }).join('');
  const typeOpts = types.map(([k, n]) => `<option value="${esc(k)}" ${state.blockTypeFilter === k ? 'selected' : ''}>${esc((stats.by_type_label || {})[k] || k)}（${n}）</option>`).join('');
  const statusOpts = [['all', '全部状态'], ['green', '✓ 确定'], ['yellow', '! 待复核'], ['red', '✕ 冲突'], ['neutral', '· 空/图像块'], ['unreviewed', '未复核']].map(([k, l]) => `<option value="${k}" ${state.blockStatusFilter === k ? 'selected' : ''}>${l}</option>`).join('');
  return `
    <div class="filter-row">
      <span class="muted small">共 ${stats.block_count ?? blocks.length} 块（有文本 ${stats.text_blocks ?? '?'} · 图像/印章 ${stats.image_blocks ?? 0}${stats.table_child_blocks ? ' · 表题/表注 ' + stats.table_child_blocks : ''}${stats.without_bbox ? ' · 无 bbox ' + stats.without_bbox : ''}）· 来源：${bv.source === 'ocr_ir' ? 'output/ocr_ir.json → output/document_blocks.json' : 'middle_json → output/document_blocks.json'}</span>
    </div>
    <div class="filter-row">
      <select data-change="block-page-filter"><option value="all">全部页</option>${pages.map((p) => `<option value="${p}" ${String(state.blockPageFilter) === String(p) ? 'selected' : ''}>第 ${p + 1} 页</option>`).join('')}</select>
      <select data-change="block-type-filter"><option value="all">全部类型</option>${typeOpts}</select>
      <select data-change="block-status-filter">${statusOpts}</select>
      <input type="text" class="search" data-input="block-search" placeholder="搜索内容块文本/block_id…" value="${esc(state.blockSearch)}" />
      <button class="btn tiny" data-act="copy-visible-blocks">复制可见块</button>
      <span class="muted small">显示 ${filtered.length} / ${blocks.length}${filtered.length > 300 ? '（最多 300 行）' : ''}</span>
    </div>
    ${stats.without_bbox ? `<div class="notice warn small" style="margin-bottom:6px">有 ${stats.without_bbox} 个内容块缺少 bbox，无法在页图叠加定位，仅可在列表中浏览/复制。</div>` : ''}
    <div class="table-scroll" data-scroll-key="block-list" style="max-height:36vh"><table class="review-table"><thead><tr><th style="width:84px">状态</th><th style="width:128px">block_id / 类型</th><th>文本</th><th style="width:64px">复制</th></tr></thead><tbody>${rows || '<tr><td colspan="4"><div class="notice">没有符合筛选条件的内容块。</div></td></tr>'}</tbody></table></div>`;
}

function refreshBlockList() {
  const box = $('#block-list-box');
  if (box) box.innerHTML = blockListHtml();
}

function findReviewBlock(blockId) {
  const r = state.review;
  if (!r) return null;
  for (const bucket of ['blocks', 'reference_blocks']) {
    for (const b of (r[bucket] || [])) {
      if (b.task_id === state.currentId && b.block_id === blockId) return b;
    }
  }
  return null;
}

function selectBlock(blockId) {
  const bv = state.blocksView || {};
  const block = (bv.blocks || []).find((b) => b.block_id === blockId);
  const pageChanged = !!(block && block.page_idx != null && block.page_idx !== state.pageIdx);
  state.selectedBlockId = blockId; state.selectedCellId = null;
  if (block && block.page_idx != null && block.page_idx !== state.pageIdx) state.pageIdx = block.page_idx;
  if (state.contentMode === 'cells') state.contentMode = 'all';
  state.showBlocks = true;
  if (state.activeTab === 'locate') {
    if (pageChanged) {
      // 换页：页图/表格浏览器按新页复位，仅保持内容块列表自身滚动位置
      state.tabScroll.locate = null;
      withScrollPreservedSync('#tab-locate', () => renderLocate(), { keys: ['block-list'], window: true, details: false });
    } else {
      withScrollPreservedSync('#tab-locate', () => renderLocate());
    }
  }
}

function focusBlock(blockId, pageIdx) {
  if (!blockId) return;
  saveTabScrollFor(state.activeTab);
  state.selectedBlockId = blockId; state.selectedCellId = null;
  if (pageIdx != null) state.pageIdx = pageIdx;
  state.contentMode = 'all'; state.showBlocks = true;
  state.activeTab = 'locate';
  $$('#tabs .tab').forEach((el) => el.classList.toggle('active', el.dataset.tab === 'locate'));
  ['locate', 'prompt', 'review', 'output'].forEach((name) => { const p = $(`#tab-${name}`); if (p) p.classList.toggle('hidden', name !== 'locate'); });
  renderLocate();
  const img = $('#page-img');
  if (img && img.scrollIntoView) img.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

async function focusBlockInTask(taskId, blockId, pageIdx) {
  if (!taskId || taskId === state.currentId) { focusBlock(blockId, pageIdx); return; }
  if (!state.tasks.some((t) => t.id === taskId)) { toast('所属任务已不存在', 'warn'); return; }
  saveTabScrollFor(state.activeTab);
  state.pendingFocusBlock = { blockId, pageIdx };
  state.activeTab = 'locate';
  $$('#tabs .tab').forEach((el) => el.classList.toggle('active', el.dataset.tab === 'locate'));
  toast('正在切换到所属任务并定位内容块…', 'info', 1800);
  await selectTask(taskId);
}

function signalsText(cell) {
  const sg = cell.signals || {};
  const parts = [];
  if (sg.ocr_match_mean_score != null) parts.push(`OCR 锚点均分 ${sg.ocr_match_mean_score}（${sg.ocr_match_count ?? 0} token）`);
  if (sg.vlm_block_score != null) parts.push(`VLM 块分数 ${sg.vlm_block_score}`);
  if (cell.bbox_source) parts.push(`bbox 来源 ${cell.bbox_source}`);
  if (cell.text_anchored != null) parts.push(cell.text_anchored ? '有文本锚点' : '无文本锚点');
  return parts.join(' · ') || '（无附加信号）';
}

function findReviewCell(cellId) {
  const r = state.review;
  if (!r) return null;
  for (const bucket of ['cells', 'reference_cells']) {
    for (const c of (r[bucket] || [])) {
      if (c.task_id === state.currentId && c.cell_id === cellId) return c;
    }
  }
  return null;
}

function selectCell(cellId) {
  state.selectedCellId = cellId;
  state.selectedBlockId = null;
  if (state.contentMode === 'blocks') state.contentMode = 'all';
  if (state.activeTab === 'locate') withScrollPreservedSync('#tab-locate', () => renderLocate());
}

function focusCell(cellId, pageIdx, tableIndex) {
  if (!cellId) return;
  saveTabScrollFor(state.activeTab);
  state.selectedCellId = cellId; state.selectedBlockId = null;
  if (pageIdx != null) state.pageIdx = pageIdx;
  if (state.contentMode === 'blocks') state.contentMode = 'all';
  state.showCells = true;
  state.tableFilter = 'all';
  state.tablePanelKey = tableIndex != null ? `${pageIdx}:${tableIndex}` : null;
  state.activeTab = 'locate';
  $$('#tabs .tab').forEach((el) => el.classList.toggle('active', el.dataset.tab === 'locate'));
  ['locate', 'prompt', 'review', 'output'].forEach((name) => { const p = $(`#tab-${name}`); if (p) p.classList.toggle('hidden', name !== 'locate'); });
  renderLocate();
  // 定位后滚动到页图
  const img = $('#page-img');
  if (img && img.scrollIntoView) img.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

// ---------------------------------------------------------------------------
// ② 提示词结构化
// ---------------------------------------------------------------------------
function renderPromptTab() {
  const panel = $('#tab-prompt');
  state.promptFormTaskId = state.currentId;
  const f = state.promptForm;
  const llm = f.llm;
  panel.innerHTML = `
    <div class="prompt-grid">
      <div class="card" id="prompt-form-card">
        <div class="section-title"><h3>提示词与目标结构</h3><span class="muted small">识别结果 → 自定义结构 JSON</span></div>
        <div class="segmented" id="prompt-mode-seg">
          <button data-act="prompt-mode" data-mode="offline" class="${f.mode === 'offline' ? 'active' : ''}">离线模板映射（无 LLM）</button>
          <button data-act="prompt-mode" data-mode="llm" class="${f.mode === 'llm' ? 'active' : ''}">LLM 结构化（OpenAI 兼容）</button>
        </div>
        <div id="prompt-mode-desc" class="notice info small" style="margin-top:8px"></div>
        <div class="preset-row">
          <span class="muted small" style="align-self:center">预设：</span>
          <button class="btn tiny soft-blue" data-act="preset" data-preset="invoice">发票通用</button>
          <button class="btn tiny soft-blue" data-act="preset" data-preset="invoice_blocks">发票（文本块字段）</button>
          <button class="btn tiny soft-blue" data-act="preset" data-preset="waybill">提运单</button>
          <button class="btn tiny ghost" data-act="preset" data-preset="clear">清空</button>
        </div>
        <div class="field-block">
          <div class="fb-label">提示词（任务指令）<span class="muted">LLM 模式必填；离线模式仅随运行记录保存</span></div>
          <textarea id="pf-prompt" rows="3" data-input="pf" data-field="prompt" placeholder="例如：提取发票号码、开票日期、购买方、销售方、金额、税额、价税合计和明细行，输出 JSON；找不到的字段填 null。">${esc(f.prompt)}</textarea>
        </div>
        <div class="field-block">
          <div class="fb-label">目标结构示例（JSON）<span class="muted">示例值只示意字段结构与类型</span></div>
          <textarea id="pf-example" class="mono" rows="8" data-input="pf" data-field="example" placeholder='{"invoice_number": "发票号码", "invoice_date": "开票日期", "total": 0, "line_items": [{"name": "", "amount": 0}]}'>${esc(f.example)}</textarea>
        </div>
        <div class="field-block">
          <div class="fb-label">JSON Schema（可选，优先级高于示例）<span class="muted">支持常用子集：type/properties/required/items/enum/pattern 等</span></div>
          <textarea id="pf-schema" class="mono" rows="4" data-input="pf" data-field="schema" placeholder='{"type":"object","properties":{"invoice_number":{"type":"string"}},"required":["invoice_number"]}'>${esc(f.schema)}</textarea>
        </div>
        <div class="field-block" id="pf-offline-block">
          <div class="fb-label">离线模板（JSON，字符串值为表达式）<span class="muted">留空则按示例自动生成</span></div>
          <textarea id="pf-template" class="mono" rows="9" data-input="pf" data-field="template" placeholder='{"invoice_number": "{{field:invoice_number}}", "invoice_date": "{{field:invoice_date}}", "line_items": "{{table_rows}}"}'>${esc(f.template)}</textarea>
          <div class="inline-options">
            <button class="btn tiny soft-blue" data-act="gen-template">按示例生成离线模板</button>
            <span class="muted small">表达式：<code>{{label:标签|value:正则}}</code> · <code>{{regex:正则|group:1}}</code> · <code>{{block:p0-b1|value:正则}}</code> · <code>{{table_rows|table:9}}</code> · <code>{{field:规范字段}}</code> · <code>{{none}}</code>；可用 <code>|source:block</code> 只查非表格内容块、<code>|types:text,doc_title,seal</code> 限定块类型</span>
          </div>
          <div class="inline-options">
            <label class="small muted">规则档案 <select id="pf-profile" data-change="pf-profile" style="width:auto;padding:3px 6px;font-size:12px">${profileOptions()}</select></label>
            <span class="muted small">（离线模板按档案匹配 <code>{{field:..}}</code>；同时用于复核规则选择）</span>
          </div>
        </div>
        <div class="field-block" id="pf-llm-block">
          <div class="fb-label">LLM 配置 <span class="muted">API Key 仅本次请求内存使用，不落盘、不写日志、不回显</span></div>
          <div class="form-grid" style="margin:4px 0">
            <label class="field">base_url<input id="pf-base-url" class="mono" data-input="pf-llm" data-field="base_url" value="${esc(llm.base_url)}" placeholder="http://127.0.0.1:11434/v1 或 https://api.openai.com/v1" /></label>
            <label class="field">模型 model<input id="pf-model" class="mono" data-input="pf-llm" data-field="model" value="${esc(llm.model)}" placeholder="如 qwen2.5:14b / gpt-4o-mini" /></label>
            <label class="field">API Key（可选）<input id="pf-api-key" type="password" data-input="pf-llm" data-field="api_key" value="${esc(llm.api_key)}" placeholder="留空则用环境变量 OPENAI_API_KEY" autocomplete="off" /></label>
            <label class="field">超时（秒）<input id="pf-timeout" type="number" min="5" max="600" data-input="pf-llm" data-field="timeout_s" value="${esc(String(llm.timeout_s))}" /></label>
            <label class="field">失败重试次数（JSON/Schema）<input id="pf-attempts" type="number" min="1" max="4" data-input="pf" data-field="maxAttempts" value="${esc(String(f.maxAttempts))}" /></label>
          </div>
          <div class="inline-options">
            <button class="btn tiny soft-blue" data-act="test-llm">测试连接</button>
            <span id="pf-llm-test" class="muted small"></span>
          </div>
        </div>
        <details class="fold">
          <summary>上下文裁剪选项（控制 token 量）</summary>
          <div class="inline-options">
            <label class="small muted">字符预算 <input type="number" min="1500" max="60000" step="500" data-input="pf-ctx" data-field="max_chars" value="${esc(String(f.context.max_chars))}" /> <span class="muted">（约 ${Math.round(f.context.max_chars / 2.2)} tokens 估算）</span></label>
            <label class="checkbox"><input type="checkbox" data-input="pf-ctx" data-field="include_blocks" ${f.context.include_blocks !== false ? 'checked' : ''} /> 包含非表格内容块（block_id/类型/页/文本）</label>
            <label class="checkbox"><input type="checkbox" data-input="pf-ctx" data-field="include_cells" ${f.context.include_cells ? 'checked' : ''} /> 包含单元格行列文本</label>
            <label class="checkbox"><input type="checkbox" data-input="pf-ctx" data-field="include_table_html" ${f.context.include_table_html ? 'checked' : ''} /> 包含表格 HTML</label>
            <label class="checkbox"><input type="checkbox" data-input="pf-ctx" data-field="include_markdown" ${f.context.include_markdown ? 'checked' : ''} /> 包含 Markdown</label>
          </div>
        </details>
        <div class="action-row">
          <button class="btn primary" id="btn-run-prompt" data-act="run-prompt">生成结构化 JSON</button>
          <span id="pf-run-hint" class="muted small"></span>
        </div>
        <div id="pf-result-status" class="run-status"></div>
      </div>
      <div class="card result-card" id="prompt-result-card"></div>
    </div>`;
  updatePromptModeUI();
  renderPromptResult();
}

function profileOptions() {
  const profiles = (state.rulesDefault && state.rulesDefault.profiles) || {};
  const opts = ['<option value="auto">自动（按文本关键词识别）</option>'].concat(Object.entries(profiles).map(([key, p]) => `<option value="${esc(key)}">${esc(p.label || key)}（${esc(key)}）</option>`));
  return opts.map((o) => o.replace('<option value="' + esc(state.promptForm.profile) + '"', '<option selected value="' + esc(state.promptForm.profile) + '"')).join('');
}

function updatePromptModeUI() {
  const f = state.promptForm;
  const desc = $('#prompt-mode-desc');
  if (desc) {
    desc.innerHTML = f.mode === 'offline'
      ? '<b>离线模板映射</b>：不调用 LLM，按标签/正则/内容块/表格规则确定性取值，每个值直接来自识别文本并带单元格 cell_id 或非表格内容块 block_id 来源（可用 <code>|source:block</code>、<code>{{block:p0-b1}}</code> 指定只从非表格内容块取值）。适合版式固定的发票/运单；字段对不上时输出 null 并列出未解析项。'
      : '<b>LLM 结构化</b>：把裁剪后的识别结果（非表格内容块 block_id/类型/页/文本 → 单元格 → 表格 HTML → Markdown）与提示词/目标结构一起发给 OpenAI 兼容 /chat/completions，要求只输出 JSON 并附原文引用与 block_id；程序再核验引用与接地。<b>与离线模式的区别</b>：LLM 能理解语义、处理自由版式与归纳，但结果不确定且需要外部/本地模型服务。';
  }
  const off = $('#pf-offline-block'); const llmBlock = $('#pf-llm-block');
  if (off) off.style.display = f.mode === 'offline' ? '' : 'none';
  if (llmBlock) llmBlock.style.display = f.mode === 'llm' ? '' : 'none';
  const btn = $('#btn-run-prompt');
  if (btn) btn.textContent = f.mode === 'offline' ? '离线生成结构化 JSON' : 'LLM 生成结构化 JSON';
  const hint = $('#pf-run-hint');
  if (hint) hint.textContent = f.mode === 'offline' ? '不消耗 LLM；按当前模板/示例生成，未匹配字段为 null' : `将发送裁剪后的识别结果到 ${state.promptForm.llm.base_url || '（未配置 base_url）'}，模型 ${state.promptForm.llm.model || '（未指定）'}`;
}

function renderPromptResult() {
  const card = $('#prompt-result-card');
  if (!card) return;
  const rec = state.promptResult;
  const st = state.structured || { present: false, runs: [] };
  const runs = st.runs || [];
  const editorText = state.promptEditorText != null ? state.promptEditorText : (st.present ? pretty(st.data) : '');
  const data = rec && rec.data != null ? rec.data : (st.present ? st.data : null);
  const meta = st.meta || {};
  const modeLabel = (m) => m === 'llm' ? 'LLM 模式' : m === 'offline' ? '离线模板模式' : '未生成';
  let head = '';
  if (rec) {
    head = `<span class="badge ${rec.mode === 'llm' ? 'neutral' : 'green'} small"><span class="ic">${rec.mode === 'llm' ? 'AI' : 'ƒ'}</span>${esc(modeLabel(rec.mode))}</span>
      ${okBadge(rec.ok)}
      ${rec.llm && rec.llm.model ? `<span class="chip">模型 ${esc(rec.llm.model)}</span>` : ''}
      ${rec.elapsed_ms != null ? `<span class="chip">${fmtMs(rec.elapsed_ms)}</span>` : ''}
      ${rec.validation && rec.validation.schema_used ? (rec.validation.ok ? '<span class="chip succeeded">Schema ✓</span>' : '<span class="chip failed">Schema ✕</span>') : '<span class="chip">未做 Schema 校验</span>'}
      <span class="muted small mono">${esc(rec.run_id || '')}</span>`;
  } else if (st.present) {
    head = `<span class="badge green small"><span class="ic">✓</span>已有结构化结果</span><span class="chip">${esc(modeLabel(meta.mode))}</span>${meta.model ? `<span class="chip">模型 ${esc(meta.model)}</span>` : ''}<span class="muted small">来 history / structured.json${meta.edited_at ? ' · 已于 ' + esc(fmtTime(meta.edited_at)) + ' 页面编辑' : ''}</span>`;
  } else {
    head = '<span class="muted">尚未生成结构化 JSON</span>';
  }

  let errorHtml = '';
  if (rec && rec.error) {
    const isLlmCfg = rec.error.code === 'llm_not_configured';
    errorHtml = `<div class="notice error" style="margin-top:8px"><b>生成失败（${esc(rec.error.code || 'error')}）</b>：${esc(rec.error.message)}
      ${isLlmCfg ? '<br>可改用“离线模板映射”模式，或在上方填写 base_url / 模型（或配置环境变量 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL）。' : ''}
      <br>APIs：已有 <button class="btn tiny ghost" data-act="prompt-mode" data-mode="offline">切到离线模板模式</button></div>`;
  }
  if (state.promptError) errorHtml += `<div class="notice error" style="margin-top:8px">${esc(state.promptError)}</div>`;

  let validationHtml = '';
  if (rec && rec.validation && rec.validation.schema_used && !(rec.validation.ok)) {
    validationHtml = `<div class="notice error" style="margin-top:8px"><b>JSON Schema 校验未通过</b>（${esc(rec.validation.schema_source)}）：<ul class="validation-list">${(rec.validation.errors || []).slice(0, 12).map((e) => `<li><code>${esc(e.path)}</code>：${esc(e.message)}</li>`).join('')}</ul></div>`;
  }
  let unresolvedHtml = '';
  if (rec && rec.unresolved && rec.unresolved.length) {
    unresolvedHtml = `<details class="fold" open><summary>未解析的模板项（${rec.unresolved.length}）— 输出为 null，可修改模板/标签后重跑</summary><ul class="validation-list" style="color:var(--amber)">${rec.unresolved.map((u) => `<li>${esc(u)}</li>`).join('')}</ul></details>`;
  }
  let notesHtml = '';
  if (rec && rec.notes && rec.notes.length) {
    notesHtml = `<details class="fold"><summary>生成说明（${rec.notes.length}）</summary><ul class="plan-list small">${rec.notes.map((n) => `<li>${esc(n)}</li>`).join('')}</ul></details>`;
  }
  let evidenceHtml = '';
  if (rec && (rec.evidence_checks || []).length) {
    const rows = rec.evidence_checks.slice(0, 80).map((c) => {
      const blockNote = c.block_id ? `<div class="small">block_id ${esc(c.block_id)}：${c.block_exists === false ? '<span style="color:var(--red)">不存在</span>' : '<span style="color:var(--green)">已存在</span>'}</div>` : '';
      const locChips = (c.matches || []).map((m) => `<span class="loc-chip" data-act="loc-jump" data-page="${m.page_idx}" data-origin="${esc(m.origin || '')}" data-cell="${esc(m.cell_id || '')}" data-block="${esc(m.block_id || '')}" ${m.row != null ? `data-row="${m.row}" data-col="${m.col}"` : ''} ${m.table_index != null ? `data-table="${esc(String(m.table_index))}"` : ''}>${esc(locLabel(m))}</span>`).join('');
      return `<tr><td class="mono">${esc(c.path || '')}</td><td>${esc(shortText(c.quote, 80))}</td><td>${c.verified ? '<span class="badge green small"><span class="ic">✓</span>已核验</span>' : '<span class="badge red small"><span class="ic">✕</span>未核验</span>'}${blockNote}</td><td>${locChips}</td></tr>`;
    }).join('');
    evidenceHtml = `<details class="fold" open><summary>来源引用核验（${rec.evidence_checks.length} 条，已核验 ${rec.evidence_checks.filter((c) => c.verified).length} 条）— 引用可指向表格单元格或非表格内容块（block_id）</summary><table class="evidence-table"><thead><tr><th>字段路径</th><th>引用 quote / block_id</th><th>核验</th><th>定位</th></tr></thead><tbody>${rows}</tbody></table></details>`;
  }
  let planHtml = '';
  if (rec && rec.plan) planHtml += renderPlanCard(rec.plan, rec.steps, '本次生成方案（提示词模式）');
  if (rec && rec.raw_response) planHtml += `<details class="fold"><summary>LLM 原始响应（${esc(rec.raw_response.length)} 字符）</summary><pre class="raw">${esc(rec.raw_response.slice(0, 4000))}</pre></details>`;
  if (rec && rec.context) planHtml += `<details class="fold"><summary>上下文裁剪明细（共 ${esc(String(rec.context.total_chars ?? ''))} 字符 / 约 ${esc(String(rec.context.tokens_estimate ?? ''))} tokens）</summary><ul class="plan-list small">${(rec.context.sections || []).map((s) => `<li>${esc(s.name)}：${s.chars} 字符${s.included ? (s.truncated ? ' · 已截断' : ' · 完整') : ' · 未包含（' + esc(s.reason || '预算不足') + '）'}</li>`).join('')}</ul>${rec.context_text_preview ? `<pre class="raw" style="max-height:240px">${esc(rec.context_text_preview)}</pre>` : ''}</details>`;

  const historyHtml = runs.length ? `<details class="fold" open><summary>历史运行（${runs.length}）— 改提示词可重跑，无需重新解析</summary><div class="history-list">${runs.map((r) => `<div class="history-item ${r.is_current ? 'current' : ''}" data-act="load-run" data-run="${esc(r.run_id)}"><span class="badge ${r.mode === 'llm' ? 'neutral' : 'green'} small"><span class="ic">${r.mode === 'llm' ? 'AI' : 'ƒ'}</span></span>${okBadge(r.ok)}<span class="grow">${esc(fmtTime(r.created_at))} · ${esc(r.model || '')} ${esc(r.prompt_preview || '')}</span><span class="muted small">${fmtMs(r.elapsed_ms)}</span><button class="btn tiny ghost" data-act="rerun-from-run" data-run="${esc(r.run_id)}">套用并重跑</button></div>`).join('')}</div></details>` : '';

  const hasData = data != null;
  card.innerHTML = `
    <div class="result-head">
      <div class="rh-title"><h3>结构化 JSON 结果</h3>${head}</div>
      <div class="flex gap-6 wrap">
        <button class="btn tiny" data-act="format-json">格式化</button>
        <button class="btn tiny" data-act="copy-json">复制</button>
        <button class="btn tiny soft-blue" data-act="save-structured" ${hasData ? '' : 'disabled'}>保存编辑</button>
        <a class="btn tiny primary ${hasData && (st.present || rec) ? '' : 'disabled'}" href="/api/tasks/${state.currentId}/files/structured" ${hasData && (st.present || rec) ? '' : 'onclick="return false"'}>下载 _structured.json</a>
        <a class="btn tiny" href="/api/tasks/${state.currentId}/files/structured_final" title="最终确认版：data + 每个字段来源（block_id/bbox/cell_id/quote）+ 人工记录">下载最终确认版</a>
      </div>
    </div>
    ${errorHtml}${validationHtml}
    <textarea id="prompt-editor" class="result-editor" spellcheck="false" data-input="prompt-editor" placeholder="生成的结构化 JSON 会显示在这里；可编辑后点“保存编辑”${st.present ? '' : ''}">${esc(editorText)}</textarea>
    <div class="flex gap-8 wrap" style="margin-top:6px">
      <span class="muted small">结构化 JSON 用于 ③ 复核页的字段复核；页面编辑后保存会重新生成 <code>structured.json</code>，并在确认/修改时导出 <code>structured_final.json</code>（含 <code>data</code> 与每字段来源 <code>sources</code>：block_id/bbox/cell_id/quote）。</span>
    </div>
    ${unresolvedHtml}${notesHtml}${evidenceHtml}${planHtml}
    ${historyHtml}
  `;
  updatePromptRunStatus();
}

function locLabel(m) {
  const parts = [];
  if (m.page_idx != null) parts.push(`p${m.page_idx}`);
  if (m.block_id) { parts.push(m.block_id); if (m.block_type) parts.push(String(m.block_type)); return parts.join('·'); }
  if (m.table_index != null && m.origin !== 'markdown' && m.origin !== 'block') parts.push(`表${m.table_index}`);
  if (m.row != null && m.col != null) parts.push(`r${m.row}c${m.col}`);
  if (m.origin === 'markdown') parts.push('MD');
  if (m.origin === 'pdf_text_layer') parts.push('文本层');
  if (m.origin === 'block') parts.push('内容块');
  return parts.join('·') || '原文';
}

function renderPlanCard(plan, steps, title) {
  if (!plan) return '';
  const rec = { plan, steps };
  return `<details class="fold" open><summary>${esc(title || '执行方案')}</summary>${planBodyHtml(rec)}</details>`;
}

function planBodyHtml({ plan, steps }) {
  if (!plan) return '';
  const sections = [];
  if (plan.summary) sections.push(`<div class="notice info small" style="white-space:pre-wrap">${esc(plan.summary)}</div>`);
  if (plan.mode) {
    const bits = [`模式 <b>${plan.mode === 'llm' ? 'LLM（OpenAI 兼容）' : '离线模板（确定性）'}</b>`];
    if (plan.llm) bits.push(`模型 <code>${esc(plan.llm.model || '—')}</code> @ <code>${esc(plan.llm.base_url || '—')}</code>`);
    if (plan.context) bits.push(`上下文预算 ${plan.context.budget_chars} 字符 / 实际 ${plan.context.total_chars} 字符（约 ${plan.context.tokens_estimate} tokens）${plan.context.truncated ? '，已截断' : ''}`);
    sections.push(`<div class="small" style="margin-top:4px">${bits.join(' · ')}</div>`);
  }
  if (plan.steps_plan && plan.steps_plan.length) sections.push(`<div class="plan-section"><h4>计划步骤</h4><ol class="plan-list small">${plan.steps_plan.map((s) => `<li>${esc(typeof s === 'string' ? s : s.step)}${s.expected ? ` <span class="muted">— ${esc(s.expected)}</span>` : ''}</li>`).join('')}</ol></div>`);
  if (plan.sources && plan.sources.length) sections.push(`<div class="plan-section"><h4>交叉校验来源</h4><ul class="plan-list small">${plan.sources.map((s) => `<li>${esc(s)}</li>`).join('')}</ul></div>`);
  if (plan.rules_profile) sections.push(`<div class="small muted">规则档案：${esc(plan.rules_profile)}（${esc(plan.rules_profile_label || '')}）</div>`);
  if (plan.deviations && plan.deviations.length) sections.push(`<div class="notice warn small" style="margin-top:6px"><b>偏差/说明：</b><ul class="dev-list">${plan.deviations.map((d) => `<li>${esc(d)}</li>`).join('')}</ul></div>`);
  if (plan.actual) sections.push(`<details class="fold"><summary>实际执行摘要</summary><pre class="raw" style="max-height:180px">${esc(pretty(plan.actual))}</pre></details>`);
  if (steps && steps.length) sections.push(`<div class="plan-section"><h4>实际步骤与耗时</h4><ul class="steps-list">${steps.map((s) => `<li><span>${esc(s.step || '')}</span><span class="muted grow">${esc(s.detail || '')}</span><span class="ms">${fmtMs(s.ms)}</span></li>`).join('')}</ul></div>`);
  if (plan.logic && plan.logic.length) sections.push(plan.logic.map((raw) => { const sec = typeof raw === 'string' ? { title: '判定逻辑', items: [raw] } : raw; return `<div class="plan-section"><h4>${esc(sec.title)}</h4><ul class="plan-list small">${(sec.items || []).map((it) => `<li>${esc(it)}</li>`).join('')}</ul></div>`; }).join(''));
  return sections.join('');
}

function updatePromptRunStatus() {
  const el = $('#pf-result-status');
  if (!el) return;
  if (state.promptRunning) {
    el.innerHTML = `<div class="notice info"><span class="spinner"></span>${state.promptForm.mode === 'llm' ? '正在调用 LLM 生成结构化 JSON…（超时 ' + esc(String(state.promptForm.llm.timeout_s || 90)) + ' 秒）' : '正在按离线模板提取…'}</div>`;
  } else if (state.promptError) {
    el.innerHTML = `<div class="notice error">${esc(state.promptError)}</div>`;
  } else {
    el.innerHTML = '';
  }
  const btn = $('#btn-run-prompt');
  if (btn) btn.disabled = state.promptRunning;
}

function readPromptForm() {
  const f = state.promptForm;
  // 从 DOM 同步（防止某些输入未被 input 事件捕获）
  const map = [['#pf-prompt', 'prompt'], ['#pf-example', 'example'], ['#pf-schema', 'schema'], ['#pf-template', 'template']];
  for (const [sel, key] of map) { const el = $(sel); if (el) f[key] = el.value; }
  const llmMap = [['#pf-base-url', 'base_url'], ['#pf-model', 'model'], ['#pf-api-key', 'api_key'], ['#pf-timeout', 'timeout_s']];
  for (const [sel, key] of llmMap) { const el = $(sel); if (el) f.llm[key] = el.value; }
  const attempts = $('#pf-attempts'); if (attempts) f.maxAttempts = Number(attempts.value) || 2;
  return f;
}

async function runPrompt() {
  if (state.promptRunning) return;
  const f = readPromptForm();
  if (!f.example.trim() && !f.schema.trim() && !f.template.trim()) {
    toast('请至少填写目标结构示例、JSON Schema 或离线模板之一', 'warn');
    return;
  }
  if (f.example.trim()) { try { JSON.parse(f.example); } catch (e) { toast('目标结构示例不是合法 JSON：' + e.message, 'error'); return; } }
  if (f.schema.trim()) { try { const s = JSON.parse(f.schema); if (typeof s !== 'object' || Array.isArray(s) || s === null) throw new Error('必须是 JSON 对象'); } catch (e) { toast('JSON Schema 不合法：' + e.message, 'error'); return; } }
  if (f.mode === 'offline' && f.template.trim()) { try { JSON.parse(f.template); } catch (e) { toast('离线模板不是合法 JSON：' + e.message, 'error'); return; } }
  if (f.mode === 'llm' && !f.prompt.trim()) { toast('LLM 模式请填写提示词（任务指令）', 'warn'); return; }
  state.promptRunning = true; state.promptError = null; updatePromptRunStatus();
  updatePromptModeUI();
  const body = {
    mode: f.mode,
    prompt: f.prompt,
    example_text: f.example,
    schema_text: f.schema,
    template_text: f.mode === 'offline' ? f.template : '',
    template_notes: f.templateNotes || [],
    profile: f.profile,
    context: f.context,
    llm: { base_url: f.llm.base_url, model: f.llm.model, api_key: f.llm.api_key, timeout_s: Number(f.llm.timeout_s) || 90 },
    max_attempts: Number(f.maxAttempts) || 2,
    save: true,
  };
  try {
    const rec = await api(`/api/tasks/${state.currentId}/prompt`, { method: 'POST', body });
    state.promptResult = rec;
    if (rec.template && rec.template_source === 'auto_from_target' && !f.template.trim()) {
      const text = pretty(rec.template);
      f.template = text; f.templateNotes = rec.notes || [];
      const ta = $('#pf-template'); if (ta) ta.value = text;
    }
    if (rec.mode === 'offline' && rec.profile) {
      f.profile = rec.profile;
      const sel = $('#pf-profile'); if (sel) sel.value = rec.profile;
    }
    if (rec.data != null) { state.promptEditorText = pretty(rec.data); state.promptEditorDirty = false; }
    await refreshStructuredAndRuns();
    await refreshArtifacts();
    renderPromptResult();
    if (rec.ok) {
      toast(rec.mode === 'offline' ? '离线模板已生成结构化 JSON（带单元格来源）' : 'LLM 结构化 JSON 已生成');
    } else {
      toast('生成未完全成功：' + (rec.error && rec.error.message ? rec.error.message : '请查看结果区'), 'error', 6000);
    }
  } catch (err) {
    state.promptError = err.message;
    toast(err.message, 'error');
  } finally {
    state.promptRunning = false;
    updatePromptRunStatus();
  }
}

function prefillPromptFormFromRun(rec, meta) {
  const f = state.promptForm;
  const r = rec || {};
  const m = meta || {};
  if (!f.prompt && (r.prompt || m.prompt)) f.prompt = r.prompt || m.prompt || '';
  const target = r.target || m.target || {};
  if (!f.example && target.example != null) f.example = pretty(target.example);
  if (!f.schema && target.schema != null) f.schema = pretty(target.schema);
  const tpl = r.template != null ? r.template : m.template;
  if (!f.template && tpl != null) f.template = pretty(tpl);
  if (m.mode) f.mode = m.mode;
  if ((r.profile || m.profile) && !f.profileTouched) f.profile = r.profile || m.profile || 'auto';
  if (!f.context || !f.context.max_chars) f.context = { max_chars: 12000, include_markdown: true, include_table_html: true, include_cells: true };
}

async function refreshStructuredAndRuns() {
  try {
    const st = await api(`/api/tasks/${state.currentId}/structured`);
    state.structured = st;
  } catch { /* 忽略 */ }
}

async function generateTemplate() {
  const f = readPromptForm();
  if (!f.example.trim() && !f.schema.trim()) { toast('请先填写目标结构示例或 JSON Schema', 'warn'); return; }
  if (f.example.trim()) { try { JSON.parse(f.example); } catch (e) { toast('目标结构示例不是合法 JSON：' + e.message, 'error'); return; } }
  const res = await api('/api/offline/template', { method: 'POST', body: { example_text: f.example, schema_text: f.schema, profile: f.profile === 'auto' ? 'generic' : f.profile } });
  const text = pretty(res.template);
  f.template = text; f.templateNotes = res.notes || [];
  const ta = $('#pf-template'); if (ta) ta.value = text;
  toast((res.notes && res.notes.length) ? `已生成离线模板；${res.notes.length} 个字段需手工填写表达式` : '已按示例生成离线模板', 'info', 3200);
}

async function testLlmConnection() {
  const f = readPromptForm();
  const el = $('#pf-llm-test');
  if (el) el.innerHTML = '<span class="spinner"></span>测试中…';
  try {
    const res = await api('/api/llm/test', { method: 'POST', body: { llm: { base_url: f.llm.base_url, model: f.llm.model, api_key: f.llm.api_key, timeout_s: Number(f.llm.timeout_s) || 90 } } });
    if (el) {
      if (res.ok) el.innerHTML = `<span style="color:var(--green)">✓ 连接成功</span> <span class="muted">· 模型 ${esc((res.info && res.info.model) || '')} · 可用模型 ${(res.models || []).length} 个</span>`;
      else el.innerHTML = `<span style="color:var(--red)">✕ ${esc((res.error && res.error.message) || '连接失败')}</span>`;
    }
    if (res.ok) toast('LLM 连接测试成功', 'info'); else toast('LLM 连接测试失败', 'warn');
  } catch (err) {
    if (el) el.innerHTML = `<span style="color:var(--red)">✕ ${esc(err.message)}</span>`;
  }
}

async function saveStructuredEdit() {
  const ta = $('#prompt-editor');
  if (!ta) return;
  let data;
  try { data = JSON.parse(ta.value); } catch (e) { toast('JSON 格式错误：' + e.message, 'error'); return; }
  const res = await api(`/api/tasks/${state.currentId}/structured`, { method: 'PUT', body: { data, edited_by: '页面编辑' } });
  state.promptEditorDirty = false;
  state.promptEditorText = pretty(data);
  await refreshStructuredAndRuns();
  await refreshArtifacts();
  if (res.validation && res.validation.schema_used && !res.validation.ok) toast(`已保存，但 Schema 校验有 ${res.validation.errors.length} 处不通过`, 'warn', 5000);
  else toast('已保存 structured.json', 'info');
  renderPromptResult();
}

async function loadRunAndShow(runId, rerun = false) {
  try {
    const rec = await api(`/api/tasks/${state.currentId}/runs/${runId}`);
    state.promptResult = rec;
    if (rec.data != null) { state.promptEditorText = pretty(rec.data); state.promptEditorDirty = false; }
    if (rerun) {
      const f = state.promptForm;
      f.mode = rec.mode || 'offline';
      f.prompt = rec.prompt || '';
      const target = rec.target || {};
      f.example = target.example != null ? pretty(target.example) : '';
      f.schema = target.schema != null ? pretty(target.schema) : '';
      if (rec.template != null) f.template = pretty(rec.template);
      state.promptFormTaskId = null;
      renderPromptTab();
      state.promptFormTaskId = state.currentId;
      state.promptResult = rec;
      if (rec.data != null) state.promptEditorText = pretty(rec.data);
      renderPromptResult();
      toast('已套用历史运行的提示词/结构，可修改后重新运行', 'info');
      return;
    }
    renderPromptResult();
  } catch (err) { toast(err.message, 'error'); }
}

// ---------------------------------------------------------------------------
// ③ 复核对比与置信度
// ---------------------------------------------------------------------------
function renderReviewTab() {
  const panel = $('#tab-review');
  const task = state.task;
  const candidates = state.tasks.filter((t) => t.id !== task.id && t.status === 'succeeded' && t.sha256 === task.sha256);
  const others = state.tasks.filter((t) => t.id !== task.id && t.status === 'succeeded' && t.sha256 !== task.sha256);
  const refOptions = ['<option value="">不使用参考任务（仅单一来源）</option>']
    .concat(candidates.map((t) => `<option value="${esc(t.id)}" ${state.referenceId === t.id ? 'selected' : ''}>${esc(t.filename)} · ${esc(t.backend_label || t.backend || 'MinerU')} · ${esc(t.tier_actual || t.tier)} · ${esc(t.parse_mode || '')} · ${esc(t.id)}（同源）</option>`))
    .concat(others.length ? ['<optgroup label="其它文件（源文件不同，仅供参考）">'].concat(others.map((t) => `<option value="${esc(t.id)}" ${state.referenceId === t.id ? 'selected' : ''}>${esc(t.filename)} · ${esc(t.backend_label || t.backend || 'MinerU')} · ${esc(t.tier_actual || t.tier)} · ${esc(t.id)}</option>`)).concat(['</optgroup>']) : [])
    .join('');
  const profiles = (state.rulesDefault && state.rulesDefault.profiles) || {};
  const profileOpts = ['<option value="auto">自动识别档案</option>'].concat(Object.entries(profiles).map(([k, p]) => `<option value="${esc(k)}" ${state.profile === k ? 'selected' : ''}>${esc(p.label || k)}（${esc(k)}）</option>`)).join('');
  const stInfo = state.structured && state.structured.present
    ? `<span class="chip succeeded">structured.json（${esc((state.structured.meta || {}).mode || '未知模式')}${(state.structured.meta || {}).model ? ' · ' + esc(state.structured.meta.model) : ''}）</span>`
    : '<span class="chip failed">无结构化 JSON：字段复核为空</span> <button class="btn tiny soft-blue" data-act="goto-prompt">去 ② 生成</button>';

  panel.innerHTML = `
    <div class="card">
      <div class="section-title"><h3>复核与交叉校验</h3><span class="muted small">接地 + 独立来源交叉印证 + 规则校验 + 人工确认 → 绿/黄/红（不等同于模型自报置信度）</span></div>
      <div class="notice info small">
        <b>判定逻辑：</b>绿色（确定 ✓）= 主结果接地成功 <b>且</b> 至少 1 个独立来源印证（另一档位任务 / PDF 文本层 / 结构化交叉抽取 / 规则勾稽）<b>且</b> 无规则失败/冲突，或制单员确认/修改；黄色（待复核 !）= 单一来源、接地失败、LLM 引用未核验或证据不足；红色（冲突/无效 ✕）= 缺失、规则失败、与其它来源冲突或制单员标记存疑。模型自报置信度/不确定只作弱证据，不单独决定绿色。
        <button class="btn tiny ghost" data-act="review-logic">查看完整判定逻辑</button>
      </div>
      <div class="review-controls" style="margin-top:10px">
        <label class="field" style="flex:1 1 300px">参考任务（用于交叉印证；可跨后端：同一源文件 SHA-256 相同的不同后端/档位任务，如 PaddleOCR-VL 对 MinerU standard 或 standard 对 basic）
          <select data-change="review-reference">${refOptions}</select>
        </label>
        <label class="field small-input">规则档案
          <select data-change="review-profile" style="width:auto">${profileOpts}</select>
        </label>
        <label class="field tiny-input">复核人
          <input type="text" data-change="review-reviewer" value="${esc(state.reviewer)}" placeholder="制单员姓名" />
        </label>
        <div class="flex gap-6 items-center">
          <button class="btn primary" data-act="run-review" ${state.reviewRunning ? 'disabled' : ''}>${state.reviewRunning ? '<span class="spinner"></span>复核中…' : '运行复核'}</button>
          <button class="btn ghost" data-act="review-logic">判定逻辑</button>
        </div>
      </div>
      <div class="small muted" style="margin-top:8px">结构化来源：${stInfo}${candidates.length ? '' : ' · 未找到同源其它任务（可用另一后端/档位解析同一文件，或导入同源 IR，以启用跨后端/跨档位交叉印证）'}</div>
      <div id="review-rules-summary" class="small muted" style="margin-top:4px"></div>
      <details class="fold rules-config">
        <summary>规则配置（可编辑后用于本次复核，仅影响当前复核请求，不修改仓库文件）</summary>
        <textarea id="review-rules-text" class="mono" rows="14" data-input="rules">${esc(state.rulesText || '')}</textarea>
        <div class="action-row">
          <button class="btn tiny primary" data-act="run-review-rules">应用规则并运行复核</button>
          <button class="btn tiny ghost" data-act="rules-default">恢复默认配置</button>
          <span class="muted small">包含 thresholds（绿色所需独立来源数、单元格一致/冲突相似度阈值）、field_aliases、profiles（字段规则与勾稽关系）。</span>
        </div>
      </details>
      <div id="review-summary"></div>
    </div>
    <div id="review-body" style="margin-top:12px"></div>`;

  renderReviewSummaryAndBody();
}

function renderReviewSummaryAndBody() {
  const sum = $('#review-summary');
  const body = $('#review-body');
  if (!sum || !body) return;
  if (state.reviewError) { sum.innerHTML = `<div class="notice error" style="margin-top:10px">${esc(state.reviewError)}</div>`; body.innerHTML = ''; return; }
  const r = state.review;
  if (!r) {
    sum.innerHTML = '';
    body.innerHTML = `<div class="card"><div class="notice info">尚未运行复核。点击上方「运行复核」后，将按字段与单元格给出绿/黄/红状态、依据与可定位证据；运行后修改确认会实时更新。</div></div>`;
    return;
  }
  const sf = r.summary.fields || {}; const sc = r.summary.cells || {}; const src = r.summary.reference_cells || {};
  const sb = r.summary.blocks || {}; const srb = r.summary.reference_blocks || {};
  const diffSummary = (r.diff && r.diff.summary) || null;
  const diffBlocks = (diffSummary && diffSummary.blocks) || null;
  sum.innerHTML = `<div class="review-summary">
    <div class="sum-card"><div class="sc-title">结构化字段（${sf.total || 0}）</div><div class="sc-nums"><span class="n-green">✓ 确定 ${sf.green || 0}</span><span class="n-yellow">! 待复核 ${sf.yellow || 0}</span><span class="n-red">✕ 冲突/无效 ${sf.red || 0}</span></div></div>
    <div class="sum-card"><div class="sc-title">主任务单元格（${sc.total || 0}）</div><div class="sc-nums"><span class="n-green">✓ ${sc.green || 0}</span><span class="n-yellow">! ${sc.yellow || 0}</span><span class="n-red">✕ ${sc.red || 0}</span><span class="n-neutral">· 空 ${sc.neutral || 0}</span></div></div>
    <div class="sum-card"><div class="sc-title">参考任务单元格（${src.total || 0}）</div><div class="sc-nums"><span class="n-green">✓ ${src.green || 0}</span><span class="n-yellow">! ${src.yellow || 0}</span><span class="n-red">✕ ${src.red || 0}</span><span class="n-neutral">· 空 ${src.neutral || 0}</span></div></div>
    <div class="sum-card"><div class="sc-title">主任务内容块（${sb.total || 0}）</div><div class="sc-nums"><span class="n-green">✓ ${sb.green || 0}</span><span class="n-yellow">! ${sb.yellow || 0}</span><span class="n-red">✕ ${sb.red || 0}</span><span class="n-neutral">· 空/图像 ${sb.neutral || 0}</span></div></div>
    <div class="sum-card"><div class="sc-title">参考任务内容块（${srb.total || 0}）</div><div class="sc-nums"><span class="n-green">✓ ${srb.green || 0}</span><span class="n-yellow">! ${srb.yellow || 0}</span><span class="n-red">✕ ${srb.red || 0}</span><span class="n-neutral">· 空/图像 ${srb.neutral || 0}</span></div></div>
    <div class="sum-card"><div class="sc-title">跨来源对比</div><div class="sc-nums">${diffSummary ? `<span class="n-green">表格一致 ${diffSummary.agree}</span><span class="n-red">表格冲突 ${diffSummary.conflict}</span><span class="n-yellow">仅单侧 ${diffSummary.only_primary + diffSummary.only_reference}</span><span class="n-neutral">配对表 ${diffSummary.tables_paired}（网格不一致 ${diffSummary.grids_mismatched}）</span>${diffBlocks ? `<span class="n-green">块一致 ${diffBlocks.agree}</span><span class="n-red">块冲突 ${diffBlocks.conflict}</span><span class="n-yellow">块差异/仅单侧 ${diffBlocks.text_mismatch + diffBlocks.only_primary + diffBlocks.only_reference}</span>` : ''}` : '<span class="muted">未选择参考任务</span>'}</div></div>
  </div>`;
  const warn = (r.warnings && r.warnings.length) ? `<div class="notice warn" style="margin-top:10px"><ul>${r.warnings.map((w) => `<li>${esc(w)}</li>`).join('')}</ul></div>` : '';
  body.innerHTML = warn + renderReviewFields(r) + renderReviewCells(r) + renderReviewBlocks(r) + renderReviewDiff(r) + renderReviewRules(r) + renderReviewPlan(r);
}

function fieldMatchesFilter(f) {
  if (state.fieldFilter !== 'all' && f.status !== state.fieldFilter) return false;
  if (state.fieldSearch) {
    const q = state.fieldSearch.toLowerCase();
    if (!(`${f.path} ${f.label} ${shortText(f.value, 80)}`.toLowerCase().includes(q))) return false;
  }
  return true;
}

function renderFieldEvidence(f) {
  const ev = f.evidence || {};
  const parts = [];
  const g = ev.grounding;
  if (g && g.applicable) {
    parts.push(`<div><b>主结果接地：</b>${g.grounded ? (g.weak ? '弱匹配（数值过短/为 0）' : '已找到') : '未找到'} · 来源 ${esc((g.origins || []).join('、') || '—')}${(g.matches || []).length ? `<table class="evidence-table" style="margin-top:4px"><thead><tr><th>来源</th><th>位置</th><th>匹配</th><th>原文片段</th></tr></thead><tbody>${g.matches.slice(0, 6).map((m) => `<tr><td>${esc(m.origin_label || m.origin)}</td><td>${locChipHtml(m)}</td><td>${esc(m.match)}</td><td>${esc(shortText(m.quote, 70))}</td></tr>`).join('')}</tbody></table>` : ''}</div>`);
  } else if (g) parts.push(`<div><b>主结果接地：</b>${esc(g.note || '不适用')}</div>`);
  const rg = ev.reference_grounding;
  if (rg && rg.available) parts.push(`<div><b>参考任务接地（${esc(rg.tier || '')}${rg.independent ? '，独立来源' : '，同源复跑'}）：</b>${rg.grounded ? '找到相同值' : '未找到'}</div>`);
  const tl = ev.text_layer;
  if (tl && tl.available) parts.push(`<div><b>PDF 文本层：</b>${tl.independent ? (tl.found ? '找到（独立印证）' : '未找到') : '文本型解析自身来源，不作为独立印证'}</div>`);
  if (ev.llm_evidence && ev.llm_evidence.length) parts.push(`<div><b>LLM 引用核验：</b>${ev.llm_evidence.map((c) => `${c.verified ? '✓' : '✕'} “${esc(shortText(c.quote, 50))}”`).join('；')}</div>`);
  if (ev.cross_extraction && ev.cross_extraction.available) { const ce = ev.cross_extraction; const ctext = ce.agree === true ? '与参考任务一致' : (ce.agree === false ? '与参考任务不一致' : (ce.both_empty ? '两边均为空' : '一侧为空（参考任务未抽取该字段，不构成冲突）')); parts.push(`<div><b>结构化交叉抽取：</b>${ctext}（参考值：${esc(shortText(ce.reference_value, 60) || '空')}）</div>`); }
  if (ev.rule_derived) parts.push(`<div><b>规则勾稽印证：</b>${esc(ev.rule_derived.label || ev.rule_derived.rule_id)}${ev.rule_derived.operands_grounded ? '（参与字段均已接地）' : '（参与字段未全部接地）'}</div>`);
  if (ev.rules && ev.rules.length) parts.push(`<div><b>规则结果：</b>${ev.rules.map((r) => `${ruleBadge(r.status)} ${esc(r.label || r.rule_id)}：${esc(r.message)}`).join('<br>')}</div>`);
  if (ev.model_signal) parts.push(`<div class="muted"><b>模型自报信号：</b>${esc(ev.model_signal.note || '')}${ev.llm_uncertain ? ' · LLM 标记为不确定（弱信号）' : ''}</div>`);
  return parts.join('');
}

function locChipHtml(m, label, taskId) {
  const text = label || locLabel(m);
  if (m.page_idx == null) return `<span class="muted small">${esc(text)}</span>`;
  const hasTarget = m.cell_id || m.block_id || m.row != null || m.origin === 'table_html' || m.origin === 'block';
  return `<span class="loc-chip" ${hasTarget ? `data-act="loc-jump" ${taskId ? `data-task="${esc(taskId)}"` : ''} data-page="${m.page_idx}" data-origin="${esc(m.origin || '')}" data-cell="${esc(m.cell_id || '')}" data-block="${esc(m.block_id || '')}" ${m.table_index != null ? `data-table="${esc(String(m.table_index))}"` : ''} ${m.row != null ? `data-row="${m.row}" data-col="${m.col}"` : ''}` : 'style="opacity:.6;cursor:default"'} title="点击在页图上定位">${esc(text)}</span>`;
}

function renderReviewFields(r) {
  const fields = r.fields || [];
  const counts = r.summary.fields || {};
  const filterBtn = (key, label) => `<button class="btn tiny ${state.fieldFilter === key ? 'active soft-blue' : 'ghost'}" data-act="field-filter" data-filter="${key}">${label}</button>`;
  let rowsHtml = '';
  if (!fields.length) {
    rowsHtml = `<tr><td colspan="6"><div class="notice">当前任务还没有结构化 JSON（或字段为空）。请先到 ② 提示词结构化页生成/保存结构化 JSON，再运行复核。</div></td></tr>`;
  }
  const filtered = fields.filter(fieldMatchesFilter);
  for (const f of filtered) {
    const human = f.human;
    const isEditing = state.editingField === f.path;
    const locs = (f.locations || []);
    let valueHtml = `<div class="field-value">${f.missing ? '<span class="muted">（缺失/空）</span>' : esc(typeof f.display_value === 'string' ? f.display_value : pretty(f.display_value))}</div>`;
    if (human && human.action === 'modified') valueHtml += `<div class="human-note">人工修改为：<b>${esc(typeof human.value === 'string' ? human.value : pretty(human.value))}</b>（原值：${esc(shortText(f.value, 50))}）</div>`;
    if (isEditing) {
      const initial = typeof f.display_value === 'string' ? f.display_value : pretty(f.display_value);
      valueHtml += `<div class="inline-edit"><textarea rows="3" data-edit-field="${esc(f.path)}">${esc(initial)}</textarea><button class="btn tiny primary" data-act="field-edit-save" data-path="${esc(f.path)}">保存修改</button><button class="btn tiny ghost" data-act="field-edit-cancel">取消</button></div>`;
    }
    const humanLine = human ? `<div class="human-note">人工：${esc({ confirmed: '已确认', modified: '已修改', flagged: '标记存疑' }[human.action] || human.action)}${human.reviewer ? ' · ' + esc(human.reviewer) : ''}${human.at ? ' · ' + esc(fmtTime(human.at)) : ''}${human.note ? ' · 备注：' + esc(human.note) : ''}</div>` : '';
    const locsHtml = locs.length ? locs.map((m) => locChipHtml(m)).join('') : '<span class="muted small">无原文定位</span>';
    rowsHtml += `<tr>
      <td>${badge(f.status)}</td>
      <td><div class="field-label">${esc(f.label || f.path)}</div><div class="field-path">${esc(f.path)}${f.canonical ? ' · ' + esc(f.canonical) : ''}</div></td>
      <td>${valueHtml}</td>
      <td>${reasonsList(f.reasons, 8)}${humanLine}<details class="fold"><summary>证据与来源</summary>${renderFieldEvidence(f)}</details></td>
      <td>${locsHtml}</td>
      <td>
        <input type="text" class="note-input" data-note-field="${esc(f.path)}" placeholder="备注（可选）" value="${esc((human && human.note) || '')}" style="width:130px;padding:3px 6px;font-size:12px" />
        <div class="action-row" style="margin-top:4px">
          <button class="btn tiny soft-green" data-act="field-confirm" data-path="${esc(f.path)}" ${human && human.action === 'confirmed' ? 'disabled' : ''}>确认</button>
          <button class="btn tiny soft-blue" data-act="field-edit-start" data-path="${esc(f.path)}">修改</button>
          <button class="btn tiny soft-red" data-act="field-flag" data-path="${esc(f.path)}" ${human && human.action === 'flagged' ? 'disabled' : ''}>标记存疑</button>
          ${human ? `<button class="btn tiny ghost" data-act="field-reset" data-path="${esc(f.path)}">重置</button>` : ''}
        </div>
      </td>
    </tr>`;
  }
  if (fields.length && !filtered.length) rowsHtml = '<tr><td colspan="6"><div class="notice">当前筛选条件下没有字段。</div></td></tr>';
  return `<div class="card">
    <div class="section-title"><h3>结构化字段复核</h3><span class="muted small">共 ${fields.length} 个叶子字段 · 绿=确定，黄=待复核，红=冲突/缺失/规则失败</span></div>
    <div class="filter-row">
      ${filterBtn('all', `全部 ${counts.total || 0}`)}
      ${filterBtn('red', `✕ 冲突/无效 ${counts.red || 0}`)}
      ${filterBtn('yellow', `! 待复核 ${counts.yellow || 0}`)}
      ${filterBtn('green', `✓ 确定 ${counts.green || 0}`)}
      <input type="text" class="search" data-input="field-search" placeholder="搜索字段/值…" value="${esc(state.fieldSearch)}" />
      <span class="muted small">点击“定位”标签跳到页图高亮原文单元格；确认/修改/标记后自动重算状态并写入任务目录 review.json</span>
    </div>
    <div class="table-scroll" data-scroll-key="review-fields"><table class="review-table">
      <thead><tr><th style="width:96px">状态</th><th style="width:150px">字段</th><th style="width:180px">当前值</th><th>判定依据与证据</th><th style="width:130px">原文定位</th><th style="width:190px">人工复核</th></tr></thead>
      <tbody>${rowsHtml}</tbody>
    </table></div>
  </div>`;
}

function renderReviewCells(r) {
  if (!cellBboxSupported()) {
    return `<div class="card" style="margin-top:12px">
      <div class="section-title"><h3>单元格复核</h3><span class="muted small">已停用（该后端不提供单元格级坐标）</span></div>
      <div class="notice warn">该后端不提供单元格级坐标（capabilities.cell_bbox=false）：单元格叠加、单元格浏览器、单元格复核与逐格对比已停用。请使用下方「非表格内容块复核」与跨来源块级对比；字段复核、提示词结构化与输出下载继续可用。</div>
    </div>`;
  }
  const primary = r.cells || [];
  const reference = r.reference_cells || [];
  const bucket = reference.length && (state.reviewBucket === 'reference' || primary.length === 0) ? 'reference' : 'primary';
  const cells = bucket === 'reference' ? reference : primary;
  const bCounts = bucket === 'reference' ? (r.summary.reference_cells || {}) : (r.summary.cells || {});
  const tableKeys = [...new Set(cells.map((c) => String(c.table_index)))].sort();
  const filtered = cells.filter((c) => {
    if (state.cellFilter === 'nonempty' ? c.empty : (state.cellFilter !== 'all' && c.status !== state.cellFilter)) return false;
    if (state.cellTableFilter !== 'all' && String(c.table_index) !== String(state.cellTableFilter)) return false;
    if (state.cellSearch && !`${c.text || ''} ${c.cell_id || ''}`.toLowerCase().includes(state.cellSearch.toLowerCase())) return false;
    return true;
  });
  const shown = filtered.slice(0, 400);
  const rowsHtml = shown.map((c) => {
    const human = c.human;
    const isEditing = state.editingCell === c.human_key;
    const noteVal = (human && human.note) || '';
    let textHtml = `<div class="field-value">${c.empty ? '<span class="muted">（空）</span>' : esc(c.display_text ?? c.text)}</div>`;
    if (human && human.action === 'modified') textHtml += `<div class="human-note">人工改为：<b>${esc(human.value)}</b>（原：${esc(shortText(c.text, 40))}）</div>`;
    if (isEditing) textHtml += `<div class="inline-edit"><textarea rows="2" data-edit-cell="${esc(c.human_key)}">${esc(c.display_text ?? c.text)}</textarea><button class="btn tiny primary" data-act="cell-edit-save" data-key="${esc(c.human_key)}">保存修改</button><button class="btn tiny ghost" data-act="cell-edit-cancel">取消</button></div>`;
    const humanLine = human ? `<div class="human-note">人工：${esc({ confirmed: '已确认', modified: '已修改', flagged: '标记存疑' }[human.action] || human.action)}${human.reviewer ? ' · ' + esc(human.reviewer) : ''}${human.note ? ' · 备注：' + esc(human.note) : ''}</div>` : '';
    const cellMs = (c.evidence || {}).model_signal;
    const cellMsLine = cellMs && cellMs.available ? `<div class="muted small" style="margin-top:2px">${esc(cellMs.note || '')}${cellMs.confidence != null ? ' · ' + esc(String(cellMs.confidence)) : ''}</div>` : '';
    return `<tr>
      <td>${badge(c.status)}</td>
      <td class="mono small nowrap"><span class="loc-chip" data-act="loc-jump" data-task="${esc(bucket === 'reference' && r.reference_task_id ? r.reference_task_id : '')}" data-page="${c.page_idx}" data-table="${esc(String(c.table_index))}" data-row="${c.row}" data-col="${c.col}" data-cell="${esc(c.cell_id)}">p${c.page_idx}·表${esc(String(c.table_index))}·r${c.row}c${c.col}</span><div class="muted">${esc(c.role === 'primary' ? '主任务' : '参考任务')} · ${esc(c.tier || '')}</div></td>
      <td>${textHtml}</td>
      <td>${reasonsList(c.reasons, 6)}${humanLine}${cellMsLine}</td>
      <td>
        <input type="text" class="note-input" data-note-cell="${esc(c.human_key)}" placeholder="备注（可选）" value="${esc(noteVal)}" style="width:120px;padding:3px 6px;font-size:12px" />
        <div class="action-row" style="margin-top:4px">
          <button class="btn tiny soft-green" data-act="cell-confirm" data-key="${esc(c.human_key)}">确认</button>
          <button class="btn tiny soft-blue" data-act="cell-edit-start" data-key="${esc(c.human_key)}">修改</button>
          <button class="btn tiny soft-red" data-act="cell-flag" data-key="${esc(c.human_key)}">标记</button>
          ${human ? `<button class="btn tiny ghost" data-act="cell-reset" data-key="${esc(c.human_key)}">重置</button>` : ''}
        </div>
      </td>
    </tr>`;
  }).join('');
  const bucketBtn = (key, label, count) => `<button class="btn tiny ${bucket === key ? 'active soft-blue' : 'ghost'}" data-act="review-bucket" data-bucket="${key}">${label}（${count}）</button>`;
  const cellFilterBtn = (key, label) => `<button class="btn tiny ${state.cellFilter === key ? 'active soft-blue' : 'ghost'}" data-act="cell-filter" data-filter="${key}">${label}</button>`;
  return `<div class="card" style="margin-top:12px">
    <div class="section-title"><h3>单元格复核</h3>
      ${bucketBtn('primary', '主任务单元格', (r.summary.cells || {}).total || 0)}
      ${reference.length ? bucketBtn('reference', '参考任务单元格', (r.summary.reference_cells || {}).total || 0) : ''}
      <span class="muted small">${bucket === 'reference' ? '以参考任务的单元格为主，与主任务对比' : '以主任务单元格为主，与参考任务对比'} · 绿=${bCounts.green || 0} 黄=${bCounts.yellow || 0} 红=${bCounts.red || 0} 空=${bCounts.neutral || 0}</span>
    </div>
    <div class="filter-row">
      ${cellFilterBtn('all', '全部')}${cellFilterBtn('red', '✕ 冲突')}${cellFilterBtn('yellow', '! 待复核')}${cellFilterBtn('green', '✓ 确定')}${cellFilterBtn('neutral', '· 空/无需复核')}
      <select data-change="cell-table-filter"><option value="all">全部表格</option>${tableKeys.map((k) => `<option value="${esc(k)}" ${String(state.cellTableFilter) === k ? 'selected' : ''}>table ${esc(k)}</option>`).join('')}</select>
      <input type="text" class="search" data-input="cell-search" placeholder="搜索单元格文本…" value="${esc(state.cellSearch)}" />
      <span class="muted small">显示 ${shown.length} / ${cells.length} 格${filtered.length > shown.length ? '（最多显示 400 行，请用筛选缩小范围）' : ''} · 点击位置标签在页图定位</span>
    </div>
    <div class="table-scroll" data-scroll-key="review-cells"><table class="review-table">
      <thead><tr><th style="width:88px">状态</th><th style="width:170px">位置</th><th>文本</th><th>判定依据</th><th style="width:170px">人工复核</th></tr></thead>
      <tbody>${rowsHtml || '<tr><td colspan="5"><div class="notice">没有符合条件的单元格。</div></td></tr>'}</tbody>
    </table></div>
  </div>`;
}

function renderReviewBlocks(r) {
  const primary = r.blocks || [];
  const reference = r.reference_blocks || [];
  if (!primary.length && !reference.length) {
    return `<div class="card" style="margin-top:12px"><div class="section-title"><h3>非表格内容块复核</h3></div><div class="notice">本任务没有非表格内容块（middle_json 只包含表格块，或尚未生成 document_blocks）。</div></div>`;
  }
  const bucket = reference.length && (state.blockBucket === 'reference' || primary.length === 0) ? 'reference' : 'primary';
  const blocks = bucket === 'reference' ? reference : primary;
  const bCounts = bucket === 'reference' ? (r.summary.reference_blocks || {}) : (r.summary.blocks || {});
  const typeKey = (b) => (b.sub_type === 'seal' ? 'seal' : String(b.type || ''));
  const types = [...new Set(blocks.map(typeKey))].sort();
  const filtered = blocks.filter((b) => {
    if (state.blockReviewFilter !== 'all') {
      if (state.blockReviewFilter === 'nonempty') { if (b.empty) return false; }
      else if (b.status !== state.blockReviewFilter) return false;
    }
    if (state.blockReviewType !== 'all' && typeKey(b) !== state.blockReviewType) return false;
    if (state.blockReviewSearch && !`${b.text || ''} ${b.block_id || ''} ${b.type || ''} ${b.type_label || ''}`.toLowerCase().includes(state.blockReviewSearch.toLowerCase())) return false;
    return true;
  });
  const shown = filtered.slice(0, 400);
  const rowsHtml = shown.map((b) => {
    const human = b.human;
    const key = b.human_key || `${b.task_id}:${b.block_id}`;
    const isEditing = state.editingBlock === key;
    const noteVal = (human && human.note) || '';
    let textHtml = `<div class="field-value">${b.empty ? '<span class="muted">（无文本，图像/印章块）</span>' : esc(b.display_text ?? b.text)}</div>`;
    if (human && human.action === 'modified') textHtml += `<div class="human-note">人工改为：<b>${esc(human.value)}</b>（原：${esc(shortText(b.text, 40))}）</div>`;
    if (isEditing) textHtml += `<div class="inline-edit"><textarea rows="2" data-edit-block="${esc(key)}">${esc(b.display_text ?? b.text)}</textarea><button class="btn tiny primary" data-act="block-edit-save" data-key="${esc(key)}">保存修改</button><button class="btn tiny ghost" data-act="block-edit-cancel">取消</button></div>`;
    const humanLine = human ? `<div class="human-note">人工：${esc({ confirmed: '已确认', modified: '已修改', flagged: '标记存疑' }[human.action] || human.action)}${human.reviewer ? ' · ' + esc(human.reviewer) : ''}${human.note ? ' · 备注：' + esc(human.note) : ''}</div>` : '';
    const ms = (b.evidence || {}).model_signal;
    const msLine = ms && ms.available ? `<div class="muted small" style="margin-top:2px">${esc(ms.note || '')}</div>` : '';
    const ownerTask = bucket === 'reference' && r.reference_task_id ? r.reference_task_id : '';
    return `<tr>
      <td>${badge(b.status)}</td>
      <td class="mono small nowrap"><span class="loc-chip" data-act="loc-jump" data-task="${esc(ownerTask)}" data-page="${b.page_idx}" data-origin="block" data-block="${esc(b.block_id)}">p${b.page_idx}·${esc(b.block_id)}</span><div class="muted">${esc(b.type_label || b.type)} · ${esc(b.role === 'primary' ? '主任务' : '参考任务')} · ${esc(b.tier || '')}${b.has_bbox === false ? ' · 无bbox' : ''}</div></td>
      <td>${textHtml}</td>
      <td>${reasonsList(b.reasons, 6)}${humanLine}${msLine}</td>
      <td>
        <input type="text" class="note-input" data-note-block="${esc(key)}" placeholder="备注（可选）" value="${esc(noteVal)}" style="width:120px;padding:3px 6px;font-size:12px" />
        <div class="action-row" style="margin-top:4px">
          <button class="btn tiny soft-green" data-act="block-confirm" data-key="${esc(key)}">确认</button>
          <button class="btn tiny soft-blue" data-act="block-edit-start" data-key="${esc(key)}">修改</button>
          <button class="btn tiny soft-red" data-act="block-flag" data-key="${esc(key)}">标记</button>
          ${human ? `<button class="btn tiny ghost" data-act="block-reset" data-key="${esc(key)}">重置</button>` : ''}
        </div>
      </td>
    </tr>`;
  }).join('');
  const bucketBtn = (key, label, count) => `<button class="btn tiny ${bucket === key ? 'active soft-blue' : 'ghost'}" data-act="block-bucket" data-bucket="${key}">${label}（${count}）</button>`;
  const filterBtn = (key, label) => `<button class="btn tiny ${state.blockReviewFilter === key ? 'active soft-blue' : 'ghost'}" data-act="block-review-filter" data-filter="${key}">${label}</button>`;
  return `<div class="card" style="margin-top:12px">
    <div class="section-title"><h3>非表格内容块复核</h3>
      ${bucketBtn('primary', '主任务内容块', (r.summary.blocks || {}).total || 0)}
      ${reference.length ? bucketBtn('reference', '参考任务内容块', (r.summary.reference_blocks || {}).total || 0) : ''}
      <span class="muted small">${bucket === 'reference' ? '以参考任务的内容块为主，与主任务对比' : '以主任务内容块为主，与参考任务对比'} · 绿=${bCounts.green || 0} 黄=${bCounts.yellow || 0} 红=${bCounts.red || 0} 空/图像=${bCounts.neutral || 0}</span>
    </div>
    <div class="filter-row">
      ${filterBtn('all', '全部')}${filterBtn('red', '✕ 冲突')}${filterBtn('yellow', '! 待复核')}${filterBtn('green', '✓ 确定')}${filterBtn('neutral', '· 空/图像')}
      <select data-change="block-review-type"><option value="all">全部类型</option>${types.map((k) => `<option value="${esc(k)}" ${state.blockReviewType === k ? 'selected' : ''}>${esc(k)}</option>`).join('')}</select>
      <input type="text" class="search" data-input="block-review-search" placeholder="搜索内容块文本/block_id…" value="${esc(state.blockReviewSearch)}" />
      <span class="muted small">显示 ${shown.length} / ${blocks.length} 块${filtered.length > shown.length ? '（最多显示 400 行）' : ''} · 点击位置标签在页图定位内容块</span>
    </div>
    <div class="table-scroll" data-scroll-key="review-blocks"><table class="review-table">
      <thead><tr><th style="width:88px">状态</th><th style="width:190px">block_id / 类型</th><th>文本</th><th>判定依据</th><th style="width:170px">人工复核</th></tr></thead>
      <tbody>${rowsHtml || '<tr><td colspan="5"><div class="notice">没有符合条件的内容块。</div></td></tr>'}</tbody>
    </table></div>
  </div>`;
}

function renderReviewDiff(r) {
  if (!r.diff) {
    return `<div class="card" style="margin-top:12px"><div class="section-title"><h3>跨来源对比</h3></div><div class="notice">未选择参考任务：没有跨来源对比数据。可以在上方“参考任务”里选择同一文件（SHA-256 相同）用另一后端/档位（如 PaddleOCR-VL 对 MinerU standard，或 standard 对 basic）解析出的任务，运行复核后进行表格/内容块交叉对比。</div></div>`;
  }
  const d = r.diff;
  const cellSupported = cellBboxSupported();
  const compareLevel = r.compare_level || d.compare_level || null;
  const blockOnlyNotice = compareLevel === 'block_only'
    ? `<div class="notice info small" style="margin-top:6px"><b>对比级别：仅块级对比</b> — 主任务或参考任务不提供单元格级坐标（capabilities.cell_bbox=false 或无 table_cells），因此未做单元格级逐格对比；已按非表格内容块（位置 IoU + 文本相似度）与表格 HTML 栅格文本做跨来源对比。</div>`
    : '';
  const bd = d.blocks || null;
  let blocksHtml = '';
  if (bd && bd.stats) {
    const bs = bd.stats;
    const bItems = (bd.items || []).slice(0, 80).map((it) => {
      const mCls = it.status === 'conflict' ? 'red' : 'yellow';
      const pB = it.primary; const rB = it.reference;
      const focusP = pB && pB.block_id ? `<button class="btn tiny soft-blue" data-act="locate-diff-block" data-page="${it.page_idx}" data-block="${esc(pB.block_id)}">定位主块</button>` : '';
      const focusR = rB && rB.block_id && r.reference_task_id ? `<button class="btn tiny ghost" data-act="locate-diff-refblock" data-task="${esc(r.reference_task_id)}" data-page="${it.page_idx}" data-block="${esc(rB.block_id)}">参考块</button>` : '';
      return `<div class="mismatch-item">
        <div class="mm-head"><span class="badge ${mCls} small"><span class="ic">${mCls === 'red' ? '✕' : '!'}</span>${it.status === 'conflict' ? '文本不一致' : it.status === 'text_missing' ? '文本缺失差异' : it.status === 'only_primary' ? '仅主任务' : '仅参考'}</span>
          <span class="muted small">p${it.page_idx + 1} · ${esc((pB || rB || {}).type_label || '')}</span>
          <span class="muted small">相似度 ${it.similarity ?? '—'} · 位置 IoU ${it.iou ?? '—'}</span>
          <span class="muted small grow">${esc(it.reason || '')}</span>${focusP}${focusR}
        </div>
        <div class="mm-texts"><div class="mm-side"><b class="muted small">主${pB && pB.block_id ? '（' + esc(pB.block_id) + '）' : ''}：</b>${esc(pB ? pB.text : '（无）')}</div><div class="mm-side"><b class="muted small">参考${rB && rB.block_id ? '（' + esc(rB.block_id) + '）' : ''}：</b>${esc(rB ? rB.text : '（无）')}</div></div>
      </div>`;
    }).join('');
    blocksHtml = `<div class="compare-table-card">
      <div class="ctc-head">
        <b>非表格内容块对齐</b><span class="muted small">同页位置重叠（IoU/包含度，阈值 block_match_iou）+ 文本相似度</span><span class="grow"></span>
        <span class="small"><span style="color:var(--green)">一致 ${bs.agree}</span> · <span style="color:var(--red)">冲突 ${bs.conflict}</span> · <span style="color:var(--amber)">文本缺失差异 ${bs.text_mismatch} / 仅主 ${bs.only_primary} / 仅参考 ${bs.only_reference}</span> · 对比 ${bs.compared}（配对 ${bs.paired}${bs.both_empty ? '，均无文本 ' + bs.both_empty : ''}）</span>
      </div>
      <div class="muted small" style="margin-top:3px">${esc(bd.note || '')}</div>
      ${bItems ? `<details class="fold" ${(bd.items || []).length <= 12 ? 'open' : ''}><summary>不一致/仅单侧明细（${(bd.items || []).length}${(bd.items || []).length >= 80 ? '+' : ''}）</summary><div class="mismatch-list">${bItems}</div></details>` : '<div class="notice ok small" style="margin-top:6px">非表格内容块全部对齐一致。</div>'}
    </div>`;
  }
  const pagesHtml = (d.pages || []).map((pg) => {
    const tableCards = (pg.tables || []).map((t) => {
      const p = t.primary; const ref = t.reference;
      const alignCls = t.alignment === 'grid_aligned' ? 'succeeded' : (t.alignment === 'grid_mismatch' ? 'planned' : 'cancelled');
      const mism = (t.mismatches || []).map((m) => {
        const mCls = m.status === 'conflict' ? 'red' : (m.status === 'text_empty_mismatch' ? 'yellow' : 'yellow');
        const pCell = m.primary; const rCell = m.reference;
        const focus = pCell && cellSupported ? `<button class="btn tiny soft-blue" data-act="locate-diff-cell" data-page="${p.page_idx}" data-table="${esc(String(p.table_index))}" data-row="${pCell.row}" data-col="${pCell.col}">定位主格</button>` : '';
        return `<div class="mismatch-item">
          <div class="mm-head"><span class="badge ${mCls} small"><span class="ic">${mCls === 'red' ? '✕' : '!'}</span>${m.status === 'conflict' ? '冲突' : m.status === 'only_primary' ? '仅主任务' : m.status === 'only_reference' ? '仅参考' : '文本缺失差异'}</span>
            <span class="muted small">相似度 ${m.similarity}</span>
            <span class="muted small">r${pCell ? pCell.row : '?'}c${pCell ? pCell.col : '?'} ${pCell && pCell.row_span > 1 ? '↓' + pCell.row_span : ''}${pCell && pCell.col_span > 1 ? '→' + pCell.col_span : ''} ↔ 参考 r${rCell ? rCell.row : '?'}c${rCell ? rCell.col : '?'}</span>
            <span class="muted small grow">${esc(m.reason || '')}</span>${focus}
          </div>
          <div class="mm-texts"><div class="mm-side"><b class="muted small">主：</b>${esc(pCell ? pCell.text : '（无）')}</div><div class="mm-side"><b class="muted small">参考：</b>${esc(rCell ? rCell.text : '（无）')}</div></div>
        </div>`;
      }).join('');
      return `<div class="compare-table-card">
        <div class="ctc-head">
          <b>第 ${p.page_idx + 1} 页 · 表 ${esc(String(p.table_index))}</b><span class="muted">↔</span>${ref ? `<b>${esc(String(ref.table_index))}</b><span class="muted small">（${ref.rows}×${ref.cols}${ref.has_cells ? '，单元格块' : '，HTML 栅格'}；主 ${p.rows}×${p.cols}${p.has_cells ? '，单元格块' : '，HTML 栅格'}）</span>` : '<span class="muted small">（参考任务无对应表）</span>'}
          <span class="chip ${alignCls}">${esc(ALIGN_LABEL[t.alignment] || t.alignment)}</span>
          <span class="grow"></span>
          <span class="small"><span class="n-green" style="color:var(--green)">一致 ${t.stats.agree}</span> · <span style="color:var(--red)">冲突 ${t.stats.conflict}</span> · <span style="color:var(--amber)">仅主 ${t.stats.only_primary} / 仅参考 ${t.stats.only_reference}</span> · 对比 ${t.stats.compared}</span>
        </div>
        <div class="muted small" style="margin-top:3px">${esc(t.note || '')}</div>
        ${mism ? `<details class="fold" ${t.mismatches.length <= 12 ? 'open' : ''}><summary>不一致明细（${t.mismatches.length}${t.mismatches.length >= 60 ? '+' : ''}）</summary><div class="mismatch-list">${mism}</div></details>` : '<div class="notice ok small" style="margin-top:6px">该表未发现不一致。</div>'}
      </div>`;
    }).join('');
    const tl = pg.text_layer || {};
    const tlLine = (tl.primary_available || tl.reference_available)
      ? `<div class="small muted" style="margin-top:4px">PDF 文本层：主任务 ${tl.primary_available ? '有（' + tl.primary_chars + ' 字符）' : '无（扫描件/未嵌入文本）'} · 参考任务 ${tl.reference_available ? '有（' + tl.reference_chars + ' 字符）' : '无'}</div>` : '';
    if (!tableCards && !tlLine) return '';
    return `<div style="margin-top:10px"><div class="section-title" style="margin-bottom:2px"><h4 style="font-size:13px">第 ${pg.page_idx + 1} 页</h4>${tlLine}</div>${tableCards}</div>`;
  }).join('');
  return `<div class="card" style="margin-top:12px">
    <div class="section-title"><h3>跨来源对比（表格 / 单元格 / 非表格内容块）</h3><span class="muted small">${compareLevel === 'block_only' ? '仅块级对比 · ' : (compareLevel === 'cell_and_block' ? '单元格级 + 块级对比 · ' : '')}配对 ${d.summary.tables_paired} 张表 · 逐格对齐 ${d.summary.grids_aligned} · 网格不一致 ${d.summary.grids_mismatched} · 对比 ${d.summary.cells_compared} 格 · 一致 ${d.summary.agree} · 冲突 ${d.summary.conflict} · 仅主 ${d.summary.only_primary} · 仅参考 ${d.summary.only_reference}</span></div>
    ${blockOnlyNotice}
    <ul class="plan-list small muted">${(d.notes || []).map((n) => `<li>${esc(n)}</li>`).join('')}</ul>
    ${pagesHtml || '<div class="notice">两份任务中都没有识别到表格，无可对比的表格内容。</div>'}
    ${blocksHtml}
  </div>`;
}

function renderReviewRules(r) {
  const results = (r.rules && r.rules.results) || [];
  if (!results.length) {
    return `<div class="card" style="margin-top:12px"><div class="section-title"><h3>规则校验结果</h3><span class="muted small">当前档案 ${esc(r.profile_label || r.profile || '')} 未产生规则结果（无结构化 JSON 或未配置规则）</span></div></div>`;
  }
  const rows = results.map((x) => `<tr><td>${ruleBadge(x.status)}</td><td>${esc(x.kind === 'relation' ? '勾稽关系' : '字段规则')}</td><td>${esc(x.label || x.rule_id)}</td><td>${esc(x.message)}</td><td class="mono small">${esc((x.paths || []).slice(0, 4).join(', '))}</td></tr>`).join('');
  return `<div class="card" style="margin-top:12px">
    <div class="section-title"><h3>规则校验结果</h3><span class="muted small">档案 ${esc(r.profile_label || r.profile || '')}（${esc(r.profile || '')}）· 共 ${results.length} 条</span></div>
    <div class="table-scroll" data-scroll-key="review-rules" style="max-height:36vh"><table class="review-table"><thead><tr><th style="width:88px">结果</th><th style="width:90px">类型</th><th style="width:160px">规则</th><th>说明</th><th style="width:220px">涉及字段路径</th></tr></thead><tbody>${rows}</tbody></table></div>
  </div>`;
}

function renderReviewPlan(r) {
  return `<div class="card" style="margin-top:12px">
    <div class="section-title"><h3>本次复核执行方案与实际步骤</h3><span class="muted small">与任务目录 run_log.json 中 review 事件一致</span></div>
    ${planBodyHtml({ plan: r.plan, steps: r.steps })}
  </div>`;
}

async function runReview({ silent = false } = {}) {
  if (state.reviewRunning) return;
  // 触发重绘前记录复核页滚动位置：人工确认/修改/复核完成后的重绘不回到顶部
  const reviewScrollBefore = state.activeTab === 'review' ? scrollSnapshot('#tab-review') : null;
  state.reviewRunning = true; state.reviewError = null;
  const btn = document.querySelector('[data-act="run-review"]');
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span>复核中…'; }
  const body = {
    reference_task_id: state.referenceId || null,
    profile: state.profile || 'auto',
    include_reference_structured: true,
  };
  if (state.rulesDirty) body.rules_config_text = state.rulesText;
  try {
    const res = await api(`/api/tasks/${state.currentId}/review`, { method: 'POST', body });
    state.review = res;
    if (res.profile) state.profile = res.profile;
    await refreshArtifacts();
    if (state.activeTab === 'review') renderReviewTab();
    if (!silent) toast('复核完成：字段 ' + `绿 ${res.summary.fields.green} / 黄 ${res.summary.fields.yellow} / 红 ${res.summary.fields.red}` + '，单元格 ' + `绿 ${res.summary.cells.green} / 黄 ${res.summary.cells.yellow} / 红 ${res.summary.cells.red}`, 'info', 4200);
  } catch (err) {
    state.reviewError = err.message;
    if (state.activeTab === 'review') renderReviewTab();
    toast(err.message, 'error');
  } finally {
    state.reviewRunning = false;
    const b = document.querySelector('[data-act="run-review"]');
    if (b) { b.disabled = false; b.textContent = '运行复核'; }
    if (state.activeTab === 'review' && reviewScrollBefore) restoreScrollSnapshot('#tab-review', reviewScrollBefore);
  }
}

async function submitDecision(payload) {
  try {
    const res = await api(`/api/tasks/${state.currentId}/review/decision`, { method: 'POST', body: payload });
    await runReview({ silent: true });
    toast('已保存人工复核记录', 'info', 1800);
    return res;
  } catch (err) {
    toast(err.message, 'error');
    return null;
  }
}

function fieldDecision(action, path) {
  const note = (document.querySelector(`[data-note-field="${CSS.escape(path)}"]`) || {}).value || '';
  const reviewer = state.reviewer || '';
  if (action === 'modified') {
    const ta = document.querySelector(`[data-edit-field="${CSS.escape(path)}"]`);
    if (!ta) return;
    const raw = ta.value;
    let value = raw;
    try { value = JSON.parse(raw); } catch { value = raw; }
    return submitDecision({ target: 'field', key: path, action: 'modified', value, note, reviewer }).then((res) => {
      if (res) { state.editingField = null; }
    });
  }
  if (action === 'edit-start') { state.editingField = path; withScrollPreservedSync('#tab-review', () => renderReviewSummaryAndBody()); return null; }
  if (action === 'edit-cancel') { state.editingField = null; withScrollPreservedSync('#tab-review', () => renderReviewSummaryAndBody()); return null; }
  return submitDecision({ target: 'field', key: path, action, note, reviewer });
}

function cellDecision(action, key) {
  const note = (document.querySelector(`[data-note-cell="${CSS.escape(key)}"]`) || {}).value || '';
  const reviewer = state.reviewer || '';
  if (action === 'modified') {
    const ta = document.querySelector(`[data-edit-cell="${CSS.escape(key)}"]`);
    if (!ta) return null;
    return submitDecision({ target: 'cell', key, action: 'modified', value: ta.value, note, reviewer }).then((res) => { if (res) state.editingCell = null; });
  }
  if (action === 'edit-start') { state.editingCell = key; withScrollPreservedSync('#tab-review', () => renderReviewSummaryAndBody()); return null; }
  if (action === 'edit-cancel') { state.editingCell = null; withScrollPreservedSync('#tab-review', () => renderReviewSummaryAndBody()); return null; }
  return submitDecision({ target: 'cell', key, action, note, reviewer });
}

function blockDecision(action, key) {
  const note = (document.querySelector(`[data-note-block="${CSS.escape(key)}"]`) || {}).value || '';
  const reviewer = state.reviewer || '';
  if (action === 'modified') {
    const ta = document.querySelector(`[data-edit-block="${CSS.escape(key)}"]`);
    if (!ta) return null;
    return submitDecision({ target: 'block', key, action: 'modified', value: ta.value, note, reviewer }).then((res) => { if (res) state.editingBlock = null; });
  }
  if (action === 'edit-start') { state.editingBlock = key; withScrollPreservedSync('#tab-review', () => renderReviewSummaryAndBody()); return null; }
  if (action === 'edit-cancel') { state.editingBlock = null; withScrollPreservedSync('#tab-review', () => renderReviewSummaryAndBody()); return null; }
  return submitDecision({ target: 'block', key, action, note, reviewer });
}

// ---------------------------------------------------------------------------
// ④ 输出与下载
// ---------------------------------------------------------------------------
function renderOutputTab() {
  const panel = $('#tab-output');
  const t = state.task; const a = state.artifacts;
  if (!t) { panel.innerHTML = ''; return; }
  const files = (a && a.files) || []; const logs = (a && a.logs) || []; const overlays = (a && a.overlays) || [];
  const byKey = Object.fromEntries(files.map((f) => [f.key, f])); const logByKey = Object.fromEntries(logs.map((f) => [f.key, f]));
  const dl = (url, title, desc, exists, size) => `<div class="dl-card ${exists ? '' : 'muted'}"><div class="dl-title">${esc(title)}</div><div class="muted small grow">${esc(desc)}</div>${exists ? `<a class="btn primary" href="${esc(url)}" download>下载 <span class="muted small">${size ? fmtBytes(size) : ''}</span></a>` : `<span class="muted small">尚未生成</span>`}</div>`;
  const s = t.summary || {};
  const plan = state.planData && state.planData.plan ? state.planData.plan : t.plan;
  const parseEvent = state.planData && state.planData.parse_actual ? state.planData.parse_actual : null;
  panel.innerHTML = `
    <div class="card">
      <div class="section-title"><h3>任务与产物概况</h3></div>
      <div class="kv">
        <dt>文件</dt><dd>${esc(t.filename)}（${fmtBytes(t.size_bytes)}）</dd>
        <dt>任务 ID</dt><dd><code>${esc(t.id)}</code> · 目录 <code>.orca/workbench/${esc(t.id)}/</code></dd>
        <dt>识别后端</dt><dd>${backendChip(t)} 档位 <b>${esc(t.tier_actual || t.tier)}</b>${t.backend_info && (t.backend_info.engine || t.backend_info.version) ? ` · 引擎 ${esc([t.backend_info.engine, t.backend_info.version].filter(Boolean).join(' '))}` : ''}${t.ir_import ? ' · 导入已有 IR（不重新识别）' : ''}${t.capabilities ? ` · 单元格级定位：${t.capabilities.cell_bbox ? '支持' : '不支持'} · 置信度：${esc(CONFIDENCE_TEXT[t.capabilities.confidence || 'none'] || '—')}${t.capabilities.polygon ? ' · 多边形：支持' : ''}` : ''}</dd>
        ${s.postprocess && (s.postprocess.requested || []).length ? `<dt>多页后处理</dt><dd>${esc(s.postprocess.applied ? '已启用并执行' : '未成功执行')} · 请求：${esc((s.postprocess.requested || []).join('、'))}${s.postprocess.error ? ' · 错误：' + esc(s.postprocess.error) : ''}<div class="mono small" style="white-space:pre-wrap">${esc(JSON.stringify(s.postprocess.features || {}, null, 1))}</div></dd>` : ''}
        <dt>实际执行</dt><dd>档位 <b>${esc(t.tier_actual || t.tier)}</b>${t.tier_actual && t.tier_actual !== t.tier ? `（请求 ${esc(t.tier)}）` : ''} · parse_mode <b>${esc(t.parse_mode || '—')}</b> · ${s.pages ?? '?'} 页 · 表格 ${s.tables ?? '?'} · 单元格 ${s.cells ?? 0}（${esc(s.cells_label || s.cell_source || '无单元格坐标')}） · 非表格内容块 ${s.blocks ?? 0}${s.blocks_by_type ? '（' + esc(Object.entries(s.blocks_by_type).map(([k, n]) => `${k}:${n}`).join('、')) + '）' : ''}</dd>
        <dt>耗时</dt><dd>${fmtMs(t.elapsed_ms)}${t.queue_ms != null ? `（排队 ${fmtMs(t.queue_ms)}）` : ''}</dd>
        <dt>源文件 SHA-256</dt><dd class="mono small">${esc(t.sha256 || '')}</dd>
      </div>
      <div class="action-row">
        <button class="btn tiny soft-blue" data-act="show-task-plan">查看本次执行方案 / 逻辑</button>
        <button class="btn tiny ghost" data-act="show-log">查看任务日志</button>
      </div>
      <details class="fold" style="margin-top:8px"><summary>本次解析的 execution plan 与实际执行对照</summary>
        ${plan ? `<div class="notice info small" style="white-space:pre-wrap">${esc(plan.summary || '')}</div>` : ''}
        ${parseEvent ? `<div class="plan-section"><h4>实际执行</h4><ul class="steps-list">${(parseEvent.steps || []).map((st) => `<li><span>${esc(st.step || '')}</span><span class="muted grow">${esc(st.detail || '')}</span><span class="ms">${fmtMs(st.ms)}</span></li>`).join('')}</ul>${(parseEvent.deviations || []).length ? `<div class="notice warn small" style="margin-top:6px"><b>计划偏差：</b>${parseEvent.deviations.map(esc).join('；')}</div>` : '<div class="notice ok small" style="margin-top:6px">实际执行与计划一致（无偏差）。</div>'}</div>` : ''}
      </details>
    </div>
    <div class="card" style="margin-top:12px">
      <div class="section-title"><h3>下载中心</h3><span class="muted small">与原版输出兼容（markdown / middle_json / structured_content），另提供单元格与结构化 JSON、执行记录</span></div>
      <div class="download-grid">
        ${dl(`/api/tasks/${t.id}/files/ocr_ir`, 'ocr_ir.json', '公共识别 IR（ocr-ir/1：backend / capabilities / pages / blocks / tables / table_cells；跨后端对比与追溯）', byKey.ocr_ir && byKey.ocr_ir.exists, byKey.ocr_ir && byKey.ocr_ir.size)}
        ${dl(`/api/tasks/${t.id}/files/markdown`, 'markdown.md', '原始 Markdown 输出（含表格 HTML）', byKey.markdown && byKey.markdown.exists, byKey.markdown && byKey.markdown.size)}
        ${dl(`/api/tasks/${t.id}/files/middle_json`, 'middle_json.json', 'Middle JSON 2.1（含 extensions.mineru_table_cells）', byKey.middle_json && byKey.middle_json.exists, byKey.middle_json && byKey.middle_json.size)}
        ${dl(`/api/tasks/${t.id}/files/structured_content`, 'structured_content.json', '结构化内容输出', byKey.structured_content && byKey.structured_content.exists, byKey.structured_content && byKey.structured_content.size)}
        ${dl(`/api/tasks/${t.id}/files/images.zip`, 'images.zip', '表格/公式/图表裁图打包', byKey.images && byKey.images.exists, null)}
        ${dl(`/api/tasks/${t.id}/files/table_cells`, 'table_cells.json', '表格单元格块（含 bbox 与原文坐标 source_bbox）', true, null)}
        ${dl(`/api/tasks/${t.id}/files/document_blocks`, 'document_blocks.json', '非表格内容块（text/doc_title/header/page_number/image/seal/table_caption 等，带 block_id 与 bbox；附加产出）', true, byKey.document_blocks && byKey.document_blocks.exists ? byKey.document_blocks.size : null)}
        ${dl(`/api/tasks/${t.id}/files/structured`, '_structured.json', '提示词模式生成的结构化 JSON', byKey.structured && byKey.structured.exists, byKey.structured && byKey.structured.size)}
        ${dl(`/api/tasks/${t.id}/files/structured_final`, '_structured_final.json', '最终确认版：data（合并人工修改）+ sources（每字段来源 block_id/bbox/cell_id）+ human（人工记录）', byKey.structured_final && byKey.structured_final.exists, byKey.structured_final && byKey.structured_final.size)}
        ${dl(`/api/tasks/${t.id}/files/plan`, 'plan.json', '本次执行方案（解析前生成）', logByKey.plan && logByKey.plan.exists, logByKey.plan && logByKey.plan.size)}
        ${dl(`/api/tasks/${t.id}/files/run_log`, 'run_log.json', '解析/提示词/复核的实际步骤、耗时与偏差', logByKey.run_log && logByKey.run_log.exists, logByKey.run_log && logByKey.run_log.size)}
        ${dl(`/api/tasks/${t.id}/files/task_log`, 'task.log', '解析子进程完整日志', logByKey.task_log && logByKey.task_log.exists, logByKey.task_log && logByKey.task_log.size)}
        ${dl(`/api/tasks/${t.id}/files/review`, 'review.json', '人工复核记录（确认/修改/标记与复核人）', logByKey.review && logByKey.review.exists, logByKey.review && logByKey.review.size)}
      </div>
      ${overlays.length ? `<div class="plan-section"><h4>已保存的叠加图（overlays/）</h4><div class="flex gap-6 wrap">${overlays.map((o) => `<a class="btn tiny" href="${esc(o.url)}" target="_blank" rel="noopener">${esc(o.name)}</a>`).join('')}</div></div>` : '<div class="muted small" style="margin-top:8px">尚未保存叠加图：在 ① 单元格定位页点击“保存叠加图 PNG”会写入任务目录 overlays/ 并出现在这里。</div>'}
    </div>
    <div class="card" style="margin-top:12px">
      <div class="section-title"><h3>Markdown 预览</h3>
        <div class="segmented"><button data-act="md-mode" data-mode="rendered" class="${state.mdMode === 'rendered' ? 'active' : ''}">渲染</button><button data-act="md-mode" data-mode="raw" class="${state.mdMode === 'raw' ? 'active' : ''}">原始文本</button></div>
        <span class="muted small">图片路径已指向任务输出目录</span>
      </div>
      <div id="md-preview-box">${renderMarkdownBox()}</div>
    </div>
    <div class="card" style="margin-top:12px">
      <div class="section-title"><h3>结构化内容 / Middle JSON 摘要</h3></div>
      <details class="fold"><summary>structured_content.json（点击展开加载）</summary><div id="sc-preview" class="muted small">展开后加载…</div></details>
      <details class="fold"><summary>middle_json.json 结构摘要</summary><div class="small" style="margin-top:4px">顶层键：<code>metadata, extensions, pages, schema, schema_version…</code> · 扩展键：<code>${esc(((state.view && state.view.transforms && Object.keys(state.view.transforms).length) ? 'mineru_source_transforms, ' : '') + 'mineru, docvortex_layout' + (state.view && state.view.source === 'middle_json' ? ', mineru_table_cells' : ''))}</code><br>完整内容请下载 middle_json.json；单元格视图详见 table_cells.json；非表格内容块（附加产出）详见 document_blocks.json。</div></details>
    </div>`;
  if (state.mdMode !== null && !state.mdCache[state.currentId]) loadMarkdownPreview();
  const scFold = panel.querySelectorAll('details.fold');
  scFold.forEach((d) => {
    if (d.querySelector('#sc-preview')) d.addEventListener('toggle', () => { if (d.open) loadStructuredContentPreview(); });
  });
}

function renderMarkdownBox() {
  const id = state.currentId;
  const cached = state.mdCache[id];
  if (state.mdMode === 'raw') {
    if (!cached) return '<div class="notice info">正在加载 markdown.md …</div>';
    return `<pre class="raw" style="max-height:60vh">${esc(cached.raw)}</pre>`;
  }
  if (!cached) return '<div class="notice info">正在加载 markdown.md …</div>';
  return `<div class="markdown-preview">${cached.html}</div>`;
}

async function loadMarkdownPreview() {
  const id = state.currentId;
  try {
    const data = await api(`/api/tasks/${id}/preview/markdown`);
    state.mdCache[id] = data;
    if (state.currentId === id && state.activeTab === 'output') {
      const box = $('#md-preview-box'); if (box) box.innerHTML = renderMarkdownBox();
    }
  } catch (err) {
    state.mdCache[id] = { html: `<div class="notice error">${esc(err.message)}</div>`, raw: '' };
    const box = $('#md-preview-box'); if (box) box.innerHTML = `<div class="notice error">${esc(err.message)}</div>`;
  }
}

async function loadStructuredContentPreview() {
  const el = $('#sc-preview');
  if (!el || el.dataset.loaded) return;
  try {
    const data = await api(`/api/tasks/${state.currentId}/preview/structured_content`);
    const text = pretty(data.data);
    el.dataset.loaded = '1';
    el.innerHTML = `<pre class="raw" style="max-height:40vh">${esc(text.slice(0, 60000))}${text.length > 60000 ? '\n…（已截断，完整内容请下载文件）' : ''}</pre>`;
  } catch (err) { el.innerHTML = `<div class="notice error">${esc(err.message)}</div>`; }
}

// ---------------------------------------------------------------------------
// 抽屉：执行方案 / 逻辑 / 日志 / LLM
// ---------------------------------------------------------------------------
async function openDrawer(tab, ctx = {}) {
  state.drawer.open = true; state.drawer.tab = tab; state.drawer.ctx = ctx;
  $('#drawer').classList.remove('hidden'); $('#drawer-mask').classList.remove('hidden');
  $('#drawer').setAttribute('aria-hidden', 'false');
  if (tab === 'task' && ctx.taskId) {
    try { state.drawer.planCache[ctx.taskId] = await api(`/api/tasks/${ctx.taskId}/plan`); state.planData = state.drawer.planCache[ctx.taskId]; } catch { /* 忽略 */ }
  }
  await loadLogic();
  renderDrawer();
}

function closeDrawer() {
  state.drawer.open = false;
  $('#drawer').classList.add('hidden'); $('#drawer-mask').classList.add('hidden');
  $('#drawer').setAttribute('aria-hidden', 'true');
  if (state.drawer.logTimer) { clearInterval(state.drawer.logTimer); state.drawer.logTimer = null; }
}

function drawerTabsFor(ctx) {
  if (ctx.scope === 'global') return [['parse', '解析逻辑'], ['prompt', '提示词逻辑'], ['review', '复核与置信度逻辑'], ['llm', 'LLM 接入']];
  if (state.drawer.tab === 'log') return [['log', '任务日志']];
  return [['task', '本次执行方案'], ['parse', '解析逻辑'], ['prompt', '提示词逻辑'], ['review', '复核与置信度逻辑']];
}

function renderLogicSections(sections) {
  return (sections || []).map((sec) => `<h3>${esc(sec.title)}</h3><ul>${sec.items.map((it) => `<li>${esc(it)}</li>`).join('')}</ul>`).join('');
}

function stepsHtml(steps) {
  if (!steps || !steps.length) return '<div class="muted small">无步骤记录</div>';
  return `<ul class="steps-list">${steps.map((s) => `<li><span>${esc(s.step || '')} ${s.status && s.status !== 'ok' ? `<span class="chip ${s.status === 'failed' ? 'failed' : ''}">${esc(s.status)}</span>` : ''}</span><span class="muted grow">${esc(s.detail || '')}</span><span class="ms">${fmtMs(s.ms)}</span></li>`).join('')}</ul>`;
}

function eventCard(ev) {
  const kindLabel = { parse: '解析', import: '导入 IR', prompt: '提示词结构化', review: '复核' }[ev.kind] || ev.kind;
  const status = ev.status === 'succeeded' || ev.status === 'ok' ? 'green' : ev.status === 'failed' ? 'red' : 'neutral';
  const icon = status === 'green' ? '✓' : status === 'red' ? '✕' : '·';
  const plan = ev.plan || {};
  const actualBits = [];
  if (ev.kind === 'parse' && ev.actual) { if (ev.actual.backend) actualBits.push(`后端 ${ev.actual.backend_label || ev.actual.backend}`); actualBits.push(`请求 ${ev.actual.tier_requested} → 实际 ${ev.actual.tier_actual || '?'} · parse_mode=${ev.actual.parse_mode || '?'} · 单元格来源 ${ev.actual.cell_source || '无'}`); if (ev.actual.postprocess && (ev.actual.postprocess.requested || []).length) actualBits.push(`多页后处理 ${ev.actual.postprocess.applied ? '已执行' : (ev.actual.postprocess.error ? '失败' : '未执行')}（${(ev.actual.postprocess.requested || []).join('、')}）`); if (ev.actual.elapsed_ms != null) actualBits.push(`耗时 ${fmtMs(ev.actual.elapsed_ms)}`); }
  if (ev.kind === 'import' && ev.actual) actualBits.push(`后端 ${ev.actual.backend_label || ev.actual.backend} · 导入 ${ev.actual.pages ?? '?'} 页 · ${ev.actual.blocks ?? '?'} 块 · ${ev.actual.tables ?? '?'} 表 · ${ev.actual.cells ?? 0} 单元格（不重新识别）`);
  if (ev.kind === 'prompt' && ev.actual) actualBits.push(ev.mode === 'llm' ? `LLM 尝试 ${ev.actual.attempts ?? '?'} 次 · 校验${ev.actual.validation_ok ? '通过' : '未通过'} · 引用核验 ${ev.actual.evidence_verified ?? 0}/${ev.actual.evidence_quotes ?? 0}` : `离线来源 ${ev.actual.evidence ?? 0} 条 · 未解析 ${ev.actual.unresolved ?? 0} 项`);
  if (ev.kind === 'review' && ev.actual) { const s = ev.actual.summary || {}; actualBits.push(`字段 绿${(s.fields || {}).green || 0}/黄${(s.fields || {}).yellow || 0}/红${(s.fields || {}).red || 0} · 主单元格 绿${(s.cells || {}).green || 0}/黄${(s.cells || {}).yellow || 0}/红${(s.cells || {}).red || 0} · 档案 ${ev.actual.profile || ''}`); }
  const planBits = plan.mode || plan.tier || plan.backend
    ? (ev.kind === 'parse'
      ? `${esc(plan.backend_label || plan.backend || 'MinerU')} · ${esc(plan.tier_label || plan.tier || '')}（${plan.uses_vlm ? '使用 VLM' : '不使用 VLM'}）· ${esc(plan.page_range || '')} · ocr_mode=${esc(plan.ocr_mode || '')} → 预计 ${esc(plan.expected_parse_mode || '')}`
      : ev.kind === 'import'
        ? `${esc(plan.backend_label || plan.backend || 'MinerU')} · ${esc(plan.tier_label || plan.tier || '')} · 导入已有 IR（${esc((plan.ir && plan.ir.stats && JSON.stringify(plan.ir.stats)) || '')}）`
        : `${esc(plan.mode === 'llm' ? 'LLM 模式' : '离线模板')} · 上下文预算 ${esc(String((plan.context || {}).budget_chars ?? ''))} 字符 · 实际 ${esc(String((plan.context || {}).total_chars ?? ''))} 字符`)
    : '';
  const devs = ev.deviations || [];
  return `<div class="plan-card">
    <div class="pc-title"><span class="badge ${status} small"><span class="ic">${icon}</span>${esc(kindLabel)}</span><span class="muted small">${esc(fmtTime(ev.at))}</span>${ev.run_id ? `<span class="muted small mono">${esc(ev.run_id)}</span>` : ''}${ev.backend ? backendChip({ backend: ev.backend }) : ''}</div>
    ${actualBits.length ? `<div class="small" style="margin-bottom:4px">${esc(actualBits.join(' · '))}</div>` : ''}
    ${planBits ? `<div class="small muted">方案：${planBits}</div>` : ''}
    ${plan.summary ? `<div class="small" style="white-space:pre-wrap;margin:4px 0">${esc(plan.summary)}</div>` : ''}
    ${devs.length ? `<div class="notice warn small" style="margin-top:4px"><b>偏差/说明：</b><ul class="dev-list">${devs.map((d) => `<li>${esc(d)}</li>`).join('')}</ul></div>` : ''}
    ${(ev.steps || []).length ? `<details class="fold"><summary>步骤与耗时（${ev.steps.length}）</summary>${stepsHtml(ev.steps)}</details>` : ''}
    ${ev.plan && ev.plan.sources ? `<details class="fold"><summary>交叉校验来源</summary><ul class="plan-list small">${ev.plan.sources.map((s) => `<li>${esc(s)}</li>`).join('')}</ul></details>` : ''}
  </div>`;
}

function renderDrawer() {
  const ctx = state.drawer.ctx || {};
  const tabs = drawerTabsFor(ctx);
  if (!tabs.some(([key]) => key === state.drawer.tab)) state.drawer.tab = tabs[0][0];
  $('#drawer-tabs').innerHTML = tabs.map(([key, label]) => `<button data-act="drawer-tab" data-tab="${key}" class="${state.drawer.tab === key ? 'active' : ''}">${esc(label)}</button>`).join('');
  const body = $('#drawer-body');
  const tab = state.drawer.tab;
  if (tab === 'parse') { body.innerHTML = renderLogicSections(state.logic && state.logic.parse); return; }
  if (tab === 'prompt') { body.innerHTML = renderLogicSections(state.logic && state.logic.prompt); return; }
  if (tab === 'review') { body.innerHTML = renderLogicSections(state.logic && state.logic.review); return; }
  if (tab === 'llm') {
    const data = state.llmStatus || {};
    body.innerHTML = `<h3>LLM 接入说明</h3><ul>
      <li>支持任意 OpenAI 兼容 <code>/chat/completions</code> 服务：线上 API 或本地 Ollama（默认 <code>http://127.0.0.1:11434/v1</code>）、LM Studio（<code>http://127.0.0.1:1234/v1</code>）、vLLM 等。</li>
      <li>配置方式：页面 ② 里填写 base_url / model / api_key（仅本次请求使用）；或环境变量 <code>OPENAI_BASE_URL</code>、<code>OPENAI_API_KEY</code>、<code>OPENAI_MODEL</code>（工作台专属覆盖：<code>WORKBENCH_LLM_BASE_URL</code> 等）。</li>
      <li>启动时自动并行探测本机 11434 / 1234 / 8000 / 8080 端口；未探测到时会明确提示，并可用离线模板映射兜底。</li>
      <li>API Key 不写入任务目录、不出现在日志与响应中；任务目录里只记录脱敏后的 base_url 与模型名。</li>
      <li>超时默认 90 秒可调；网络不通/认证失败/模型不存在会给出明确错误，不挂死；JSON 解析或 Schema 校验失败会自动带错误信息重试（默认最多 2 次）。</li>
    </ul>
    <h3>当前探测结果</h3><div class="kv"><dt>是否可用</dt><dd>${data.available ? '是' : '否'}</dd><dt>环境变量</dt><dd>${esc(pretty(data.configured || {}))}</dd></div>
    <h3>探测明细</h3><pre class="raw" style="max-height:40vh">${esc(pretty(data.providers || []))}</pre>`;
    return;
  }
  if (tab === 'log') {
    body.innerHTML = '<h3>任务日志（task.log）</h3><pre id="drawer-log" class="log-pre">加载中…</pre>';
    loadDrawerLog(ctx.taskId);
    return;
  }
  // 本次执行方案
  const taskId = ctx.taskId || state.currentId;
  const planData = state.drawer.planCache[taskId];
  const task = state.tasks.find((t) => t.id === taskId) || state.task;
  if (!planData) { body.innerHTML = '<div class="notice info">加载中或该任务没有执行方案记录。</div>'; return; }
  const plan = planData.plan || {};
  const events = planData.run_log || [];
  const parseActual = planData.parse_actual;
  body.innerHTML = `
    <div class="plan-card">
      <div class="pc-title">📋 解析执行方案 <span class="chip tier">${esc(plan.tier_label || plan.tier || '')}</span><span class="muted small">${esc(fmtTime(plan.created_at))}</span></div>
      <div class="notice info small" style="white-space:pre-wrap">${esc(plan.summary || '')}</div>
      <div class="kv" style="margin-top:8px">
        <dt>识别后端 / 档位</dt><dd><b>${esc(plan.backend_label || plan.backend || 'MinerU')}</b> · ${esc(plan.tier_label || plan.tier || '')}</dd>
        <dt>后端能力</dt><dd>${capabilityBadgesHtml(plan.capabilities)}</dd>
        ${(plan.degradations || []).length ? `<dt>预期降级项</dt><dd><ul class="plan-list small">${plan.degradations.map((d) => `<li>${esc(d)}</li>`).join('')}</ul></dd>` : ''}
        ${postprocessPlanHtml(plan.postprocess)}
        <dt>引擎</dt><dd>${esc((plan.engines || []).join('；'))}${plan.uses_vlm ? ' · 使用 VLM' : ' · 不使用 VLM'}</dd>
        <dt>页码范围</dt><dd>${esc(plan.page_range || '全部页')}</dd>
        <dt>OCR 模式</dt><dd>${esc(plan.ocr_mode || '')} → 预计 ${esc(plan.expected_parse_mode || '')}：${esc(plan.parse_mode_reason || '')}</dd>
        <dt>单元格来源</dt><dd>${esc(plan.cell_path || '')}</dd>
        <dt>输出</dt><dd>${(plan.outputs || []).map(esc).join('；')}</dd>
      </div>
    </div>
    <div class="plan-card">
      <div class="pc-title">⚙ 实际执行对照 ${parseActual ? `<span class="badge ${parseActual.status === 'succeeded' ? 'green' : parseActual.status === 'failed' ? 'red' : 'neutral'} small"><span class="ic">${parseActual.status === 'succeeded' ? '✓' : parseActual.status === 'failed' ? '✕' : '·'}</span>${esc(TASK_STATUS_LABEL[parseActual.status] || parseActual.status || '')}</span>` : ''}</div>
      ${parseActual ? `
        <div class="kv">
          <dt>识别后端</dt><dd><b>${esc(parseActual.actual.backend_label || parseActual.actual.backend || 'MinerU')}</b>${parseActual.actual.capabilities ? ` · 单元格级定位 ${parseActual.actual.capabilities.cell_bbox ? '支持' : '不支持'} · 置信度 ${esc(CONFIDENCE_SAFE(parseActual.actual.capabilities.confidence))}` : ''}</dd>
          <dt>请求 → 实际档位</dt><dd>${esc(parseActual.actual.tier_requested || '')} → <b>${esc(parseActual.actual.tier_actual || '未执行')}</b></dd>
          <dt>实际 parse_mode</dt><dd><b>${esc(parseActual.actual.parse_mode || '—')}</b></dd>
          <dt>页 / 表 / 单元格</dt><dd>${esc(String(parseActual.actual.pages ?? '—'))} 页 · ${esc(String(parseActual.actual.tables ?? '—'))} 表 · ${esc(String(parseActual.actual.cells ?? '—'))} 格（来源 ${esc(parseActual.actual.cell_source || '无')}）</dd>
          <dt>耗时</dt><dd>${fmtMs(parseActual.actual.elapsed_ms)}（排队 ${fmtMs(parseActual.actual.queue_ms || 0)}；解析子进程 ${fmtMs(parseActual.actual.runner_elapsed_ms)}）</dd>
        </div>
        <div class="plan-section"><h4>步骤与耗时</h4>${stepsHtml(parseActual.steps)}</div>
        ${(parseActual.deviations || []).length ? `<div class="notice warn small" style="margin-top:6px"><b>与计划的偏差/说明：</b><ul class="dev-list">${parseActual.deviations.map((d) => `<li>${esc(d)}</li>`).join('')}</ul></div>` : '<div class="notice ok small" style="margin-top:6px">实际执行与计划一致（无偏差）。</div>'}
      ` : `<div class="notice small">${task && task.status === 'planned' ? '任务尚未开始，以下为计划；确认开始后这里会记录实际执行与偏差。' : '暂无解析执行记录。'}</div>`}
    </div>
    ${(plan.logic || []).length ? `<div class="plan-card"><div class="pc-title">🧭 执行逻辑（解析）</div>${renderLogicSections(plan.logic)}</div>` : ''}
    <h3>运行时间线（run_log.json，共 ${events.length} 条）</h3>
    <div class="timeline">${events.length ? events.slice().reverse().map(eventCard).join('') : '<div class="muted small">暂无运行记录</div>'}</div>`;
}

async function loadDrawerLog(taskId) {
  const el = $('#drawer-log');
  if (!el) return;
  try {
    const text = await (await fetch(`/api/tasks/${taskId}/log?tail=400`)).text();
    const box = $('#drawer-log'); if (box) { box.textContent = text || '（暂无日志）'; box.scrollTop = box.scrollHeight; }
  } catch (err) { const box = $('#drawer-log'); if (box) box.textContent = '日志读取失败：' + err.message; }
  const t = state.tasks.find((x) => x.id === taskId);
  if (state.drawer.open && state.drawer.tab === 'log' && t && (t.status === 'running' || t.status === 'queued')) {
    if (state.drawer.logTimer) clearTimeout(state.drawer.logTimer);
    state.drawer.logTimer = setTimeout(async () => {
      if (!state.drawer.open || state.drawer.tab !== 'log') return;
      try { const latest = await api(`/api/tasks/${taskId}`); const idx = state.tasks.findIndex((x) => x.id === taskId); if (idx >= 0) state.tasks[idx] = latest; } catch { /* 忽略 */ }
      loadDrawerLog(taskId);
    }, 1500);
  }
}

// ---------------------------------------------------------------------------
// 统一动作处理
// ---------------------------------------------------------------------------
async function handleAction(act, el, ev) {
  const id = el.dataset.id;
  switch (act) {
    case 'select-task': {
      if (ev && ev.target.closest('[data-act]:not([data-act="select-task"])')) return;
      await selectTask(id);
      return;
    }
    case 'start-task': {
      ev.stopPropagation();
      try {
        await api(`/api/tasks/${id}/start`, { method: 'POST' });
        toast('已开始解析', 'info');
        await loadTasks();
        if (state.currentId === id) { await loadCurrentTask(); } else { await selectTask(id); }
      } catch (err) { toast(err.message, 'error'); }
      return;
    }
    case 'cancel-task': {
      ev.stopPropagation();
      await cancelTask(id);
      return;
    }
    case 'delete-task': {
      ev.stopPropagation();
      if (!confirm('确认删除该任务及其输出目录？此操作不可恢复。')) return;
      try {
        await api(`/api/tasks/${id}`, { method: 'DELETE' });
        if (state.currentId === id) { state.currentId = null; state.task = null; state.view = null; state.review = null; renderWorkspace(); clearPolling(); $('#plan-banner').classList.add('hidden'); }
        await loadTasks();
        toast('任务已删除', 'info');
      } catch (err) { toast(err.message, 'error'); }
      return;
    }
    case 'show-task-plan': {
      ev.stopPropagation();
      await openDrawer('task', { taskId: id || state.currentId });
      return;
    }
    case 'show-log': {
      ev.stopPropagation();
      await openDrawer('log', { taskId: id || state.currentId });
      return;
    }
    case 'remove-pending': {
      state.pendingFiles.splice(Number(el.dataset.idx), 1); renderUploadQueue(); return;
    }
    case 'select-cell': {
      if (ev) ev.stopPropagation();
      selectCell(el.dataset.id); return;
    }
    case 'select-block': {
      if (ev) ev.stopPropagation();
      if (state.selectedBlockId === el.dataset.id) { state.selectedBlockId = null; state.selectedCellId = null; if (state.activeTab === 'locate') withScrollPreservedSync('#tab-locate', () => renderLocate()); return; }
      selectBlock(el.dataset.id); return;
    }
    case 'content-mode-set': { state.contentMode = el.dataset.mode || 'all'; if (state.contentMode === 'blocks') { state.showTables = false; state.showCells = false; state.showBlocks = true; } state.tabScroll.locate = null; renderLocate(); return; }
    case 'copy-visible-blocks': {
      const { filtered } = filteredBlocksForList();
      const lines = filtered.map((b) => `[${b.block_id}] (${b.type_label || b.type}${b.sub_type ? '/' + b.sub_type : ''}, p${b.page_idx}${b.bbox ? ', bbox=' + b.bbox.map((v) => Number(v).toFixed(4)).join(',') : ''}) ${b.text || ''}`);
      await copyText(lines.join('\n')); return;
    }
    case 'prev-page': { changePage(-1); return; }
    case 'next-page': { changePage(1); return; }
    case 'filter-table': {
      const table = el.dataset.table;
      state.tableFilter = table; state.tabScroll.locate = null;
      if (table !== 'all') { const t = (state.view.tables || []).find((x) => String(x.table_index) === String(table)); if (t) { state.pageIdx = t.page_idx; state.tablePanelKey = `${t.page_idx}:${t.table_index}`; } }
      renderLocate(); return;
    }
    case 'open-overlay': {
      const page = state.pageIdx;
      const table = state.tableFilter || 'all';
      const statuses = state.review ? 1 : 0;
      const url = `/api/tasks/${state.currentId}/overlay/${page}.png?table=${encodeURIComponent(table)}&statuses=${statuses}&mode=${encodeURIComponent(state.contentMode || 'all')}&save=1`;
      window.open(url, '_blank', 'noopener');
      setTimeout(() => refreshArtifacts(), 1200);
      toast('已生成叠加图 PNG（保存在任务目录 overlays/，亦可在下载菜单查看）', 'info', 3200);
      return;
    }
    case 'copy-text': { await copyText(el.dataset.text || ''); return; }
    case 'copy-table-tsv': { await copyTable(el.dataset.key, 'tsv'); return; }
    case 'copy-table-html': { await copyTable(el.dataset.key, 'html'); return; }
    case 'prompt-mode': {
      const mode = el.dataset.mode;
      state.promptForm.mode = mode;
      $$('#prompt-mode-seg button').forEach((b) => b.classList.toggle('active', b.dataset.mode === mode));
      updatePromptModeUI();
      if (state.promptFormTaskId === state.currentId) renderPromptResult();
      return;
    }
    case 'preset': {
      applyPreset(el.dataset.preset); return;
    }
    case 'gen-template': { await generateTemplate(); return; }
    case 'test-llm': { await testLlmConnection(); return; }
    case 'run-prompt': { await runPrompt(); return; }
    case 'format-json': {
      const ta = $('#prompt-editor'); if (!ta) return;
      try { ta.value = pretty(JSON.parse(ta.value)); state.promptEditorText = ta.value; toast('已格式化', 'info', 1200); } catch (e) { toast('JSON 格式错误：' + e.message, 'error'); }
      return;
    }
    case 'copy-json': { const ta = $('#prompt-editor'); await copyText(ta ? ta.value : ''); return; }
    case 'save-structured': { await saveStructuredEdit(); return; }
    case 'load-run': { await loadRunAndShow(el.dataset.run, false); return; }
    case 'rerun-from-run': { ev.stopPropagation(); await loadRunAndShow(el.dataset.run, true); return; }
    case 'goto-prompt': { switchTab('prompt'); return; }
    case 'run-review': { await runReview(); return; }
    case 'run-review-rules': { state.rulesDirty = true; await runReview(); return; }
    case 'review-logic': { await openDrawer('review', { scope: 'global' }); return; }
    case 'rules-default': {
      state.rulesText = pretty(state.rulesDefault || {}); state.rulesDirty = false;
      const ta = $('#review-rules-text'); if (ta) ta.value = state.rulesText;
      toast('已恢复默认规则配置', 'info'); return;
    }
    case 'field-filter': { state.fieldFilter = el.dataset.filter; state.tabScroll.review = null; renderReviewSummaryAndBody(); return; }
    case 'field-confirm': { await fieldDecision('confirmed', el.dataset.path); return; }
    case 'field-flag': { await fieldDecision('flagged', el.dataset.path); return; }
    case 'field-reset': { await fieldDecision('reset', el.dataset.path); return; }
    case 'field-edit-start': { await fieldDecision('edit-start', el.dataset.path); return; }
    case 'field-edit-cancel': { await fieldDecision('edit-cancel', ''); return; }
    case 'field-edit-save': { await fieldDecision('modified', el.dataset.path); return; }
    case 'cell-confirm': { await cellDecision('confirmed', el.dataset.key); return; }
    case 'cell-flag': { await cellDecision('flagged', el.dataset.key); return; }
    case 'cell-reset': { await cellDecision('reset', el.dataset.key); return; }
    case 'cell-edit-start': { await cellDecision('edit-start', el.dataset.key); return; }
    case 'cell-edit-cancel': { await cellDecision('edit-cancel', ''); return; }
    case 'cell-edit-save': { await cellDecision('modified', el.dataset.key); return; }
    case 'block-bucket': { state.blockBucket = el.dataset.bucket; state.blockReviewType = 'all'; state.tabScroll.review = null; renderReviewSummaryAndBody(); return; }
    case 'block-review-filter': { state.blockReviewFilter = el.dataset.filter; state.tabScroll.review = null; renderReviewSummaryAndBody(); return; }
    case 'block-confirm': { await blockDecision('confirmed', el.dataset.key); return; }
    case 'block-flag': { await blockDecision('flagged', el.dataset.key); return; }
    case 'block-reset': { await blockDecision('reset', el.dataset.key); return; }
    case 'block-edit-start': { await blockDecision('edit-start', el.dataset.key); return; }
    case 'block-edit-cancel': { await blockDecision('edit-cancel', ''); return; }
    case 'block-edit-save': { await blockDecision('modified', el.dataset.key); return; }
    case 'locate-diff-block': { focusBlock(el.dataset.block, Number(el.dataset.page)); return; }
    case 'locate-diff-refblock': { focusBlockInTask(el.dataset.task || '', el.dataset.block, Number(el.dataset.page)); return; }
    case 'review-bucket': { state.reviewBucket = el.dataset.bucket; state.cellTableFilter = 'all'; state.tabScroll.review = null; renderReviewSummaryAndBody(); return; }
    case 'cell-filter': { state.cellFilter = el.dataset.filter; state.tabScroll.review = null; renderReviewSummaryAndBody(); return; }
    case 'loc-jump': {
      const m = { page_idx: el.dataset.page != null ? Number(el.dataset.page) : null, origin: el.dataset.origin || '', cell_id: el.dataset.cell || '', block_id: el.dataset.block || '', table_index: el.dataset.table != null ? el.dataset.table : null, row: el.dataset.row != null ? Number(el.dataset.row) : null, col: el.dataset.col != null ? Number(el.dataset.col) : null };
      const owner = el.dataset.task || '';
      jumpToLocation(m, owner); return;
    }
    case 'locate-diff-cell': {
      // 在主任务页图上按 table + row/col 定位（优先找对应单元格 id）
      const pageIdx = Number(el.dataset.page); const table = el.dataset.table; const row = Number(el.dataset.row); const col = Number(el.dataset.col);
      if (!cellBboxSupported()) { state.pageIdx = pageIdx; state.tableFilter = String(table); state.tablePanelKey = `${pageIdx}:${table}`; state.tabScroll.locate = null; switchTab('locate'); toast('该后端不提供单元格级坐标，已切到对应表格（块级/HTML 只读浏览）', 'info'); return; }
      const cell = ((state.view && state.view.cells) || []).find((c) => c.page_idx === pageIdx && String(c.table_index) === String(table) && c.row === row && c.col === col);
      if (cell) focusCell(cell.id, pageIdx, table); else { state.pageIdx = pageIdx; state.tableFilter = String(table); switchTab('locate'); toast('主任务该位置没有单元格块（仅整表 HTML），已切到对应表格', 'info'); }
      return;
    }
    case 'md-mode': { state.mdMode = el.dataset.mode; $$('[data-act="md-mode"]').forEach((b) => b.classList.toggle('active', b.dataset.mode === state.mdMode)); const box = $('#md-preview-box'); if (box) box.innerHTML = renderMarkdownBox(); return; }
    case 'drawer-tab': { state.drawer.tab = el.dataset.tab; if (state.drawer.tab === 'task' && state.drawer.ctx && state.drawer.ctx.taskId) { try { state.drawer.planCache[state.drawer.ctx.taskId] = await api(`/api/tasks/${state.drawer.ctx.taskId}/plan`); } catch { /* 忽略 */ } } renderDrawer(); return; }
    default: break;
  }
}

async function handleChange(kind, el) {
  switch (kind) {
    case 'table-panel': { state.tablePanelKey = el.value; const [p, t] = el.value.split(':'); state.pageIdx = Number(p); const tb = (state.view.tables || []).find((x) => `${x.page_idx}:${x.table_index}` === el.value); if (tb) state.tablePanelKey = `${tb.page_idx}:${tb.table_index}`; state.tabScroll.locate = null; renderLocate(); return; }
    case 'page-select': { state.pageIdx = Number(el.value); state.selectedCellId = null; state.selectedBlockId = null; state.tabScroll.locate = null; renderLocate(); return; }
    case 'content-mode': { state.tabScroll.locate = null;
      state.contentMode = (el.value === 'cells' && !cellBboxSupported()) ? 'all' : el.value;
      if (state.contentMode === 'all') { state.showTables = true; state.showCells = true; state.showBlocks = true; }
      else if (state.contentMode === 'cells') { state.showTables = true; state.showCells = true; state.showBlocks = false; }
      else if (state.contentMode === 'blocks') { state.showTables = false; state.showCells = false; state.showBlocks = true; }
      state.tabScroll.locate = null;
      renderLocate(); return;
    }
    case 'toggle-blocks': { state.showBlocks = el.checked; if (el.checked && state.contentMode === 'cells') state.contentMode = 'all'; state.tabScroll.locate = null; renderLocate(); return; }
    case 'block-page-filter': { state.blockPageFilter = el.value; refreshBlockList(); return; }
    case 'block-type-filter': { state.blockTypeFilter = el.value; refreshBlockList(); return; }
    case 'block-status-filter': { state.blockStatusFilter = el.value; refreshBlockList(); return; }
    case 'table-filter': { state.tableFilter = el.value; if (el.value !== 'all') { const t = (state.view.tables || []).find((x) => String(x.table_index) === String(el.value)); if (t) { state.pageIdx = t.page_idx; state.tablePanelKey = `${t.page_idx}:${t.table_index}`; } } state.tabScroll.locate = null; renderLocate(); return; }
    case 'toggle-tables': { state.showTables = el.checked; if (el.checked && state.contentMode === 'blocks') state.contentMode = 'all'; state.tabScroll.locate = null; renderLocate(); return; }
    case 'toggle-cells': { if (!cellBboxSupported()) return; state.showCells = el.checked; if (el.checked && state.contentMode === 'blocks') state.contentMode = 'all'; state.tabScroll.locate = null; renderLocate(); return; }
    case 'toggle-status-color': { state.colorByStatus = el.checked; state.tabScroll.locate = null; renderLocate(); return; }
    case 'zoom': { state.zoom = Number(el.value) / 100; state.tabScroll.locate = null; renderLocate(); return; }
    case 'pf-profile': { state.promptForm.profile = el.value; state.promptForm.profileTouched = true; return; }
    case 'review-reference': { state.referenceId = el.value; return; }
    case 'review-profile': { state.profile = el.value; return; }
    case 'review-reviewer': { state.reviewer = el.value; localStorage.setItem('wf.reviewer', el.value); return; }
    case 'cell-table-filter': { state.cellTableFilter = el.value; state.tabScroll.review = null; renderReviewSummaryAndBody(); return; }
    case 'block-review-type': { state.blockReviewType = el.value; state.tabScroll.review = null; renderReviewSummaryAndBody(); return; }
    default: break;
  }
}

function handleInput(kind, el) {
  switch (kind) {
    case 'pf': {
      const field = el.dataset.field;
      if (field === 'maxAttempts') state.promptForm.maxAttempts = Number(el.value) || 2;
      else state.promptForm[field] = el.value;
      if (field === 'prompt' || field === 'example' || field === 'schema') { const hint = $('#pf-run-hint'); if (hint && state.promptForm.mode === 'llm') updatePromptModeUI(); }
      return;
    }
    case 'pf-llm': state.promptForm.llm[el.dataset.field] = el.value; return;
    case 'pf-ctx': {
      const field = el.dataset.field;
      if (field === 'max_chars') state.promptForm.context.max_chars = Math.max(1500, Math.min(60000, Number(el.value) || 12000));
      else state.promptForm.context[field] = el.checked;
      return;
    }
    case 'prompt-editor': { state.promptEditorText = el.value; state.promptEditorDirty = true; return; }
    case 'rules': { state.rulesText = el.value; state.rulesDirty = true; return; }
    case 'field-search': { state.fieldSearch = el.value; state.tabScroll.review = null; const pos = el.selectionStart; renderReviewSummaryAndBody(); const again = document.querySelector('[data-input="field-search"]'); if (again) { again.focus(); try { again.setSelectionRange(pos, pos); } catch { /* 忽略 */ } } return; }
    case 'cell-search': { state.cellSearch = el.value; state.tabScroll.review = null; const pos = el.selectionStart; renderReviewSummaryAndBody(); const again = document.querySelector('[data-input="cell-search"]'); if (again) { again.focus(); try { again.setSelectionRange(pos, pos); } catch { /* 忽略 */ } } return; }
    case 'block-search': { state.blockSearch = el.value; const pos = el.selectionStart; refreshBlockList(); const again = document.querySelector('[data-input="block-search"]'); if (again) { again.focus(); try { again.setSelectionRange(pos, pos); } catch { /* 忽略 */ } } return; }
    case 'block-review-search': { state.blockReviewSearch = el.value; state.tabScroll.review = null; const pos = el.selectionStart; renderReviewSummaryAndBody(); const again = document.querySelector('[data-input="block-review-search"]'); if (again) { again.focus(); try { again.setSelectionRange(pos, pos); } catch { /* 忽略 */ } } return; }
    default: break;
  }
}

async function cancelTask(id) {
  if (!id) return;
  try {
    await api(`/api/tasks/${id}/cancel`, { method: 'POST' });
    toast('已请求取消任务', 'info');
    await loadTasks();
    if (state.currentId === id) {
      clearPolling();
      const task = await api(`/api/tasks/${id}`);
      state.task = task;
      renderWorkspace();
    }
  } catch (err) { toast(err.message, 'error'); }
}

function changePage(delta) {
  if (!state.view || !state.view.pages) return;
  const pages = state.view.pages;
  const idx = pages.findIndex((p) => p.page_idx === state.pageIdx);
  const next = pages[Math.max(0, Math.min(pages.length - 1, (idx < 0 ? 0 : idx) + delta))];
  if (next && next.page_idx !== state.pageIdx) { state.pageIdx = next.page_idx; state.selectedCellId = null; state.selectedBlockId = null; state.tabScroll.locate = null; renderLocate(); }
}

function applyPreset(name) {
  const f = state.promptForm;
  if (name === 'clear') {
    f.prompt = ''; f.example = ''; f.schema = ''; f.template = ''; f.templateNotes = [];
  } else if (PRESETS[name]) {
    f.prompt = PRESETS[name].prompt;
    f.example = pretty(PRESETS[name].example);
    f.schema = '';
    f.template = PRESETS[name].template ? pretty(PRESETS[name].template) : '';
    f.templateNotes = [];
  }
  const p = $('#pf-prompt'); const ex = $('#pf-example'); const sc = $('#pf-schema'); const tp = $('#pf-template');
  if (p) p.value = f.prompt; if (ex) ex.value = f.example; if (sc) sc.value = f.schema; if (tp) tp.value = f.template;
}

async function focusCellInTask(taskId, cellId, pageIdx, tableIndex) {
  if (!taskId || taskId === state.currentId) { focusCell(cellId, pageIdx, tableIndex); return; }
  if (!state.tasks.some((t) => t.id === taskId)) { toast('所属任务已不存在', 'warn'); return; }
  saveTabScrollFor(state.activeTab);
  state.pendingFocus = { cellId, pageIdx, tableIndex };
  state.activeTab = 'locate';
  $$('#tabs .tab').forEach((el) => el.classList.toggle('active', el.dataset.tab === 'locate'));
  toast('正在切换到所属任务并定位…', 'info', 1800);
  await selectTask(taskId);
}

function applyPendingFocus() {
  if (state.pendingFocusBlock && state.blocksView) {
    const fb = state.pendingFocusBlock; state.pendingFocusBlock = null;
    const block = (state.blocksView.blocks || []).find((b) => b.block_id === fb.blockId);
    if (block) {
      state.selectedBlockId = block.block_id; state.selectedCellId = null;
      state.pageIdx = fb.pageIdx != null ? fb.pageIdx : block.page_idx;
      state.contentMode = 'all'; state.showBlocks = true;
    }
  }
  if (!state.pendingFocus || !state.view) return;
  const f = state.pendingFocus; state.pendingFocus = null;
  const cell = (state.view.cells || []).find((c) => c.id === f.cellId);
  if (cell) {
    state.selectedCellId = cell.id; state.selectedBlockId = null;
    state.pageIdx = f.pageIdx != null ? f.pageIdx : cell.page_idx;
    state.tablePanelKey = `${cell.page_idx}:${cell.table_index}`;
    state.tableFilter = 'all';
  } else if (f.pageIdx != null) {
    state.pageIdx = f.pageIdx;
    if (f.tableIndex != null) state.tableFilter = String(f.tableIndex);
  }
}

function jumpToLocation(m, ownerTaskId) {
  if (m.page_idx == null) { toast('该证据没有可定位的页/坐标（例如来自 Markdown 全文）', 'info'); return; }
  if (m.cell_id) { focusCellInTask(ownerTaskId, m.cell_id, m.page_idx, m.table_index); return; }
  if (m.block_id) { focusBlockInTask(ownerTaskId, m.block_id, m.page_idx); return; }
  // 没有 cell_id / block_id：跳到页图并把对应表格设为筛选
  state.pageIdx = m.page_idx;
  if (m.table_index != null) state.tableFilter = String(m.table_index); else state.tableFilter = 'all';
  state.selectedCellId = null; state.selectedBlockId = null;
  switchTab('locate');
  toast('已跳到对应页（该来源没有独立单元格块，按页/表定位）', 'info', 2200);
}

function computeTableGrid(table) {
  const cells = table.has_cells ? (table.cells || []) : (table.html_cells || []);
  const rowsN = table.rows || table.html_rows || 0; const colsN = table.cols || table.html_cols || 0;
  const grid = Array.from({ length: rowsN }, () => Array(colsN).fill(null));
  for (const gc of cells) {
    const r = gc.row; const c = gc.col; if (r == null || c == null) continue;
    if (r < rowsN && c < colsN) grid[r][c] = gc;
    for (let dr = 0; dr < (gc.row_span || 1); dr += 1) for (let dc = 0; dc < (gc.col_span || 1); dc += 1) { if ((dr || dc) && r + dr < rowsN && c + dc < colsN) grid[r + dr][c + dc] = { __covered: true }; }
  }
  return { grid, rowsN, colsN, cells };
}

async function copyTable(key, fmt) {
  const view = state.view;
  if (!view) return;
  const table = (view.tables || []).find((t) => `${t.page_idx}:${t.table_index}` === key);
  if (!table) { toast('未找到表格', 'warn'); return; }
  if (fmt === 'html') { await copyText(table.html || ''); return; }
  const { grid, rowsN, colsN } = computeTableGrid(table);
  if (rowsN <= 0 || colsN <= 0) { toast('该表格行列数未知，请使用「复制 HTML」', 'warn'); return; }
  const lines = [];
  for (let r = 0; r < rowsN; r += 1) {
    const cells = [];
    for (let c = 0; c < colsN; c += 1) {
      const gc = grid[r][c];
      if (!gc || gc.__covered) { cells.push(''); continue; }
      cells.push(String(gc.text || '').replace(/\t/g, ' ').replace(/\r?\n/g, ' '));
    }
    lines.push(cells.join('\t'));
  }
  await copyText(lines.join('\n'));
}

// ---------------------------------------------------------------------------
// 启动
// ---------------------------------------------------------------------------
document.addEventListener('DOMContentLoaded', () => { init().catch((err) => { console.error(err); toast('初始化失败：' + err.message, 'error', 6000); }); });
