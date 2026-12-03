/* OCR System — app.js */
"use strict";

// When opened as file:// the browser can't resolve relative /api paths.
// Auto-detect and prefix with the local server origin.
const API_BASE = location.protocol === "file:" ? "http://localhost:8080" : "";

// ============================================================
// Sidebar navigation
// ============================================================
(function initSidebar() {
  const appShell = document.querySelector('.app-shell');
  const toggleBtn = document.getElementById('sidebarToggleBtn');
  const mainArea = document.querySelector('.main-area');

  if (appShell) {
    try {
      if (window.innerWidth > 1024 && localStorage.getItem('ocr_sidebar_collapsed') === '1') {
        appShell.classList.add('sidebar-collapsed');
      }
    } catch {}
  }

  toggleBtn?.addEventListener('click', () => {
    if (!appShell) return;
    if (window.innerWidth <= 1024 && window.innerWidth > 768) {
      appShell.classList.toggle('sidebar-expanded');
    } else {
      const collapsed = appShell.classList.toggle('sidebar-collapsed');
      try { localStorage.setItem('ocr_sidebar_collapsed', collapsed ? '1' : '0'); } catch {}
    }
  });

  document.querySelectorAll('.nav-item').forEach(btn => {
    btn.addEventListener('click', () => {
      const target = btn.dataset.view;
      document.querySelectorAll('.nav-item').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      document.querySelectorAll('.view').forEach(v => v.classList.add('hidden'));
      const view = document.getElementById('view' + target.charAt(0).toUpperCase() + target.slice(1));
      if (view) view.classList.remove('hidden');
      appShell?.classList.remove('sidebar-expanded');
      if (mainArea) mainArea.scrollTop = 0;
      if (target === 'order') initOrderView();
      if (target === 'send') initSendView();
      if (target === 'clients') initClientsView();
    });
  });

})();

// ============================================================
// Send Order view — send saved order_items_<client>
// Columns adapt to each client's heading format.
// ============================================================
let _sendLoaded = false;
let _sendClients = [];
let _sendCounts = {};
let _sendItems = [];
let _sendColumns = [];
let _sendSelectedItemIds = new Set();
let _sendUserPickedClient = false;

function _sendSelectedPendingJobIds() {
  const jobs = new Set();
  _sendItems.forEach(it => {
    if (!it.sent_at && it.id != null && _sendSelectedItemIds.has(Number(it.id)) && it.job_id) {
      jobs.add(it.job_id);
    }
  });
  return Array.from(jobs);
}

function _sendColSpan() {
  // checkbox + No. + dynamic cols + actions
  return 3 + (_sendColumns.length || 1);
}

function _sendCountFor(code, status) {
  const c = _sendCounts[code];
  if (!c) return 0;
  if (status === 'sent') return Number(c.sent || 0);
  if (status === 'all') return Number(c.total || 0);
  return Number(c.pending || 0);
}

function _pickBestSendClient(currentCode, status) {
  const hasCode = code => _sendClients.some(c => c.code === code);
  if (_sendUserPickedClient && currentCode && hasCode(currentCode)) {
    return currentCode;
  }
  if (currentCode && hasCode(currentCode) && _sendCountFor(currentCode, status) > 0) {
    return currentCode;
  }
  const withStatus = _sendClients.filter(c => _sendCountFor(c.code, status) > 0);
  if (withStatus.length) {
    const pref = withStatus.find(c => c.code === 'haibukiya') || withStatus[0];
    return pref.code;
  }
  const withAny = _sendClients.filter(c => _sendCountFor(c.code, 'all') > 0);
  if (withAny.length) {
    const pref = withAny.find(c => c.code === 'haibukiya') || withAny[0];
    return pref.code;
  }
  const fallback = _sendClients.find(c => c.code === 'haibukiya') || _sendClients[0];
  return fallback ? fallback.code : '';
}

function _renderSendClientOptions(selectedCode, status) {
  const sel = document.getElementById('sendClientFilter');
  if (!sel) return;
  sel.innerHTML = '<option value="">取引先を選択…</option>' +
    _sendClients.map(c => {
      const cnt = _sendCountFor(c.code, status);
      const badge = cnt > 0 ? ` (${cnt}件)` : '';
      return `<option value="${esc(c.code)}" data-id="${c.id}">${esc(c.name_ja)}${c.name_en ? ' / ' + esc(c.name_en) : ''}${badge}</option>`;
    }).join('');
  if (selectedCode) sel.value = selectedCode;
}

async function refreshSendView() {
  const sel = document.getElementById('sendClientFilter');
  const prevCode = sel?.value || '';
  const status = document.getElementById('sendStatusFilter')?.value || 'pending';
  const tbody = document.getElementById('sendSheetBody');
  if (!_sendLoaded && tbody) {
    tbody.innerHTML = `<tr><td colspan="${_sendColSpan()}" class="sheet-loading">読み込み中…</td></tr>`;
  }
  _sendLoaded = true;
  try {
    const [clientsRes, countsRes] = await Promise.all([
      dbFetch('/api/db/clients'),
      dbFetch('/api/db/order-items/counts'),
    ]);
    _sendClients = clientsRes.ok ? await clientsRes.json() : [];
    _sendCounts = countsRes.ok ? await countsRes.json() : {};
  } catch {
    _sendClients = _sendClients || [];
    _sendCounts = _sendCounts || {};
  }
  const nextCode = _pickBestSendClient(prevCode, status);
  _renderSendClientOptions(nextCode, status);
  await loadSendItems();
}

async function initSendView() {
  await refreshSendView();
}

async function loadSendItems() {
  const code = document.getElementById('sendClientFilter')?.value || '';
  const status = document.getElementById('sendStatusFilter')?.value || 'pending';
  const tbody = document.getElementById('sendSheetBody');
  const countEl = document.getElementById('sendRowCount');
  const sendBtn = document.getElementById('sendOrderBtn');
  _sendSelectedItemIds.clear();
  updateSendBulkUI();
  if (!code) {
    _sendColumns = [];
    _sendItems = [];
    _renderSendHeader();
    if (tbody) tbody.innerHTML = `<tr><td colspan="${_sendColSpan()}" class="sheet-empty">取引先を選択してください。</td></tr>`;
    if (countEl) countEl.textContent = '0 件';
    if (sendBtn) sendBtn.disabled = true;
    return;
  }
  if (tbody) tbody.innerHTML = `<tr><td colspan="${_sendColSpan()}" class="sheet-loading">読み込み中…</td></tr>`;
  try {
    const res = await dbFetch(
      `/api/db/order-items?client_code=${encodeURIComponent(code)}&status=${encodeURIComponent(status)}&limit=500`
    );
    if (!res.ok) throw new Error('読み込みに失敗しました');
    const payload = await res.json();
    // Backward compatible: array OR {columns, items}
    if (Array.isArray(payload)) {
      _sendItems = payload;
      _sendColumns = _fallbackSendColumns(code);
    } else {
      _sendItems = Array.isArray(payload.items) ? payload.items : [];
      _sendColumns = Array.isArray(payload.columns) && payload.columns.length
        ? payload.columns
        : _fallbackSendColumns(code);
    }
  } catch (e) {
    _sendItems = [];
    _sendColumns = _fallbackSendColumns(code);
    _renderSendHeader();
    if (tbody) tbody.innerHTML = `<tr><td colspan="${_sendColSpan()}" class="sheet-empty">${esc(e.message || 'エラー')}</td></tr>`;
    if (countEl) countEl.textContent = '0 件';
    return;
  }
  renderSendSheet();
}

function _fallbackSendColumns(code) {
  const client = _sendClients.find(c => c.code === code);
  if (code === 'haibukiya' || code === 'national') {
    return [
      { key: 'item_name', label: '品目' },
      { key: 'origin', label: '産地' },
      { key: 'cultivation', label: '栽培区分' },
      { key: 'spec_pack', label: '規格・入数' },
      { key: 'price_per_pack', label: '単価/p（税別）' },
      { key: 'price_per_case', label: '単価/cs' },
      { key: 'jan_code', label: 'JANコード' },
      { key: 'remarks', label: '備考' },
      { key: 'week_start', label: '週開始' },
      { key: 'daily_qty', label: '数量(日別)', format: 'daily_qty' },
    ];
  }
  const raw = (client && client.heading_columns) || '';
  const parts = String(raw).split(/[,、\n\t|]+/).map(s => s.trim()).filter(Boolean);
  if (parts.length) return parts.map(h => ({ key: h, label: h }));
  return [{ key: 'item_name', label: '品目' }, { key: '商品名', label: '商品名' }];
}

function _formatDailyQty(daily) {
  if (!daily) return '—';
  let arr = daily;
  if (typeof daily === 'string') {
    try { arr = JSON.parse(daily); } catch { return esc(daily); }
  }
  if (!Array.isArray(arr) || !arr.length) return '—';
  return arr
    .filter(d => d && (d.qty != null || d.change_qty != null))
    .map(d => {
      const day = (d.date || '').slice(5).replace('-', '/');
      const wd = d.weekday ? `(${d.weekday})` : '';
      const q = d.qty != null ? d.qty : '';
      const ch = d.change_qty != null ? `→${d.change_qty}` : '';
      return `${day}${wd}:${q}${ch}`;
    })
    .join(' / ') || '—';
}

function _sendCellValue(it, col) {
  const key = col.key;
  let v = it[key];
  if ((v == null || v === '') && key === 'item_name') {
    v = it['品目'] || it['商品名'] || it['品名'];
  }
  if (col.format === 'daily_qty') return _formatDailyQty(v);
  if (v != null && typeof v === 'object') {
    try { return esc(JSON.stringify(v)); } catch { return '—'; }
  }
  if (v == null || v === '') return '—';
  return esc(String(v));
}

function _renderSendHeader() {
  const thead = document.querySelector('#sendSheet thead tr');
  if (!thead) return;
  const cols = _sendColumns || [];
  thead.innerHTML =
    `<th style="width:32px"><input type="checkbox" id="sendSelectAll" title="すべて選択"></th>` +
    `<th style="width:40px">No.</th>` +
    cols.map(c => `<th title="${esc(c.key)}">${esc(c.label || c.key)}</th>`).join('') +
    `<th class="send-col-actions" style="width:64px;text-align:center">操作</th>`;
  document.getElementById('sendSelectAll')?.addEventListener('change', e => {
    const on = !!e.target.checked;
    _sendItems.forEach(it => {
      if (it.id == null) return;
      const id = Number(it.id);
      if (on) _sendSelectedItemIds.add(id);
      else _sendSelectedItemIds.delete(id);
    });
    renderSendSheet();
  });
}

function renderSendSheet() {
  _renderSendHeader();
  const tbody = document.getElementById('sendSheetBody');
  const countEl = document.getElementById('sendRowCount');
  const span = _sendColSpan();
  if (countEl) countEl.textContent = `${_sendItems.length} 件`;
  if (!tbody) return;
  if (!_sendItems.length) {
    const curCode = document.getElementById('sendClientFilter')?.value || '';
    const status = document.getElementById('sendStatusFilter')?.value || 'pending';
    const others = _sendClients.filter(c => c.code !== curCode && _sendCountFor(c.code, status) > 0);
    if (others.length) {
      const chips = others.map(c => {
        const cnt = _sendCountFor(c.code, status);
        return `<button type="button" class="btn-sm send-jump-client" data-code="${esc(c.code)}" style="margin-left:6px">${esc(c.name_ja)} (${cnt}件)</button>`;
      }).join('');
      tbody.innerHTML = `<tr><td colspan="${span}" class="sheet-empty">この取引先には明細がありません。他の取引先にデータがあります：${chips}</td></tr>`;
      tbody.querySelectorAll('.send-jump-client').forEach(btn => {
        btn.addEventListener('click', () => {
          const sel = document.getElementById('sendClientFilter');
          if (sel) sel.value = btn.dataset.code || '';
          _sendUserPickedClient = true;
          _sendSelectedItemIds.clear();
          loadSendItems();
        });
      });
    } else {
      tbody.innerHTML = `<tr><td colspan="${span}" class="sheet-empty">明細がありません。</td></tr>`;
    }
    updateSendBulkUI();
    return;
  }
  const cols = _sendColumns || [];
  tbody.innerHTML = _sendItems.map((it, idx) => {
    const jobId = it.job_id || '';
    const itemId = it.id != null ? Number(it.id) : 0;
    const checked = itemId && _sendSelectedItemIds.has(itemId) ? 'checked' : '';
    const dataCells = cols.map(c => {
      const cls = c.format === 'daily_qty' ? ' style="font-size:11px;white-space:nowrap"' : '';
      return `<td${cls}>${_sendCellValue(it, c)}</td>`;
    }).join('');
    return `<tr data-job-id="${esc(jobId)}" data-item-id="${itemId}">
      <td class="col-check"><input type="checkbox" class="send-row-chk" data-item-id="${itemId}" data-job-id="${esc(jobId)}" ${checked} /></td>
      <td class="col-no">${idx + 1}</td>
      ${dataCells}
      <td class="send-col-actions" style="text-align:center">
        <button type="button" class="order-del-btn send-row-del-btn" data-item-id="${itemId}" title="この明細を削除">🗑</button>
      </td>
    </tr>`;
  }).join('');

  tbody.querySelectorAll('.send-row-chk').forEach(chk => {
    chk.addEventListener('change', () => {
      const id = Number(chk.dataset.itemId || 0);
      if (!id) return;
      if (chk.checked) _sendSelectedItemIds.add(id);
      else _sendSelectedItemIds.delete(id);
      updateSendBulkUI();
    });
  });
  tbody.querySelectorAll('.send-row-del-btn').forEach(btn => {
    btn.addEventListener('click', async e => {
      e.stopPropagation();
      const itemId = Number(btn.dataset.itemId || 0);
      const code = document.getElementById('sendClientFilter')?.value || '';
      if (!code || !itemId) return;
      if (!(await showConfirmToast('この明細を削除しますか？\n（発注一覧・取引先マスタには影響しません）'))) return;
      btn.disabled = true;
      try {
        const r = await dbFetch('/api/db/order-items/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ client_code: code, item_ids: [itemId] }),
        });
        const body = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(body.detail || '削除に失敗しました');
        _sendSelectedItemIds.delete(itemId);
        showToast('明細を削除しました');
        await refreshSendView();
      } catch (err) {
        showToast('削除失敗: ' + err.message, true);
        btn.disabled = false;
      }
    });
  });
  updateSendBulkUI();
}

function updateSendBulkUI() {
  const bar = document.getElementById('sendBulkBar');
  const count = document.getElementById('sendBulkCount');
  const sendBtn = document.getElementById('sendOrderBtn');
  const n = _sendSelectedItemIds.size;
  const pendingJobs = _sendSelectedPendingJobIds();
  if (count) count.textContent = String(n);
  if (bar) bar.classList.toggle('hidden', n === 0);
  if (sendBtn) sendBtn.disabled = pendingJobs.length === 0;
  const selectAll = document.getElementById('sendSelectAll');
  if (selectAll) {
    const selectable = _sendItems.filter(it => it.id != null);
    const checkedCount = selectable.filter(it => _sendSelectedItemIds.has(Number(it.id))).length;
    selectAll.checked = selectable.length > 0 && checkedCount === selectable.length;
    selectAll.indeterminate = checkedCount > 0 && checkedCount < selectable.length;
  }
}

document.getElementById('sendClientFilter')?.addEventListener('change', () => {
  _sendUserPickedClient = true;
  _sendSelectedItemIds.clear();
  loadSendItems();
});
document.getElementById('sendStatusFilter')?.addEventListener('change', () => {
  _sendSelectedItemIds.clear();
  const sel = document.getElementById('sendClientFilter');
  const status = document.getElementById('sendStatusFilter')?.value || 'pending';
  const nextCode = _pickBestSendClient(sel?.value || '', status);
  _renderSendClientOptions(nextCode, status);
  loadSendItems();
});
document.getElementById('sendRefreshBtn')?.addEventListener('click', () => refreshSendView());
document.getElementById('sendBulkClearBtn')?.addEventListener('click', () => {
  _sendSelectedItemIds.clear();
  renderSendSheet();
});
document.getElementById('sendBulkDeleteBtn')?.addEventListener('click', async () => {
  const sel = document.getElementById('sendClientFilter');
  const code = sel?.value || '';
  const itemIds = Array.from(_sendSelectedItemIds);
  if (!code || !itemIds.length) {
    showToast('削除対象を選択してください', true);
    return;
  }
  if (!(await showConfirmToast(`選択した ${itemIds.length} 件の明細を削除しますか？\n（発注一覧・取引先マスタには影響しません）`))) return;
  const btn = document.getElementById('sendBulkDeleteBtn');
  if (btn) { btn.disabled = true; btn.textContent = '削除中…'; }
  try {
    const r = await dbFetch('/api/db/order-items/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_code: code, item_ids: itemIds }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || '削除に失敗しました');
    showToast(`${body.deleted || 0} 件の明細を削除しました`);
    _sendSelectedItemIds.clear();
    await refreshSendView();
  } catch (e) {
    showToast('削除失敗: ' + e.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '🗑 選択削除'; }
  }
});
document.getElementById('sendClearClientBtn')?.addEventListener('click', async () => {
  const sel = document.getElementById('sendClientFilter');
  const code = sel?.value || '';
  if (!code) {
    showToast('取引先を選択してください', true);
    return;
  }
  const clientLabel = sel?.selectedOptions?.[0]?.textContent || code;
  if (!(await showConfirmToast(`${clientLabel}\nこの取引先の明細データをすべて削除しますか？\n（取引先マスタ・発注一覧は保持されます）`))) return;
  const btn = document.getElementById('sendClearClientBtn');
  if (btn) { btn.disabled = true; btn.textContent = '削除中…'; }
  try {
    const r = await dbFetch('/api/db/order-items/clear', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_code: code, status: 'all' }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || '削除に失敗しました');
    showToast(`${body.deleted || 0} 件の明細を削除しました`);
    _sendSelectedItemIds.clear();
    await refreshSendView();
  } catch (e) {
    showToast('削除失敗: ' + e.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '🗑 取引先削除'; }
  }
});
document.getElementById('sendClearAllBtn')?.addEventListener('click', async () => {
  if (!(await showConfirmToast('全取引先の「発注送信」テーブルデータをすべて削除してリセットしますか？\n（取引先マスタ・発注一覧・解析履歴は保持されます）'))) return;
  const btn = document.getElementById('sendClearAllBtn');
  if (btn) { btn.disabled = true; btn.textContent = '削除中…'; }
  try {
    const r = await dbFetch('/api/db/order-items/clear-all', {
      method: 'POST',
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || '削除に失敗しました');
    showToast(`全取引先 (${body.tables_cleared || 0} テーブル / ${body.deleted_items || 0} 件) のデータを削除しました`);
    _sendSelectedItemIds.clear();
    _sendUserPickedClient = false;
    await refreshSendView();
  } catch (e) {
    showToast('削除失敗: ' + e.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '🗑 全取引先リセット'; }
  }
});
function clearSendDisplay(message = '送信が完了しました。表示データをクリアしました。') {
  _sendSelectedItemIds.clear();
  _sendItems = [];
  _sendColumns = [];
  _renderSendHeader();
  const tbody = document.getElementById('sendSheetBody');
  const countEl = document.getElementById('sendRowCount');
  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="${_sendColSpan()}" class="sheet-empty">${esc(message)}</td></tr>`;
  }
  if (countEl) countEl.textContent = '0 件';
  updateSendBulkUI();
}

document.getElementById('sendOrderBtn')?.addEventListener('click', async () => {
  const sel = document.getElementById('sendClientFilter');
  const code = sel?.value || '';
  const opt = sel?.selectedOptions?.[0];
  const clientId = opt ? Number(opt.dataset.id || 0) : 0;
  const jobIds = _sendSelectedPendingJobIds();
  if (!clientId || !jobIds.length) {
    showToast('取引先と未送信の送信対象を選択してください', true);
    return;
  }
  const clientLabel = opt?.textContent || code;
  if (!(await showConfirmToast(`${clientLabel}\n選択した ${jobIds.length} 件の発注を送信しますか？`))) return;
  const btn = document.getElementById('sendOrderBtn');
  if (btn) { btn.disabled = true; btn.textContent = '送信中…'; }
  try {
    const r = await dbFetch('/api/db/order-items/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: clientId, job_ids: jobIds, note: '' }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || '送信に失敗しました');
    showToast(body.message || `${body.item_count || 0} 件を送信しました`);
    // CSV uses this client's display columns
    if (Array.isArray(body.items) && body.items.length) {
      const colKeys = (_sendColumns || []).map(c => c.key);
      const headers = ['job_id', 'row_no', ...colKeys];
      const labels = ['job_id', 'row_no', ...(_sendColumns || []).map(c => c.label || c.key)];
      const lines = [labels.map(h => `"${String(h).replace(/"/g, '""')}"`).join(',')];
      body.items.forEach(it => {
        lines.push(headers.map(h => {
          let v = h === 'row_no' && it[h] == null ? it.row_index : it[h];
          if (v != null && typeof v === 'object') v = JSON.stringify(v);
          const s = v == null ? '' : String(v);
          return `"${s.replace(/"/g, '""')}"`;
        }).join(','));
      });
      const blob = new Blob(['\uFEFF' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = Object.assign(document.createElement('a'), {
        href: url,
        download: `order_send_${code}_${(body.batch_id || '').slice(0, 8)}.csv`,
      });
      a.click();
      URL.revokeObjectURL(url);
    }
    clearSendDisplay();
    // Refresh client dropdown counts quietly without re-displaying rows
    try {
      const countsRes = await dbFetch('/api/db/order-items/counts');
      if (countsRes.ok) {
        _sendCounts = await countsRes.json();
        const status = document.getElementById('sendStatusFilter')?.value || 'pending';
        _renderSendClientOptions(code, status);
      }
    } catch {}
  } catch (e) {
    showToast('送信失敗: ' + e.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '📤 発注送信'; }
    updateSendBulkUI();
  }
});

// ============================================================
// Order view — Excel-style spreadsheet (all clients)
// ============================================================
let _orderLoaded      = false;
let _orderAllJobs     = [];           // full data set
let _orderSelectedIds = new Set();    // selected job_ids for bulk delete
let _orderSort        = { col: 'date', dir: -1 }; // default: newest first
let _clientModalEditId = null;

// ── Client modal (Create / Update identity + heading/skip) ──
function _clientOcrProfileLabel(clientOrCode) {
  const code = typeof clientOrCode === 'string'
    ? clientOrCode
    : String(clientOrCode?.code || clientOrCode?.ocr_profile || '');
  const profile = (clientOrCode && clientOrCode.ocr_profile)
    || (typeof _clientOcrProfile === 'function' ? _clientOcrProfile({ code }) : 'generic')
    || 'generic';
  if (clientOrCode && clientOrCode.ocr_profile_label) return clientOrCode.ocr_profile_label;
  return ({
    haibukiya_layout: '専用OCR（灰吹屋レイアウト）',
    wald: '専用OCR（ワールドデリカ）',
    greenwald: '専用OCR（グリーンワルド様）',
    santoku: '専用OCR（三徳）',
    chiba_auto: '専用OCR（千葉自動発注書）',
    rosen: '専用OCR（ローゼン）',
    joso: '専用OCR（常総）',
    chiba_gunma: '専用OCR（千葉_群馬）',
    fusui: '専用OCR（風水プロジェクト）',
    nanohana: '専用OCR（なのはな）',
    generic: '汎用（見出し/スキップ設定）',
  })[profile] || profile;
}

function openClientModal(client = null) {
  _clientModalEditId = client ? client.id : null;
  document.getElementById('clientModalTitle').textContent = client ? '取引先情報を編集' : '取引先を追加';
  document.getElementById('clientFormNameJa').value   = client ? (client.name_ja  || '') : '';
  document.getElementById('clientFormNameEn').value   = client ? (client.name_en  || '') : '';
  document.getElementById('clientFormCode').value     = client ? (client.code     || '') : '';
  document.getElementById('clientFormKeywords').value = client ? (client.keywords || '') : '';
  const rowInput = document.getElementById('clientFormHeaderRow');
  if (rowInput) rowInput.value = client && client.header_row != null ? client.header_row : 1;
  const colsInput = document.getElementById('clientFormHeadingColumns');
  if (colsInput) colsInput.value = client ? (client.heading_columns || '') : '';
  const skipInput = document.getElementById('clientFormSkipPatterns');
  if (skipInput) skipInput.value = client ? (client.skip_patterns || '') : '';
  const noteEl = document.getElementById('clientFormProfileNote');
  if (noteEl) {
    if (client && client.code) {
      noteEl.style.display = '';
      noteEl.textContent = `OCRプロファイル（読み取り専用・コード連動）: ${_clientOcrProfileLabel(client)}。専用OCRは開発者がコードで定義します。`;
    } else {
      noteEl.style.display = 'none';
      noteEl.textContent = '';
    }
  }

  document.getElementById('clientModalBackdrop').classList.remove('hidden');
  document.getElementById('clientFormNameJa').focus();
}
function closeClientModal() {
  document.getElementById('clientModalBackdrop').classList.add('hidden');
}
document.getElementById('clientFormCancel')?.addEventListener('click', closeClientModal);
document.getElementById('clientModalBackdrop')?.addEventListener('click', e => {
  if (e.target === document.getElementById('clientModalBackdrop')) closeClientModal();
});
document.getElementById('clientFormSave')?.addEventListener('click', async () => {
  const nameJa   = document.getElementById('clientFormNameJa').value.trim();
  const nameEn   = document.getElementById('clientFormNameEn').value.trim();
  const code     = document.getElementById('clientFormCode').value.trim();
  const keywords = document.getElementById('clientFormKeywords').value.trim();
  const headerRow = parseInt(document.getElementById('clientFormHeaderRow')?.value || '1', 10) || 1;
  const headingColumns = (document.getElementById('clientFormHeadingColumns')?.value || '').trim();
  const skipPatterns = (document.getElementById('clientFormSkipPatterns')?.value || '').trim();

  if (!nameJa || !code) { showToast('取引先名(日本語)とコードは必須項目です', true); return; }
  const saveBtn = document.getElementById('clientFormSave');
  saveBtn.disabled = true; saveBtn.textContent = '保存中…';
  try {
    const url    = _clientModalEditId ? `${API_BASE}/api/db/clients/${_clientModalEditId}` : `${API_BASE}/api/db/clients`;
    const method = _clientModalEditId ? 'PUT' : 'POST';
    const r = await fetch(url, { method, headers: {'Content-Type':'application/json'},
      body: JSON.stringify({
        name_ja: nameJa,
        name_en: nameEn,
        code,
        keywords,
        header_row: headerRow,
        heading_columns: headingColumns,
        skip_patterns: skipPatterns,
      }) });
    if (!r.ok) throw new Error((await r.json().catch(()=>({}))).detail || r.statusText);
    closeClientModal();
    showToast(_clientModalEditId ? '取引先情報を更新しました' : '取引先を追加しました');
    await reloadOrderSheet();
    if (typeof reloadClientsSheet === 'function') await reloadClientsSheet();
    if (typeof loadHomeUploadClients === 'function') await loadHomeUploadClients(true);
  } catch (e) { showToast('エラー: ' + e.message, true); }
  finally { saveBtn.disabled = false; saveBtn.textContent = '取引先を保存'; }
});
document.getElementById('addClientBtn')?.addEventListener('click', () => openClientModal(null));

// ── Main sheet logic ──────────────────────────────────────────
async function initOrderView() {
  if (_orderLoaded) return;
  await reloadOrderSheet();
  _orderLoaded = true;
}

async function reloadOrderSheet() {
  const tbody = document.getElementById('orderSheetBody');
  if (!tbody) return;
  tbody.innerHTML = '<tr><td colspan="11" class="sheet-loading">読み込み中…</td></tr>';

  try {
    // Fetch all jobs + client list in parallel (dbFetch falls back to :8081 if primary has no DB)
    const [jobsRes, clientsRes] = await Promise.all([
      dbFetch('/api/db/jobs?limit=500'),
      dbFetch('/api/db/clients'),
    ]);
    if (!jobsRes || !jobsRes.ok) throw new Error('Database not connected');
    _orderAllJobs = await jobsRes.json();
    const validIds = new Set(_orderAllJobs.map(j => j.job_id));
    for (const id of Array.from(_orderSelectedIds)) {
      if (!validIds.has(id)) _orderSelectedIds.delete(id);
    }
    const clients = clientsRes.ok ? await clientsRes.json() : [];

    // Populate client filter
    const cf = document.getElementById('orderClientFilter');
    if (cf) {
      const prev = cf.value;
      cf.innerHTML = '<option value="">すべての取引先</option>' +
        clients.map(c => `<option value="${c.id}">${esc(c.name_ja)}${c.name_en ? ' / '+esc(c.name_en) : ''}</option>`).join('');
      cf.value = prev;
    }

    renderOrderSheet();
  } catch (e) {
    if (tbody) tbody.innerHTML = `<tr><td colspan="10" class="sheet-loading" style="color:var(--danger)">Error: ${esc(e.message)}</td></tr>`;
  }
}

function syncHomeHistoryRemoved(deletedIds) {
  const bodyEl = document.getElementById('historyBody');
  if (!bodyEl) return;
  const deletedSet = new Set(deletedIds);
  bodyEl.querySelectorAll('tr[data-job-id]').forEach(row => {
    if (deletedSet.has(row.dataset.jobId)) row.remove();
  });
  if (!bodyEl.querySelector('tr[data-job-id]')) {
    bodyEl.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--muted)">No jobs yet</td></tr>';
  }
  const chks = Array.from(bodyEl.querySelectorAll('.job-chk'));
  const checkedCount = chks.filter(c => c.checked).length;
  const bulkBar = document.getElementById('bulkBar');
  const bulkCount = document.getElementById('bulkCount');
  const selectAll = document.getElementById('selectAllJobs');
  if (bulkBar) bulkBar.classList.toggle('hidden', checkedCount === 0);
  if (bulkCount) bulkCount.textContent = checkedCount + ' selected';
  if (selectAll) {
    selectAll.checked = chks.length > 0 && checkedCount === chks.length;
    selectAll.indeterminate = checkedCount > 0 && checkedCount < chks.length;
  }
}

function updateOrderBulkUI() {
  const bulkBtn = document.getElementById('orderBulkDeleteBtn');
  const bulkCount = document.getElementById('orderBulkCount');
  const selectAll = document.getElementById('orderSelectAll');
  const selectedTotal = _orderSelectedIds.size;

  if (bulkBtn) bulkBtn.classList.toggle('hidden', selectedTotal === 0);
  if (bulkCount) bulkCount.textContent = String(selectedTotal);

  if (selectAll) {
    const visibleIds = getFilteredSorted().map(j => j.job_id);
    if (!visibleIds.length) {
      selectAll.checked = false;
      selectAll.indeterminate = false;
    } else {
      const checkedVisible = visibleIds.filter(id => _orderSelectedIds.has(id)).length;
      selectAll.checked = checkedVisible === visibleIds.length;
      selectAll.indeterminate = checkedVisible > 0 && checkedVisible < visibleIds.length;
    }
  }
}

async function deleteOrderJob(jobId, filename, triggerBtn = null) {
  if (!jobId) return false;
  const label = filename || jobId;
  if (!(await showConfirmToast(`発注書「${label}」を削除しますか？\nこの操作は元に戻せません。`))) return false;
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    const r = await dbFetch(`/api/db/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' });
    if (!r || !r.ok) {
      const err = r ? await r.json().catch(() => ({})) : {};
      throw new Error(err.detail || (r ? r.statusText : '削除に失敗しました'));
    }
    _orderAllJobs = _orderAllJobs.filter(j => j.job_id !== jobId);
    _orderSelectedIds.delete(jobId);
    renderOrderSheet();
    document.getElementById('orderPreview')?.classList.add('hidden');
    syncHomeHistoryRemoved([jobId]);
    showToast(`発注書「${label}」を削除しました`);
    return true;
  } catch (e) {
    showToast('削除に失敗しました: ' + e.message, true);
    return false;
  } finally {
    if (triggerBtn && document.body.contains(triggerBtn)) triggerBtn.disabled = false;
  }
}

function getFilteredSorted() {
  const q       = (document.getElementById('orderSearch')?.value || '').toLowerCase();
  const clientF = document.getElementById('orderClientFilter')?.value || '';
  const statusF = document.getElementById('orderStatusFilter')?.value || '';
  const engineF = document.getElementById('orderEngineFilter')?.value || '';

  let rows = _orderAllJobs.filter(j => {
    if (q       && !(j.filename || '').toLowerCase().includes(q)) return false;
    if (clientF && String(j.client_id) !== clientF) return false;
    if (statusF && j.status !== statusF) return false;
    if (engineF && !(j.primary_engine || j.engine_requested || '').toLowerCase().includes(engineF)) return false;
    return true;
  });

  const { col, dir } = _orderSort;
  rows.sort((a, b) => {
    let av, bv;
    if (col === 'client')     { av = (a.client_name_ja||'').toLowerCase(); bv = (b.client_name_ja||'').toLowerCase(); }
    else if (col === 'filename'){ av = (a.filename||'').toLowerCase();      bv = (b.filename||'').toLowerCase(); }
    else if (col === 'engine'){ av = (a.primary_engine||a.engine_requested||'').toLowerCase(); bv = (b.primary_engine||b.engine_requested||'').toLowerCase(); }
    else if (col === 'status'){ av = a.status||''; bv = b.status||''; }
    else if (col === 'confidence'){ av = a.confidence_avg ?? -1; bv = b.confidence_avg ?? -1; }
    else if (col === 'data')   { av = (a.paddle_row_count ?? 0) + (a.paddle_line_count ?? 0) + (a.table_count ?? 0); bv = (b.paddle_row_count ?? 0) + (b.paddle_line_count ?? 0) + (b.table_count ?? 0); }
    else if (col === 'time')  { av = a.processing_time_s ?? -1; bv = b.processing_time_s ?? -1; }
    else                      { av = a.created_at||''; bv = b.created_at||''; }
    if (av < bv) return -dir; if (av > bv) return dir; return 0;
  });
  return rows;
}

function renderOrderSheet() {
  const tbody   = document.getElementById('orderSheetBody');
  const countEl = document.getElementById('orderRowCount');
  if (!tbody) return;

  const rows = getFilteredSorted();
  if (countEl) countEl.textContent = `${rows.length} 件`;

  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="11" class="sheet-empty">条件に一致する発注書データが見つかりませんでした。</td></tr>';
    updateOrderBulkUI();
    return;
  }

  tbody.innerHTML = rows.map((j, idx) => {
    const isChecked = _orderSelectedIds.has(j.job_id);
    const clientName = j.client_name_ja
      ? `<span class="sheet-client">${esc(j.client_name_ja)}</span>${j.client_name_en ? `<span class="sheet-client-en">${esc(j.client_name_en)}</span>` : ''}`
      : '<span class="sheet-unassigned">—</span>';
    const engine     = esc(j.primary_engine || j.engine_requested || '—');
    const statusCls  = `badge badge-${esc(j.status)}`;
    const statusLabels = { done: '完了', error: 'エラー', processing: '処理中', queued: '待機中' };
    const statusText = statusLabels[j.status] || esc(j.status);
    // Confidence: treat 0.0 as unavailable (PaddleOCR doesn't report confidence)
    const confVal    = (j.confidence_avg != null && j.confidence_avg > 0.001) ? j.confidence_avg * 100 : null;
    const confStr    = confVal != null ? confVal.toFixed(1) + '%' : '—';
    const confClass  = confVal == null ? '' : confVal >= 85 ? '' : confVal >= 65 ? 'conf-warn' : 'conf-low';
    const confBar    = confVal != null
      ? `<div class="conf-bar-wrap"><div class="conf-bar" style="width:${Math.round(confVal)}%"></div></div>`
      : '';
    const date       = j.created_at ? j.created_at.replace('T',' ').slice(0,16) : '—';
    const timeStr    = j.processing_time_s != null ? j.processing_time_s + 's' : '—';
    // Data summary: pages, extracted rows (PaddleOCR), tables (Docling), raw lines
    const pages      = j.page_count != null && j.page_count > 0 ? j.page_count : null;
    const paddleRows = j.paddle_row_count != null ? Number(j.paddle_row_count) : 0;
    const lines      = j.paddle_line_count != null ? Number(j.paddle_line_count) : 0;
    const tables     = j.table_count != null ? Number(j.table_count) : 0;
    const dataParts  = [];
    if (pages) dataParts.push(`${pages}P`);
    if (paddleRows > 0) dataParts.push(`${paddleRows}行`);
    else if (tables > 0) dataParts.push(`${tables}テーブル`);
    else if (lines > 0) dataParts.push(`${lines}行`);
    const dataStr    = dataParts.length ? dataParts.join(' / ') : '—';
    return `<tr class="${idx % 2 === 1 ? 'row-alt' : ''}${isChecked ? ' row-selected' : ''}"
               data-job-id="${esc(j.job_id)}" data-filename="${esc(j.filename)}">
      <td class="col-check"><input type="checkbox" class="order-row-chk" data-job-id="${esc(j.job_id)}" ${isChecked ? 'checked' : ''} /></td>
      <td class="col-no">${idx + 1}</td>
      <td class="col-client">${clientName}</td>
      <td class="col-file" title="${esc(j.filename)}">${esc(j.filename)}</td>
      <td class="col-engine"><span class="badge badge-engine">${engine}</span></td>
      <td class="col-status"><span class="${statusCls}"><span class="badge-dot"></span>${statusText}</span></td>
      <td class="col-data"><span class="data-summary">${esc(dataStr)}</span></td>
      <td class="col-conf"><span class="conf-cell ${confClass}">${confBar}<span>${confStr}</span></span></td>
      <td class="col-time">${esc(timeStr)}</td>
      <td class="col-date">${esc(date)}</td>
      <td class="col-preview">
        <div class="order-row-actions">
          <button class="preview-btn" data-job-id="${esc(j.job_id)}" data-filename="${esc(j.filename)}" title="プレビュー表示">▶</button>
          <button class="order-del-btn" data-job-id="${esc(j.job_id)}" data-filename="${esc(j.filename)}" title="この発注書を削除">🗑</button>
        </div>
      </td>
    </tr>`;
  }).join('');

  tbody.querySelectorAll('tr[data-job-id]').forEach(tr => {
    tr.addEventListener('click', e => {
      if (e.target.closest('.preview-btn, .order-del-btn, .col-check, .order-row-chk')) return;
      openOrderPreview(tr.dataset.jobId, tr.dataset.filename, { fromOrderList: true });
    });
  });
  tbody.querySelectorAll('.order-row-chk').forEach(chk => {
    chk.addEventListener('change', e => {
      e.stopPropagation();
      const jobId = chk.dataset.jobId;
      if (chk.checked) _orderSelectedIds.add(jobId);
      else _orderSelectedIds.delete(jobId);
      chk.closest('tr')?.classList.toggle('row-selected', chk.checked);
      updateOrderBulkUI();
    });
  });
  tbody.querySelectorAll('.preview-btn').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      openOrderPreview(btn.dataset.jobId, btn.dataset.filename, { fromOrderList: true });
    });
  });
  tbody.querySelectorAll('.order-del-btn').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      deleteOrderJob(btn.dataset.jobId, btn.dataset.filename, btn);
    });
  });
  updateOrderBulkUI();
}

// ── Select All & Bulk Delete ──────────────────────────────────
document.getElementById('orderSelectAll')?.addEventListener('change', e => {
  const checked = !!e.target.checked;
  getFilteredSorted().forEach(j => {
    if (checked) _orderSelectedIds.add(j.job_id);
    else _orderSelectedIds.delete(j.job_id);
  });
  renderOrderSheet();
});

document.getElementById('orderBulkDeleteBtn')?.addEventListener('click', async () => {
  const ids = Array.from(_orderSelectedIds);
  if (!ids.length) return;
  if (!(await showConfirmToast(`選択した ${ids.length} 件の発注書を削除しますか？\nこの操作は元に戻せません。`))) return;
  const bulkBtn = document.getElementById('orderBulkDeleteBtn');
  if (bulkBtn) bulkBtn.disabled = true;
  try {
    const r = await dbFetch('/api/db/jobs/bulk-delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job_ids: ids }),
    });
    if (!r || !r.ok) {
      const err = r ? await r.json().catch(() => ({})) : {};
      throw new Error(err.detail || (r ? r.statusText : '一括削除に失敗しました'));
    }
    const { deleted } = await r.json();
    const deletedSet = new Set(ids);
    _orderAllJobs = _orderAllJobs.filter(j => !deletedSet.has(j.job_id));
    _orderSelectedIds.clear();
    renderOrderSheet();
    document.getElementById('orderPreview')?.classList.add('hidden');
    syncHomeHistoryRemoved(ids);
    showToast(`${deleted ?? ids.length} 件の発注書を削除しました`);
  } catch (e) {
    showToast('一括削除に失敗しました: ' + e.message, true);
  } finally {
    if (bulkBtn) bulkBtn.disabled = false;
  }
});

document.getElementById('orderDeleteAllBtn')?.addEventListener('click', async () => {
  const total = _orderAllJobs.length;
  if (!total) { showToast('削除するデータがありません'); return; }
  if (!(await showConfirmToast(`発注一覧のすべての ${total} 件を削除しますか？\nこの操作は元に戻せません。`))) return;
  const btn = document.getElementById('orderDeleteAllBtn');
  if (btn) btn.disabled = true;
  try {
    const ids = _orderAllJobs.map(j => j.job_id);
    const r = await fetch(`${API_BASE}/api/db/jobs/bulk-delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job_ids: ids }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || r.statusText);
    }
    const { deleted } = await r.json();
    _orderAllJobs = [];
    _orderSelectedIds.clear();
    renderOrderSheet();
    document.getElementById('orderPreview')?.classList.add('hidden');
    syncHomeHistoryRemoved(ids);
    showToast(`${deleted ?? ids.length} 件のデータをすべて削除しました`);
  } catch (e) {
    showToast('削除に失敗しました: ' + e.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
});

// ── Sorting ───────────────────────────────────────────────────
document.querySelectorAll('#orderSheet .sortable').forEach(th => {
  th.addEventListener('click', () => {
    const col = th.dataset.col;
    if (_orderSort.col === col) { _orderSort.dir *= -1; }
    else { _orderSort = { col, dir: 1 }; }
    document.querySelectorAll('#orderSheet .sortable').forEach(h => {
      const ic = h.querySelector('.sort-icon');
      if (ic) ic.textContent = h.dataset.col === col ? (_orderSort.dir === 1 ? '↑' : '↓') : '↕';
    });
    renderOrderSheet();
  });
});

// ── Filters ───────────────────────────────────────────────────
['orderSearch','orderClientFilter','orderStatusFilter','orderEngineFilter'].forEach(id => {
  document.getElementById(id)?.addEventListener('input', () => renderOrderSheet());
});

// ── Refresh ───────────────────────────────────────────────────
document.getElementById('orderRefreshBtn')?.addEventListener('click', async () => {
  _orderLoaded = false;
  await reloadOrderSheet();
  _orderLoaded = true;
});

// ── CSV Export ────────────────────────────────────────────────
document.getElementById('orderExportBtn')?.addEventListener('click', () => {
  const rows = getFilteredSorted();
  const header = ['No.','Client (JA)','Client (EN)','Filename','Engine','Status','Confidence (%)','Time (s)','Saved At'];
  const lines = [header, ...rows.map((j, i) => [
    i+1,
    j.client_name_ja || '',
    j.client_name_en || '',
    j.filename || '',
    j.primary_engine || j.engine_requested || '',
    j.status || '',
    j.confidence_avg != null ? (j.confidence_avg * 100).toFixed(1) : '',
    j.processing_time_s ?? '',
    j.created_at ? j.created_at.replace('T',' ').slice(0,19) : '',
  ])].map(r => r.map(v => `"${String(v).replace(/"/g,'""')}"`).join(','));
  const blob = new Blob(['﻿' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
  const url  = URL.createObjectURL(blob);
  const a    = Object.assign(document.createElement('a'), { href: url, download: 'orders_' + new Date().toISOString().slice(0,10) + '.csv' });
  document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
  showToast(`Exported ${rows.length} rows`);
});

// ============================================================
// Clients view — Directory & Rule Management
// ============================================================
let _clientsViewLoaded = false;
let _clientsAllList    = [];
let _clientsSort       = { col: 'code', dir: 1 };
let _clientHeadingTarget = null;

const HEADING_PRESETS = {
  // Fixed fields from user sample (備考 before dates). Mon–Sat from OCR / 基準日.
  national: {
    row: 1,
    columns: '品目, 産地, 栽培区分, 規格・入数, 単価/p（税別）, 単価/CS, JANコード, 備考・今週の産地状況'
  },
  fusui: {
    row: 1,
    columns: '発注日, 商品コード, 商品名, 規格数量, C/S入数, 数量, 単価, 金額'
  },
  joso: {
    row: 1,
    columns: '発注日, 納期, OCR No., 商品名, 規格, 納品数, 単価, 入数, 発注数'
  },
  chiba_gunma: {
    row: 1,
    // PDF: 産地 | 品目 | 規格(pc) | 納品日 weekdays — dates come from the sheet.
    columns: '産地, 品目, 規格'
  },
  chiba_auto: {
    row: 1,
    // PDF: 品目 | 単位 | MM/DD weekdays | 総計 — dates come from the sheet.
    columns: '品目, 単位'
  },
  standard: {
    row: 1,
    columns: '商品コード, 商品名, 規格, 数量, 単価, 金額'
  },
  wholesale: {
    row: 1,
    columns: '品番, 品名, 規格, 入数, 単価, 金額, 納品日'
  },
  simple: {
    row: 1,
    columns: '品名, 数量, 単価, 金額'
  }
};

function updateHeadingModalLivePreview() {
  const colsTextarea = document.getElementById('clientHeadingColumns');
  const countEl = document.getElementById('clientHeadingColCount');
  const previewBar = document.getElementById('headingLivePreviewBar');
  const previewDateInput = document.getElementById('clientHeadingPreviewDate');
  if (!colsTextarea || !previewBar) return;

  const rawVal = colsTextarea.value || '';
  const cols = rawVal
    .split(/[,、\n]+/)
    .map(s => s.trim())
    .filter(Boolean);

  if (countEl) {
    countEl.textContent = `${cols.length} 列`;
  }

  if (cols.length === 0) {
    previewBar.innerHTML = '<div class="heading-live-preview-empty">上記に見出し列名を入力するか、テンプレートを選択するとプレビューが表示されます</div>';
    return;
  }

  const previewDateVal = (previewDateInput?.value || '').trim();
  const previewSheet = /^\d{4}-\d{2}-\d{2}$/.test(previewDateVal)
    ? { headingBaseDate: previewDateVal, rows: [] }
    : null;

  // Render as a document-view style table header row
  previewBar.innerHTML =
    `<table class="heading-doc-table"><thead><tr>` +
    cols.map((col, idx) => {
      const formattedCol = previewSheet ? _formatHeadingWithDate(col, previewSheet) : col;
      return `<th class="heading-doc-th" title="列 ${idx + 1}">
        <div class="heading-doc-th-num">${idx + 1}</div>
        <div class="heading-doc-th-label">${formatHeaderHtml(formattedCol)}</div>
      </th>`;
    }).join('') +
    `</tr></thead></table>`;
}

function openClientHeadingModal(client) {
  _clientHeadingTarget = client;
  const titleEl = document.getElementById('clientHeadingModalTitle');
  if (titleEl) {
    titleEl.textContent = `見出しフォーマット設定 — ${client.name_ja || client.code}`;
  }
  const profileNote = document.getElementById('clientHeadingProfileNote');
  if (profileNote) {
    const label = _clientOcrProfileLabel(client);
    profileNote.style.display = '';
    profileNote.textContent = `OCRプロファイル（読み取り専用）: ${label} ／ code=${client.code || '—'}. 専用レイアウトはコード定義。ここでの見出し/スキップはこの取引先のみに保存されます。`;
  }
  const rowInput      = document.getElementById('clientHeadingRow');
  const colsInput     = document.getElementById('clientHeadingColumns');
  const skipInput     = document.getElementById('clientSkipPatterns');
  const presetSel     = document.getElementById('clientHeadingPreset');
  const previewDateInput = document.getElementById('clientHeadingPreviewDate');

  const curRow  = client.header_row != null ? client.header_row : 1;
  const curCols = client.heading_columns || '';
  const curSkip = client.skip_patterns  || '';

  if (rowInput)  rowInput.value  = curRow;
  if (colsInput) colsInput.value = curCols;
  if (skipInput) skipInput.value = curSkip;
  if (previewDateInput) {
    const xlsModalEl = document.getElementById('xlsModal');
    const xlsOpen = xlsModalEl && !xlsModalEl.classList.contains('hidden');
    const activeSheet = xlsOpen && Array.isArray(_xlsSheets) ? _xlsSheets[_xlsActiveSheet] : null;
    previewDateInput.value = xlsOpen
      ? (document.getElementById('xlsHeadingBaseDate')?.value || _detectSheetInitialIsoDate(activeSheet) || '')
      : '';
  }

  if (presetSel) {
    let matched = 'custom';
    for (const [key, p] of Object.entries(HEADING_PRESETS)) {
      if (p.row === curRow && p.columns.replace(/\s+/g, '') === curCols.replace(/\s+/g, '')) {
        matched = key;
        break;
      }
    }
    presetSel.value = matched;
  }

  updateHeadingModalLivePreview();
  document.getElementById('clientHeadingModalBackdrop')?.classList.remove('hidden');
  rowInput?.focus();
}

function closeClientHeadingModal() {
  document.getElementById('clientHeadingModalBackdrop')?.classList.add('hidden');
  _clientHeadingTarget = null;
}

document.getElementById('clientHeadingCancel')?.addEventListener('click', closeClientHeadingModal);
document.getElementById('clientHeadingModalBackdrop')?.addEventListener('click', e => {
  if (e.target === document.getElementById('clientHeadingModalBackdrop')) closeClientHeadingModal();
});

document.getElementById('clientHeadingPreset')?.addEventListener('change', e => {
  const presetKey = e.target.value;
  if (HEADING_PRESETS[presetKey]) {
    const p = HEADING_PRESETS[presetKey];
    const rowInput  = document.getElementById('clientHeadingRow');
    const colsInput = document.getElementById('clientHeadingColumns');
    if (rowInput) rowInput.value = p.row;
    if (colsInput) colsInput.value = p.columns;
    updateHeadingModalLivePreview();
  }
});

document.getElementById('clientHeadingColumns')?.addEventListener('input', updateHeadingModalLivePreview);
document.getElementById('clientHeadingColumns')?.addEventListener('change', updateHeadingModalLivePreview);
document.getElementById('clientHeadingPreviewDate')?.addEventListener('input', updateHeadingModalLivePreview);
document.getElementById('clientHeadingPreviewDate')?.addEventListener('change', updateHeadingModalLivePreview);

document.getElementById('clientHeadingSave')?.addEventListener('click', async () => {
  if (!_clientHeadingTarget) return;
  const rowVal  = parseInt(document.getElementById('clientHeadingRow')?.value || '1', 10) || 1;
  const colsVal = (document.getElementById('clientHeadingColumns')?.value || '').trim();
  const skipVal = (document.getElementById('clientSkipPatterns')?.value || '').trim();

  const saveBtn = document.getElementById('clientHeadingSave');
  if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = '保存中…'; }

  try {
    const r = await dbFetch(`/api/db/clients/${_clientHeadingTarget.id}/heading-format`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        header_row: rowVal,
        heading_columns: colsVal,
        skip_patterns: skipVal
      })
    });
    if (!r || !r.ok) {
      const err = r ? await r.json().catch(() => ({})) : {};
      throw new Error(err.detail || (r ? r.statusText : '保存に失敗しました'));
    }
    const targetId = _clientHeadingTarget.id;
    const targetLabel = _clientHeadingTarget.name_ja || _clientHeadingTarget.code;
    closeClientHeadingModal();
    showToast(`「${targetLabel}」の見出し設定を保存しました`);
    await reloadClientsSheet();
    if (typeof _refreshXlsClientsAfterEdit === 'function') await _refreshXlsClientsAfterEdit();
    if (typeof loadHomeUploadClients === 'function') await loadHomeUploadClients(true);
    if (typeof currentResult !== 'undefined' && currentResult && currentResult.client && String(currentResult.client.id) === String(targetId)) {
      const updatedClient = (typeof _xlsAllClients !== 'undefined')
        ? _xlsAllClients.find(x => String(x.id) === String(targetId))
        : null;
      if (updatedClient) {
        currentResult.client = { ...currentResult.client, ...updatedClient };
      } else {
        currentResult.client.header_row = rowVal;
        currentResult.client.heading_columns = colsVal;
        currentResult.client.skip_patterns = skipVal;
      }
      if (typeof renderResults === 'function') renderResults(currentResult);
    }
  } catch (err) {
    showToast('見出し設定の保存に失敗しました: ' + err.message, true);
  } finally {
    if (saveBtn) { saveBtn.disabled = false; saveBtn.textContent = '見出し設定を保存'; }
  }
});

async function initClientsView() {
  if (_clientsViewLoaded) return;
  await reloadClientsSheet();
  _clientsViewLoaded = true;
}

async function reloadClientsSheet() {
  const tbody = document.getElementById('clientsSheetBody');
  if (!tbody) return;
  tbody.innerHTML = '<tr><td colspan="10" class="sheet-loading">Loading…</td></tr>';

  try {
    const res = await dbFetch('/api/db/clients');
    if (!res || !res.ok) throw new Error('Database not connected');
    _clientsAllList = await res.json();
    renderClientsSheet();
  } catch (e) {
    if (tbody) tbody.innerHTML = `<tr><td colspan="10" class="sheet-loading" style="color:var(--danger)">Error: ${esc(e.message)}</td></tr>`;
  }
}

function getFilteredSortedClients() {
  const q = (document.getElementById('clientsSearch')?.value || '').toLowerCase();

  let rows = _clientsAllList.filter(c => {
    if (q) {
      const code   = (c.code || '').toLowerCase();
      const ja     = (c.name_ja || '').toLowerCase();
      const en     = (c.name_en || '').toLowerCase();
      const kw     = (c.keywords || '').toLowerCase();
      const hcols  = (c.heading_columns || '').toLowerCase();
      const skip   = (c.skip_patterns || '').toLowerCase();
      const prof   = (c.ocr_profile_label || c.ocr_profile || '').toLowerCase();
      if (!code.includes(q) && !ja.includes(q) && !en.includes(q) && !kw.includes(q) && !hcols.includes(q) && !skip.includes(q) && !prof.includes(q)) {
        return false;
      }
    }
    return true;
  });

  const { col, dir } = _clientsSort;
  rows.sort((a, b) => {
    let av, bv;
    if (col === 'code')           { av = (a.code || '').toLowerCase(); bv = (b.code || '').toLowerCase(); }
    else if (col === 'name_ja')   { av = (a.name_ja || '').toLowerCase(); bv = (b.name_ja || '').toLowerCase(); }
    else if (col === 'name_en')   { av = (a.name_en || '').toLowerCase(); bv = (b.name_en || '').toLowerCase(); }
    else if (col === 'keywords')  { av = (a.keywords || '').toLowerCase(); bv = (b.keywords || '').toLowerCase(); }
    else if (col === 'heading_format') {
      av = `row${a.header_row || 1}:${(a.heading_columns || '').toLowerCase()}:${(a.skip_patterns || '').toLowerCase()}`;
      bv = `row${b.header_row || 1}:${(b.heading_columns || '').toLowerCase()}:${(b.skip_patterns || '').toLowerCase()}`;
    }
    else if (col === 'ocr_profile') {
      av = (a.ocr_profile || '').toLowerCase();
      bv = (b.ocr_profile || '').toLowerCase();
    }
    else if (col === 'total_jobs'){ av = a.total_jobs ?? 0; bv = b.total_jobs ?? 0; }
    else                          { av = a.created_at || ''; bv = b.created_at || ''; }
    if (av < bv) return -dir; if (av > bv) return dir; return 0;
  });
  return rows;
}

function renderClientsSheet() {
  const tbody   = document.getElementById('clientsSheetBody');
  const countEl = document.getElementById('clientsRowCount');
  if (!tbody) return;

  const rows = getFilteredSortedClients();
  if (countEl) countEl.textContent = `${rows.length} 件`;

  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="10" class="sheet-empty">該当する取引先が見つかりませんでした。</td></tr>';
    return;
  }

  tbody.innerHTML = rows.map((c, idx) => {
    const kws = c.keywords
      ? c.keywords.split(',').map(k => k.trim()).filter(Boolean).map(k => `<span class="client-kw-tag">${esc(k)}</span>`).join('')
      : '<span class="sheet-unassigned">—</span>';

    const hRow = c.header_row || 1;
    let colsPreview = '';
    if (c.heading_columns) {
      const colItems = c.heading_columns.split(/[,、\n]+/).map(s => s.trim()).filter(Boolean);
      const displayItems = colItems.slice(0, 3);
      const moreCount = colItems.length - displayItems.length;
      colsPreview = displayItems.map(col => `<span class="client-col-chip">${esc(col)}</span>`).join('') +
        (moreCount > 0 ? `<span class="client-col-chip more" title="${esc(c.heading_columns)}">+${moreCount}</span>` : '');
    } else {
      colsPreview = '<span class="sheet-unassigned" style="font-size:11px">列未設定</span>';
    }
    const skipPreview = c.skip_patterns
      ? `<div style="margin-top:4px;font-size:11px;color:var(--muted)" title="${esc(c.skip_patterns)}">skip: ${esc(String(c.skip_patterns).split(/[,、\n]+/).filter(Boolean).slice(0, 3).join(', '))}${String(c.skip_patterns).split(/[,、\n]+/).filter(Boolean).length > 3 ? '…' : ''}</div>`
      : '<div style="margin-top:4px;font-size:11px;color:var(--muted)">skip: なし</div>';
    const headingFormatHtml = `<div class="client-cols-preview"><span class="client-row-badge">行 ${hRow}</span>${colsPreview}</div>${skipPreview}`;
    const profileLabel = esc(c.ocr_profile_label || _clientOcrProfileLabel(c));
    const profileHtml = `<span class="client-kw-tag" title="読み取り専用（code 連動）">${profileLabel}</span>`;

    const totalJobs = c.total_jobs != null ? c.total_jobs : 0;
    const date = c.created_at ? c.created_at.replace('T', ' ').slice(0, 16) : '—';

    return `<tr class="${idx % 2 === 1 ? 'row-alt' : ''}" data-client-id="${esc(c.id)}">
      <td class="col-no">${idx + 1}</td>
      <td><span class="prod-code">${esc(c.code)}</span></td>
      <td><strong>${esc(c.name_ja)}</strong></td>
      <td>${esc(c.name_en || '—')}</td>
      <td>${kws}</td>
      <td>${headingFormatHtml}</td>
      <td>${profileHtml}</td>
      <td style="text-align:center"><span class="badge ${totalJobs > 0 ? 'badge-done' : 'badge-queued'}">${totalJobs}</span></td>
      <td class="col-date">${esc(date)}</td>
      <td class="prod-actions">
        <button class="prod-btn prod-btn-edit" data-id="${esc(c.id)}" title="取引先情報・見出し/スキップを編集">✎ 編集</button>
        <button class="prod-btn prod-btn-headings" data-id="${esc(c.id)}" title="見出しフォーマットを設定">⚙ 見出し</button>
        <button class="prod-btn prod-btn-del" data-id="${esc(c.id)}" title="取引先を削除">🗑</button>
      </td>
    </tr>`;
  }).join('');

  tbody.querySelectorAll('.prod-btn-edit').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      const id = parseInt(btn.dataset.id, 10);
      const client = _clientsAllList.find(x => x.id === id);
      if (client) openClientModal(client);
    });
  });

  tbody.querySelectorAll('.prod-btn-headings').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      const id = parseInt(btn.dataset.id, 10);
      const client = _clientsAllList.find(x => x.id === id);
      if (client) openClientHeadingModal(client);
    });
  });

  tbody.querySelectorAll('.prod-btn-del').forEach(btn => {
    btn.addEventListener('click', async e => {
      e.stopPropagation();
      const id = parseInt(btn.dataset.id, 10);
      const client = _clientsAllList.find(x => x.id === id);
      const label = client ? `${client.name_ja} (${client.code})` : `ID ${id}`;
      const jobs = client?.total_jobs != null ? client.total_jobs : 0;
      const msg = `取引先「${label}」を削除しますか？\n` +
        `・この操作はこの取引先マスタのみ削除します（他取引先には影響しません）\n` +
        `・紐づく発注書 ${jobs} 件は保持され、取引先リンクは外れます\n` +
        `・見出し/スキップ設定も削除されます`;
      if (!(await showConfirmToast(msg))) return;
      btn.disabled = true;
      try {
        const r = await dbFetch(`/api/db/clients/${id}`, { method: 'DELETE' });
        if (!r || !r.ok) {
          const err = r ? await r.json().catch(() => ({})) : {};
          throw new Error(err.detail || (r ? r.statusText : '削除に失敗しました'));
        }
        showToast(`取引先「${label}」を削除しました`);
        await reloadClientsSheet();
        await reloadOrderSheet();
        if (typeof loadHomeUploadClients === 'function') await loadHomeUploadClients(true);
      } catch (err) {
        showToast('削除に失敗しました: ' + err.message, true);
        btn.disabled = false;
      }
    });
  });
}

// ── Sorting & Search for Clients ──
document.querySelectorAll('#clientsSheet .sortable').forEach(th => {
  th.addEventListener('click', () => {
    const col = th.dataset.col;
    if (_clientsSort.col === col) { _clientsSort.dir *= -1; }
    else { _clientsSort = { col, dir: 1 }; }
    document.querySelectorAll('#clientsSheet .sortable').forEach(h => {
      const ic = h.querySelector('.sort-icon');
      if (ic) ic.textContent = h.dataset.col === col ? (_clientsSort.dir === 1 ? '↑' : '↓') : '↕';
    });
    renderClientsSheet();
  });
});

document.getElementById('clientsSearch')?.addEventListener('input', () => renderClientsSheet());

document.getElementById('clientViewAddBtn')?.addEventListener('click', () => openClientModal(null));

document.getElementById('clientsRefreshBtn')?.addEventListener('click', async () => {
  _clientsViewLoaded = false;
  await reloadClientsSheet();
  _clientsViewLoaded = true;
});

// CSV Export for Clients
document.getElementById('clientsExportBtn')?.addEventListener('click', () => {
  const rows = getFilteredSortedClients();
  const header = ['No.', 'Client Code', 'Japanese Name', 'English Name', 'Keywords', 'Header Row', 'Heading Columns', 'Skip Patterns', 'OCR Profile', 'Total Orders', 'Created At'];
  const lines = [header, ...rows.map((c, i) => [
    i + 1,
    c.code || '',
    c.name_ja || '',
    c.name_en || '',
    c.keywords || '',
    c.header_row || 1,
    c.heading_columns || '',
    c.skip_patterns || '',
    c.ocr_profile_label || c.ocr_profile || '',
    c.total_jobs ?? 0,
    c.created_at ? c.created_at.replace('T', ' ').slice(0, 19) : '',
  ])].map(r => r.map(v => `"${String(v).replace(/"/g, '""')}"`).join(','));
  const blob = new Blob(['\uFEFF' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
  const url  = URL.createObjectURL(blob);
  const a    = Object.assign(document.createElement('a'), { href: url, download: 'clients_' + new Date().toISOString().slice(0, 10) + '.csv' });
  document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
  showToast(`Exported ${rows.length} clients`);
});

function buildClientHeadingColsHtml(headingColumns, maxChips = 6, variant = 'default') {
  const colItems = headingColumns
    ? String(headingColumns).split(/[,、\n]+/).map(s => s.trim()).filter(Boolean)
    : [];
  if (!colItems.length) {
    return '<span class="sheet-unassigned" style="font-size:11px">デフォルト (A, B, C…)</span>';
  }
  const displayItems = maxChips > 0 ? colItems.slice(0, maxChips) : colItems;
  const moreCount = colItems.length - displayItems.length;
  if (variant === 'schema') {
    const chips = displayItems.map((col, idx) =>
      `<span class="pm-col-pill"><em class="pm-col-idx">${_colLetter(idx)}</em><span class="pm-col-lbl">${esc(col)}</span></span>`
    ).join('');
    const more = moreCount > 0
      ? `<span class="pm-col-more" title="${esc(headingColumns)}">+${moreCount} 件</span>`
      : '';
    return chips + more;
  }
  const chips = displayItems.map(col => `<span class="client-col-chip">${esc(col)}</span>`).join('');
  const more = moreCount > 0
    ? `<span class="client-col-chip more" title="${esc(headingColumns)}">+${moreCount}</span>`
    : '';
  return chips + more;
}

function buildClientHeadingFormatHtml(headerRow, headingColumns, maxChips = 6, variant = 'default') {
  const hRow = headerRow || 1;
  const colsHtml = buildClientHeadingColsHtml(headingColumns, maxChips, variant);
  if (variant === 'schema') {
    return `<div class="pm-cols-list${maxChips > 0 ? ' nowrap' : ''}"><span class="pm-row-badge">行 ${hRow}</span>${colsHtml}</div>`;
  }
  return `<div class="client-cols-preview"><span class="client-row-badge">行 ${hRow}</span>${colsHtml}</div>`;
}

// ── Excel Preview Modal ───────────────────────────────────────
let _xlsActiveSheet = 0;
let _xlsSheets = [];
let _xlsJobId = null;
let _xlsResult = null;
// When true (opened from 発注一覧), hide the Client Heading bar (A/B/C chips + apply/save/customize).
let _xlsHideClientHeadingBar = false;

function _setXlsClientHeadingBarVisible(visible) {
  const bar = document.getElementById('xlsClientHeadingBar');
  const modal = document.getElementById('xlsModal');
  // Always keep the client-format bar available so Save can target order_items_<code>.
  // fromOrderList only hides chips / apply / customize (via CSS on .xls-from-order-list).
  if (modal) modal.classList.toggle('xls-from-order-list', !!_xlsHideClientHeadingBar);
  if (!bar) return;
  if (!visible && !_xlsHideClientHeadingBar) {
    bar.classList.add('xls-client-bar-hidden');
    bar.style.display = 'none';
  } else {
    bar.classList.remove('xls-client-bar-hidden');
    bar.style.display = '';
  }
}

/** True for haibukiya-style date headers: 11/9（月） / 11/9（月）変更 */
function _isHaiDateHeader(label) {
  const s = String(label || '').trim();
  return /^\d{1,2}\s*[/／月]\s*\d{1,2}/.test(s);
}

function _isBlankOrderCell(val) {
  const s = String(val ?? '').trim();
  return !s || s === '-' || s === '—' || s === '－' || s === '・';
}

/** Drop date/変更 columns that are empty in every row before DB save. */
function _stripEmptyDateColumnsFromRows(rows) {
  if (!Array.isArray(rows) || !rows.length) return rows || [];
  const dateKeys = [];
  const seen = new Set();
  rows.forEach(row => {
    Object.keys(row || {}).forEach(k => {
      if (seen.has(k)) return;
      if (_isHaiDateHeader(k)) {
        seen.add(k);
        dateKeys.push(k);
      }
    });
  });
  const keep = new Set(
    dateKeys.filter(k => rows.some(r => !_isBlankOrderCell(r?.[k])))
  );
  return rows.map(row => {
    const out = {};
    Object.keys(row || {}).forEach(k => {
      if (_isHaiDateHeader(k)) {
        if (!keep.has(k)) return;
        if (_isBlankOrderCell(row[k])) return;
      }
      out[k] = row[k];
    });
    return out;
  });
}

/** Build order_items row dicts from the active spreadsheet sheet + column headers. */
function _buildOrderItemRowsFromSheet(sheet) {
  if (!sheet || !Array.isArray(sheet.rows) || sheet.rows.length === 0) return [];
  let headers = [];
  let startRow = 0;
  if (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) {
    headers = sheet.clientHeaders.map(h => String(h ?? '').trim());
    startRow = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx + 1 : 0;
  } else if (sheet.hasHeader && sheet.headerIdx >= 0 && sheet.headerIdx < sheet.rows.length) {
    headers = (sheet.rows[sheet.headerIdx] || []).map(c => String(c ?? '').trim());
    startRow = sheet.headerIdx + 1;
  } else if (Array.isArray(sheet.customHeaders) && sheet.customHeaders.length > 0) {
    headers = sheet.customHeaders.map(h => String(h ?? '').trim());
    startRow = 0;
  } else {
    return [];
  }
  while (headers.length && !headers[headers.length - 1]) headers.pop();
  if (!headers.length) return [];

  const out = [];
  for (let i = startRow; i < sheet.rows.length; i++) {
    const r = sheet.rows[i] || [];
    const dict = {};
    let any = false;
    const maxCi = Math.max(headers.length, r.length);
    for (let ci = 0; ci < maxCi; ci++) {
      const key = (ci < headers.length && headers[ci]) ? headers[ci] : `col_${ci}`;
      const val = r[ci] != null ? String(r[ci]) : '';
      dict[key] = val;
      if (val.trim()) any = true;
    }
    if (any) out.push(dict);
  }
  return _stripEmptyDateColumnsFromRows(out);
}

function _pickSheetForOrderItemsSave() {
  if (!Array.isArray(_xlsSheets) || !_xlsSheets.length) return null;
  const active = _xlsSheets[_xlsActiveSheet];
  if (active && active.name !== 'Full Text') return active;
  const named = _xlsSheets.find(s => s && /発注/.test(String(s.name || '')));
  if (named) return named;
  return _xlsSheets.find(s => s && s.name !== 'Full Text') || active || null;
}
let _xlsDirty = false;
let _xlsHtmlMode = false;
let _xlsAllClients = [];

function _markXlsDirty(dirty) {
  _xlsDirty = !!dirty;
  const saveBtn = document.getElementById('xlsSaveBtn');
  if (!saveBtn) return;
  // Always keep Save enabled so grid → order_items_<client> can be written anytime.
  saveBtn.disabled = false;
  saveBtn.classList.toggle('is-dirty', _xlsDirty);
  saveBtn.textContent = _xlsDirty ? '💾 保存*' : '💾 保存';
}

function _colLetter(i) {
  let n = i, s = '';
  do { s = String.fromCharCode(65 + (n % 26)) + s; n = Math.floor(n / 26) - 1; } while (n >= 0);
  return s;
}

function _cleanExcelCell(val) {
  if (val == null) return '';
  let s = String(val);
  if (/^Unnamed:\s*\d+$/i.test(s.trim())) return '';
  s = s.replace(/^(\d{4}-\d{2}-\d{2}) 00:00:00$/, '$1');
  return s;
}

function _parseClientHeadingCols(client) {
  if (!client || !client.heading_columns) return [];
  return String(client.heading_columns)
    .split(/[,、\n]+/)
    .map(s => s.trim())
    .filter(Boolean);
}

async function _ensureXlsClientsLoaded(force = false) {
  if (!force) {
    if (_xlsAllClients.length) return _xlsAllClients;
    if (Array.isArray(_clientsAllList) && _clientsAllList.length) {
      _xlsAllClients = _clientsAllList;
      return _xlsAllClients;
    }
  }
  try {
    const res = await dbFetch('/api/db/clients');
    if (res && res.ok) _xlsAllClients = await res.json();
  } catch {}
  return _xlsAllClients;
}

function _getXlsSelectedClient() {
  const sel = document.getElementById('xlsClientSelect');
  const cid = sel?.value ? parseInt(sel.value, 10) : null;
  return cid ? (_xlsAllClients.find(c => c.id === cid) || null) : null;
}

function _updateXlsClientBarUI() {
  const previewEl  = document.getElementById('xlsClientColsPreview');
  const applyBtn   = document.getElementById('xlsApplyClientHeadingBtn');
  const saveBtn    = document.getElementById('xlsSaveToClientHeadingBtn');
  const editBtn    = document.getElementById('xlsEditClientHeadingBtn');
  const baseDateEl = document.getElementById('xlsHeadingBaseDate');
  const client     = _getXlsSelectedClient();
  const sheet      = _xlsSheets[_xlsActiveSheet] || null;

  if (baseDateEl) {
    const targetVal = sheet ? (sheet.headingBaseDate || _detectSheetInitialIsoDate(sheet) || '') : '';
    if (document.activeElement !== baseDateEl || !sheet) {
      baseDateEl.value = targetVal;
    }
    baseDateEl.disabled = !sheet;
  }

  if (previewEl) {
    if (client) {
      const cols = _parseClientHeadingCols(client).map(c => _formatHeadingWithDate(c, sheet));
      const formattedCols = cols.length ? cols.join(', ') : (client.heading_columns || '');
      previewEl.innerHTML = buildClientHeadingFormatHtml(client.header_row, formattedCols, 0, 'schema');
    } else {
      previewEl.innerHTML = '<span class="sheet-unassigned" style="font-size:11px">Select a client to view or apply its heading format</span>';
    }
  }

  const isApplied = !!(client && sheet && sheet.clientHeadingId != null && String(sheet.clientHeadingId) === String(client.id));
  if (applyBtn) {
    applyBtn.disabled = !client || _parseClientHeadingCols(client).length === 0;
    applyBtn.classList.toggle('active', isApplied);
    applyBtn.textContent = isApplied ? '✓ Client Heading Active' : '✓ Apply Client Heading';
  }
  if (saveBtn) saveBtn.disabled = !client;
  if (editBtn) editBtn.disabled = !client;
}

function _extractOrderDate(res) {
  if (!res) return null;
  const dateRe = /(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)/;
  const compactDate = (s) => String(s || '').replace(/\s+/g, '');

  // Prefer already-extracted 発注日 from dedicated greenwald / fusui / joso / client rows.
  const extractedLists = [
    res.greenwald_extracted_rows,
    res.fusui_extracted_rows,
    res.joso_extracted_rows,
    res.paddle_extracted_rows,
  ];
  for (const list of extractedLists) {
    if (!Array.isArray(list)) continue;
    for (const row of list) {
      if (!row || typeof row !== 'object') continue;
      const v = compactDate(row['発注日'] || '');
      if (dateRe.test(v)) return v.match(dateRe)[1].replace(/\s+/g, '');
    }
  }
  const sheets = Array.isArray(res.custom_sheets) ? res.custom_sheets : [];
  for (const sheet of sheets) {
    const rows = sheet && Array.isArray(sheet.rows) ? sheet.rows : [];
    if (rows.length < 2) continue;
    const hdr = (rows[0] || []).map(c => String(c ?? ''));
    const di = hdr.findIndex(h => String(h).includes('発注日'));
    if (di < 0) continue;
    for (let ri = 1; ri < rows.length; ri++) {
      const v = compactDate((rows[ri] || [])[di]);
      if (dateRe.test(v)) return v.match(dateRe)[1].replace(/\s+/g, '');
    }
  }

  const tables = res.tables || res.docling?.tables || [];
  for (const tbl of tables) {
    const rows = tbl.data || [];
    if (!rows.length) continue;
    const cells = [];
    for (const row of rows) {
      for (const val of Object.values(row)) cells.push(String(val || '').trim());
    }
    for (let i = 0; i < cells.length; i++) {
      if (cells[i].includes('発注日') && !cells[i].includes('店着')) {
        const same = cells[i].match(dateRe);
        if (same) return compactDate(same[1]);
        for (let j = i + 1; j < Math.min(i + 5, cells.length); j++) {
          const m = cells[j].match(dateRe);
          if (m) return compactDate(m[1]);
        }
      }
    }
  }
  const text = String(res.fused_text || res.text || '').normalize('NFKC');
  // 風水 fax OCR often misreads 発注日 as 禿注目 / 尭注日 / 死注日.
  const orderLabelRe = /(?:発|尭|韋|死|禿|飛)?注[日目]|発注/;
  const m = text.match(/(?:発|尭|韋|死|禿|飛)?注[日目][：:\s]*(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)/);
  if (m) return compactDate(m[1]);
  // Label and date often land on consecutive OCR / CSV lines (e.g. 禿注目\n2026年11月7日).
  const lines = text.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
  for (let i = 0; i < lines.length; i++) {
    if (!orderLabelRe.test(lines[i]) || /納品|店着|神品/.test(lines[i])) continue;
    const onLine = lines[i].match(dateRe);
    if (onLine) return compactDate(onLine[1]);
    for (let j = i + 1; j < Math.min(i + 5, lines.length); j++) {
      if (/納品指定|納品場所|納品期所/.test(lines[j])) continue;
      const next = lines[j].match(dateRe);
      if (next) return compactDate(next[1]);
    }
  }
  return null;
}

/** Fill blank 発注日 cells from letterhead / extracted date. Never drop the column. */
function _fillOrderDateColumn(headers, bodyRows, res) {
  const hdrs = Array.isArray(headers) ? headers.map(c => String(c ?? '')) : [];
  const dateIdx = hdrs.findIndex(h => h.includes('発注日'));
  if (dateIdx < 0 || !Array.isArray(bodyRows)) return bodyRows;
  let orderDate = '';
  for (const row of bodyRows) {
    const v = String((row || [])[dateIdx] || '').trim();
    if (v) { orderDate = v; break; }
  }
  if (!orderDate) orderDate = _extractOrderDate(res) || '';
  if (!orderDate) return bodyRows;
  return bodyRows.map(r => {
    const copy = Array.isArray(r) ? r.slice() : [];
    while (copy.length < hdrs.length) copy.push('');
    if (!String(copy[dateIdx] || '').trim()) copy[dateIdx] = orderDate;
    return copy;
  });
}

/** Ensure 発注日 exists and is filled for 風水プロジェクト. Never keep 納品指定日. */
function _fillFusuiDateColumns(headers, bodyRows, res) {
  let hdrs = Array.isArray(headers) ? headers.map(c => String(c ?? '')) : [];
  let body = Array.isArray(bodyRows) ? bodyRows.map(r => Array.isArray(r) ? r.slice() : []) : [];
  // Drop 納品指定日 if an older extract added it.
  const dropIdx = hdrs
    .map((h, i) => (String(h).includes('納品指定日') ? i : -1))
    .filter(i => i >= 0);
  if (dropIdx.length) {
    const keep = hdrs.map((_, i) => i).filter(i => !dropIdx.includes(i));
    hdrs = keep.map(i => hdrs[i]);
    body = body.map(r => keep.map(i => r[i] ?? ''));
  }
  if (!hdrs.some(h => h.includes('発注日'))) {
    hdrs = ['発注日', ...hdrs];
    body = body.map(r => ['', ...r]);
  }
  body = _fillOrderDateColumn(hdrs, body, res);
  return { headers: hdrs, body };
}

function _extractJosoNouki(res) {
  if (!res) return null;
  const compact = (s) => String(s || '').replace(/\s+/g, '');
  const dateRe = /(\d{4}\s*[年\/\.\-]\s*\d{1,2}\s*[月\/\.\-]\s*\d{1,2}\s*日?(?:\s*[\(（]\s*[月火水木金土日]\s*[\)）])?|\d{8}|\d{4}\/\d{1,2}\/\d{1,2})/;
  const norm = (s) => {
    const m = String(s || '').match(dateRe);
    if (!m) return '';
    let t = compact(m[1]).replace(/[年.\-]/g, '/').replace(/月/g, '/').replace(/日/g, '');
    if (/^\d{8}$/.test(t)) t = `${t.slice(0,4)}/${t.slice(4,6)}/${t.slice(6,8)}`;
    const wd = String(s || '').match(/[\(（]\s*([月火水木金土日])\s*[\)）]/);
    if (wd && !t.includes('(') && !t.includes('（')) t = `${t}(${wd[1]})`;
    return t;
  };
  const skip = compact(_extractOrderDate(res) || '').replace(/\//g, '');
  for (const list of [res.joso_extracted_rows, res.paddle_extracted_rows]) {
    if (!Array.isArray(list)) continue;
    for (const row of list) {
      if (!row || typeof row !== 'object') continue;
      const v = norm(row['納期'] || row['納品日'] || '');
      if (v && compact(v).replace(/\(/g, '').replace(/\)/g, '').replace(/\//g, '') !== skip) return v;
    }
  }
  const text = String(res.fused_text || res.text || '').normalize('NFKC');
  const lines = text.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
  for (let i = 0; i < lines.length; i++) {
    if (!/納期|納品日|納品/.test(lines[i]) || /発注日/.test(lines[i])) continue;
    const onLine = norm(lines[i]);
    if (onLine && compact(onLine).replace(/[()（）\/]/g, '') !== skip) return onLine;
    for (let j = i + 1; j < Math.min(i + 5, lines.length); j++) {
      if (/発注日/.test(lines[j])) continue;
      const next = norm(lines[j]);
      if (next && compact(next).replace(/[()（）\/]/g, '') !== skip) return next;
    }
  }
  // Weekday-marked date that isn't 発注日.
  for (const ln of lines) {
    if (/発注/.test(ln)) continue;
    if (!/[\(（]\s*[月火水木金土日]\s*[\)）]/.test(ln)) continue;
    const v = norm(ln);
    if (v && compact(v).replace(/[()（）\/]/g, '') !== skip) return v;
  }
  return null;
}

/** Ensure 発注日 / 納期 / OCR No. for 常総 — 発注日 always first; never drop blanks when CSV has values. */
function _fillJosoMetaColumns(headers, bodyRows, res) {
  let hdrs = Array.isArray(headers) ? headers.map(c => String(c ?? '')) : [];
  let body = Array.isArray(bodyRows) ? bodyRows.map(r => Array.isArray(r) ? r.slice() : []) : [];

  // Normalize OCR No. header name.
  hdrs = hdrs.map(h => (/^ocr\s*no\.?$/i.test(String(h).replace(/\s+/g, '')) || h === 'OCRno' ? 'OCR No.' : h));

  // Rebuild in fixed order: 発注日 → 納期 → OCR No. → remaining product columns.
  const preferred = ['発注日', '納期', 'OCR No.'];
  const findIdx = (name) => {
    if (name === 'OCR No.') return hdrs.findIndex(h => h === 'OCR No.' || /^ocr/i.test(h));
    return hdrs.findIndex(h => String(h).includes(name));
  };
  const used = new Set();
  const newHdrs = [];
  const indexMap = [];
  for (const name of preferred) {
    const idx = findIdx(name);
    if (idx >= 0) {
      newHdrs.push(hdrs[idx]);
      indexMap.push(idx);
      used.add(idx);
    } else {
      newHdrs.push(name);
      indexMap.push(-1);
    }
  }
  hdrs.forEach((h, i) => {
    if (used.has(i)) return;
    newHdrs.push(h);
    indexMap.push(i);
  });
  body = body.map(r => {
    const src = Array.isArray(r) ? r : [];
    return indexMap.map(i => (i >= 0 ? (src[i] ?? '') : ''));
  });
  hdrs = newHdrs;

  body = _fillOrderDateColumn(hdrs, body, res);

  const noukiIdx = hdrs.findIndex(h => h.includes('納期'));
  if (noukiIdx >= 0) {
    let nouki = '';
    for (const row of body) {
      const v = String((row || [])[noukiIdx] || '').trim();
      if (v) { nouki = v; break; }
    }
    if (!nouki) nouki = _extractJosoNouki(res) || '';
    if (nouki) {
      body = body.map(r => {
        const copy = Array.isArray(r) ? r.slice() : [];
        while (copy.length < hdrs.length) copy.push('');
        if (!String(copy[noukiIdx] || '').trim()) copy[noukiIdx] = nouki;
        return copy;
      });
    }
  }

  // OCR No. — never leave empty when the cell/name starts with digits.
  const ocrIdx = hdrs.findIndex(h => h === 'OCR No.' || /^ocr/i.test(h));
  const nameIdx = hdrs.findIndex(h => h.includes('商品名'));
  if (ocrIdx >= 0) {
    body = body.map(r => {
      const copy = Array.isArray(r) ? r.slice() : [];
      while (copy.length < hdrs.length) copy.push('');
      if (String(copy[ocrIdx] || '').trim()) return copy;
      const name = nameIdx >= 0 ? String(copy[nameIdx] || '').trim() : '';
      const m = name.match(/^(\d{2,4})(.+)$/);
      if (m && /[ぁ-んァ-ン一-龯A-Za-z(（]/.test(m[2])) {
        copy[ocrIdx] = m[1];
        if (nameIdx >= 0) copy[nameIdx] = m[2].trim();
      }
      return copy;
    });
  }
  return { headers: hdrs, body };
}

function _applyClientHeadingToSheet(sheet, client) {
  if (!sheet || !client) return false;
  const cols = _parseClientHeadingCols(client);
  if (!cols.length) {
    showToast(`${client.name_ja || client.code} has no heading columns configured`, true);
    return false;
  }
  // 常総: physically reorder columns — 発注日 first (labels alone leave data misaligned).
  if (_isJosoClient(client)) {
    const hIdx = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx : 0;
    let hdr = Array.isArray(sheet.rows?.[hIdx])
      ? sheet.rows[hIdx].map(c => String(c ?? ''))
      : cols.slice();
    let body = (sheet.rows || [])
      .filter((_, i) => i !== hIdx)
      .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []));
    const resCtx = typeof _xlsResult !== 'undefined' ? _xlsResult : (typeof currentResult !== 'undefined' ? currentResult : null);
    const filled = _fillJosoMetaColumns(hdr.length ? hdr : cols, body, resCtx);
    sheet.rows = [filled.headers, ...filled.body];
    sheet.hasHeader = true;
    sheet.headerIdx = 0;
    sheet.clientHeaders = filled.headers.slice();
    sheet.clientHeadingId = client.id;
    _markXlsDirty(true);
    _renderXlsGrid(sheet);
    _updateXlsClientBarUI();
    return true;
  }
  // 灰吹屋 / ローゼン / 千葉_群馬: client config owns the fixed left columns only.
  // Keep this sheet's date headers so another week's template cannot cover
  // 入り数/原価/総数 or the delivery quantities.
  // なのはな: trust OCR headers (注文No|商品名|規格容量|納入価格|date|C / P|総数).
  if (_isHaibukiyaClient(client) || _isRosenClient(client) || _isNanohanaClient(client) || _isChibaGunmaWeeklyClient(client) || _isChibaAutoClient(client)) {
    const hIdx = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx : 0;
    const rowHdr = Array.isArray(sheet.rows?.[hIdx]) ? sheet.rows[hIdx].map(c => String(c || '')) : [];
    if (_isNanohanaClient(client)) {
      const hIdx2 = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx : 0;
      const lower = Array.isArray(sheet.rows?.[hIdx2]) ? sheet.rows[hIdx2].map(c => String(c || '')) : rowHdr;
      const upper = hIdx2 > 0 && Array.isArray(sheet.rows?.[hIdx2 - 1])
        ? sheet.rows[hIdx2 - 1].map(c => String(c || ''))
        : [];
      if (lower.includes('規格容量') || lower.includes('C／P') || lower.includes('C / P') || String(upper[0] || '').includes('注文')) {
        sheet.clientHeaders = _nanohanaDualHeaders(upper.length ? upper : lower, lower);
      } else {
        sheet.clientHeaders = rowHdr.map(c => String(c || ''));
      }
    } else if (_isChibaAutoClient(client)) {
      // PDF: 品目 | 単位 | MM/DD weekdays | 総計 — keep sheet dates.
      const preferFixed = ['品目', '単位'];
      const maxCols = Math.max(rowHdr.length, ...(sheet.rows || []).map(r => r.length), preferFixed.length);
      const merged = [];
      for (let ci = 0; ci < maxCols; ci++) {
        const cell = String(rowHdr[ci] || '');
        if (ci < preferFixed.length && !_isChibaGunmaDateHeader(cell) && !/^総計$|^合計$/.test(cell)) {
          merged.push(preferFixed[ci]);
        } else if (cell) {
          merged.push(_formatHeadingWithDate(cell, sheet));
        } else {
          merged.push('');
        }
      }
      while (merged.length && !merged[merged.length - 1]) merged.pop();
      sheet.clientHeaders = merged;
      if (Array.isArray(sheet.rows?.[hIdx])) {
        const hdrRow = sheet.rows[hIdx].map(c => String(c ?? ''));
        for (let ci = 0; ci < preferFixed.length && ci < hdrRow.length; ci++) {
          const cell = String(hdrRow[ci] || '');
          if (!_isChibaGunmaDateHeader(cell) && !/^総計$|^合計$/.test(cell)) {
            hdrRow[ci] = preferFixed[ci];
          }
        }
        sheet.rows[hIdx] = hdrRow;
      }
    } else if (_isChibaGunmaWeeklyClient(client)) {
      // PDF: 産地 | 品目 | 規格 | weekday dates — never overlay template onto date cols.
      const preferFixed = ['産地', '品目', '規格'];
      const maxCols = Math.max(rowHdr.length, ...(sheet.rows || []).map(r => r.length), preferFixed.length);
      const merged = [];
      for (let ci = 0; ci < maxCols; ci++) {
        const cell = String(rowHdr[ci] || '');
        if (/^\(?日付列\)?$/i.test(cell)) {
          // Keep slot but don't show placeholder — prefer existing date formatting.
          merged.push(_formatHeadingWithDate(cell, sheet) || cell);
          continue;
        }
        if (ci < preferFixed.length && !_isChibaGunmaDateHeader(cell) && !/^総計$|^合計$/.test(cell)) {
          merged.push(preferFixed[ci]);
        } else if (cell) {
          merged.push(_formatHeadingWithDate(cell, sheet));
        } else {
          merged.push('');
        }
      }
      while (merged.length && !merged[merged.length - 1]) merged.pop();
      sheet.clientHeaders = merged;
      // Sync header row labels so grid body headers match (産地/品目/規格).
      if (Array.isArray(sheet.rows?.[hIdx])) {
        const hdrRow = sheet.rows[hIdx].map(c => String(c ?? ''));
        for (let ci = 0; ci < preferFixed.length && ci < Math.max(hdrRow.length, preferFixed.length); ci++) {
          const cell = String(hdrRow[ci] || '');
          if (!_isChibaGunmaDateHeader(cell) && !/^総計$|^合計$/.test(cell)) {
            hdrRow[ci] = preferFixed[ci];
          }
        }
        sheet.rows[hIdx] = hdrRow;
      }
    } else {
      const fixedCols = cols.filter(c => !_parseWeekdayHeadingToken(c) && !_isDateColumn(c));
      const nFixed = fixedCols.length;
      // Width follows the sheet, not a longer stale template with another week.
      const maxCols = Math.max(rowHdr.length, ...(sheet.rows || []).map(r => r.length), nFixed);
      const merged = [];
      for (let ci = 0; ci < maxCols; ci++) {
        if (ci < nFixed && fixedCols[ci]) {
          merged.push(_formatHeadingWithDate(fixedCols[ci], sheet));
        } else if (rowHdr[ci]) {
          merged.push(_formatHeadingWithDate(String(rowHdr[ci]), sheet));
        } else {
          merged.push('');
        }
      }
      while (merged.length && !merged[merged.length - 1]) merged.pop();
      sheet.clientHeaders = merged;
    }
    if (!sheet.headingBaseDate) {
      const iso = _detectSheetInitialIsoDate({ ...sheet, clientHeaders: sheet.clientHeaders, headingBaseDate: null });
      if (iso) sheet.headingBaseDate = iso;
    }
  } else if (_isSantokuClient(client)) {
    const hIdx = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx : 0;
    const rowHdr = Array.isArray(sheet.rows?.[hIdx]) ? sheet.rows[hIdx].map(c => String(c || '')) : [];
    const body = (sheet.rows || [])
      .filter((_, ri) => ri !== hIdx)
      .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []));
    const baseIso = sheet.headingBaseDate || _detectSheetInitialIsoDate(sheet) || '';
    const norm = _normalizeSantokuOrderRows(rowHdr, body, baseIso);
    sheet.rows = [norm.header, ...norm.body];
    sheet.hasHeader = true;
    sheet.headerIdx = 0;
    sheet.clientHeaders = norm.header.slice();
    if (baseIso) sheet.headingBaseDate = baseIso;
  } else {
    sheet.clientHeaders = cols.map(c => _formatHeadingWithDate(c, sheet));
  }
  sheet.clientHeadingId = client.id;
  _markXlsDirty(true);
  _renderXlsGrid(sheet);
  _updateXlsClientBarUI();
  return true;
}

async function _refreshXlsClientsAfterEdit() {
  await _ensureXlsClientsLoaded(true);
  if (typeof loadHomeUploadClients === 'function') await loadHomeUploadClients(false);
  const modal = document.getElementById('xlsModal');
  if (!modal || modal.classList.contains('hidden')) return;
  const sel = document.getElementById('xlsClientSelect');
  if (sel) {
    const prev = sel.value;
    sel.innerHTML = '<option value="">— 取引先を選択 —</option>' +
      _xlsAllClients.map(c => `<option value="${c.id}">${esc(c.name_ja)}${c.name_en ? ' / ' + esc(c.name_en) : ''}</option>`).join('');
    sel.value = prev;
  }
  const sheet = _xlsSheets[_xlsActiveSheet];
  if (sheet && sheet.clientHeadingId != null) {
    const c = _xlsAllClients.find(x => String(x.id) === String(sheet.clientHeadingId));
    if (c) {
      // Re-apply via helper so 灰吹屋 keeps document-week date columns.
      sheet.clientHeadingId = null;
      _applyClientHeadingToSheet(sheet, c);
      return;
    }
  }
  _updateXlsClientBarUI();
  if (sheet) _renderXlsGrid(sheet);
}

function _parseMdToRows(md) {
  const lines = md.split('\n').map(l => l.trim()).filter(l => l);
  const rows = [];
  for (const line of lines) {
    if (!line.startsWith('|')) continue;
    if (line.includes('-') && line.replace(/[\s|:\-]/g, '').length === 0) continue;
    const cells = line.replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
    if (cells.some(c => c.length > 0)) rows.push(cells);
  }
  return rows;
}

function _detectHeaderRow(rows) {
  if (!rows || rows.length === 0) return -1;
  const HEADER_KEYWORDS = [
    '商品名', '品名', '品目', '規格', '故格', '入数', '入曲', '数量', '単価', '単仙', '金額', '金領',
    '品名・規格', '商品コード', 'コード', '品番', '摘要', '備考',
    '納品日', '発注日', '注文番号', '伝票番号', '個数', '箱数',
    'item', 'description', 'qty', 'quantity', 'price', 'amount', 'total'
  ];

  let bestIdx = -1;
  let bestScore = 0;

  rows.forEach((row, idx) => {
    if (!row || !Array.isArray(row)) return;
    let score = 0;
    const rowText = row.map(c => String(c || '').trim());
    rowText.forEach(cell => {
      if (!cell) return;
      for (const kw of HEADER_KEYWORDS) {
        if (cell.includes(kw)) {
          score += 2;
          break;
        }
      }
    });
    const filledCols = rowText.filter(c => c.length > 0).length;
    if (score >= 2 && filledCols >= 3) {
      score += filledCols;
    }
    if (score > bestScore) {
      bestScore = score;
      bestIdx = idx;
    }
  });

  return bestScore >= 4 ? bestIdx : -1;
}

function _bboxToTable(lines) {
  if (!lines || !lines.length || !lines[0] || !lines[0].bbox) return null;
  const annotated = lines.map(ln => {
    const xs = ln.bbox.map(pt => pt[0]);
    const ys = ln.bbox.map(pt => pt[1]);
    const xMin = Math.min(...xs), xMax = Math.max(...xs);
    return { text: ln.text, y: Math.min(...ys), x: xMin, cx: (xMin + xMax) / 2 };
  }).sort((a, b) => a.y - b.y);

  const groups = [];
  for (const item of annotated) {
    const match = groups.find(g => Math.abs(item.y - g.refY) <= 40);
    if (match) match.items.push(item);
    else groups.push({ refY: item.y, items: [item] });
  }
  if (groups.length < 1) return null;

  // Detect header row from raw text groupings first
  const rawRows = groups.map(g => ({ cells: g.items.sort((a, b) => a.x - b.x).map(i => i.text) }));
  const maxCols = Math.max(...rawRows.map(r => r.cells.length));
  const detected = _detectHeaderRow(rawRows.map(r => r.cells));
  const headerIdx = detected >= 0 ? detected : groups.findIndex(g => g.items.length === maxCols);

  // Build column boundaries from the header row using center-x of each header item.
  // This ensures data rows snap every OCR hit to the correct column index, filling
  // empty cells with '' so no column is silently dropped (e.g. '0' in date columns).
  const headerItems = groups[headerIdx].items.sort((a, b) => a.x - b.x);
  const nCols = headerItems.length;
  if (nCols < 2) return { rows: rawRows, maxCols, headerIdx };

  const colCxs = headerItems.map(it => it.cx);
  const bounds = [];
  for (let i = 0; i < colCxs.length - 1; i++) {
    bounds.push((colCxs[i] + colCxs[i + 1]) / 2);
  }
  bounds.push(Infinity);

  function assignCol(cx) {
    for (let i = 0; i < bounds.length; i++) { if (cx < bounds[i]) return i; }
    return bounds.length - 1;
  }

  const rows = groups.map(g => {
    const cells = Array(nCols).fill('');
    for (const item of g.items) {
      const ci = assignCol(item.cx);
      if (ci < nCols) cells[ci] = cells[ci] ? cells[ci] + ' ' + item.text : item.text;
    }
    return { cells };
  });

  return { rows, maxCols: nCols, headerIdx };
}

function _normaliseDataRows(data) {
  // tbl.data can be Array<Array> (already cells) or Array<Object> (key→value from OCR engine).
  // Always return Array<Array<string>> so _renderXlsGrid can safely call r.length.
  if (!data || !data.length) return null;
  const first = data[0];
  if (Array.isArray(first)) {
    return data.map(row => Array.isArray(row) ? row.map(_cleanExcelCell) : [_cleanExcelCell(row)]);
  }
  if (first === null || typeof first !== 'object') return null;
  const cols = Object.keys(first);
  if (!cols.length) return null;
  const numericKeys = cols.every(c => !isNaN(Number(c)));
  if (numericKeys) {
    // Keys are 0,1,2... — each row's values are the cells; first row may contain header text
    return data.map(r => cols.map(c => _cleanExcelCell(r[c])));
  }
  // Named keys — prepend a header row with cleaned column names
  return [cols.map(_cleanExcelCell), ...data.map(r => cols.map(c => _cleanExcelCell(r[c])))];
}

function _buildSheets(result) {
  if (result.custom_sheets && Array.isArray(result.custom_sheets) && result.custom_sheets.length > 0) {
    return result.custom_sheets.map(s => ({
      name: String(s.name || 'Sheet1'),
      rows: Array.isArray(s.rows) ? s.rows.map(r => Array.isArray(r) ? r.map(_cleanExcelCell) : [_cleanExcelCell(r)]) : [['']],
      hasHeader: !!s.hasHeader,
      headerIdx: s.headerIdx != null ? s.headerIdx : -1,
      customHeaders: Array.isArray(s.customHeaders) ? [...s.customHeaders] : [],
      clientHeaders: Array.isArray(s.clientHeaders) ? [...s.clientHeaders] : [],
      clientHeadingId: s.clientHeadingId != null ? s.clientHeadingId : null,
      headingBaseDate: s.headingBaseDate || null,
    }));
  }

  const sheets = [];
  const tables = result.tables || [];
  tables.forEach((tbl, i) => {
    let rows = null;
    if (tbl.data && Array.isArray(tbl.data) && tbl.data.length > 0) {
      rows = _normaliseDataRows(tbl.data);
    }
    if (!rows && tbl.markdown && tbl.markdown.trim()) {
      rows = _parseMdToRows(tbl.markdown);
    }
    if (rows && rows.length > 0) {
      const detected = _detectHeaderRow(rows);
      sheets.push({
        name: tbl.caption ? tbl.caption.substring(0, 20) : ('Table ' + (i + 1)),
        rows,
        hasHeader: detected >= 0,
        headerIdx: detected >= 0 ? detected : 0,
        customHeaders: [],
        clientHeaders: [],
        clientHeadingId: null,
      });
    }
  });

  if (sheets.length === 0) {
    const lines = (result.paddle && result.paddle.lines) || [];
    if (lines.length && lines[0] && lines[0].bbox) {
      const recon = _bboxToTable(lines);
      if (recon && recon.rows.length > 1) {
        const rows = recon.rows.map(r => r.cells);
        const detected = _detectHeaderRow(rows);
        sheets.push({
          name: 'Sheet1',
          rows,
          hasHeader: detected >= 0,
          headerIdx: detected >= 0 ? detected : (recon.headerIdx >= 0 ? recon.headerIdx : 0),
          customHeaders: [],
          clientHeaders: [],
          clientHeadingId: null,
        });
      }
    }
  }

  if (sheets.length === 0) {
    const dsMd = result.deepseek && (result.deepseek.markdown || result.deepseek.text);
    if (dsMd) {
      const rows = _parseMdToRows(dsMd);
      if (rows.length > 1) {
        const detected = _detectHeaderRow(rows);
        sheets.push({
          name: 'Sheet1',
          rows,
          hasHeader: detected >= 0,
          headerIdx: detected >= 0 ? detected : 0,
          customHeaders: [],
          clientHeaders: [],
          clientHeadingId: null,
        });
      }
    }
  }

  const text = result.fused_text || result.text || '';
  if (text) {
    const rows = text.split('\n').filter(l => l.trim()).map(l => [l]);
    sheets.push({ name: 'Full Text', rows, hasHeader: false, headerIdx: -1, customHeaders: [], clientHeaders: [], clientHeadingId: null });
  }

  if (sheets.length === 0) sheets.push({ name: 'Sheet1', rows: [['No data']], hasHeader: false, headerIdx: -1, customHeaders: [], clientHeaders: [], clientHeadingId: null });
  return sheets;
}

const _DOW_CHARS = ['日', '月', '火', '水', '木', '金', '土'];

/** True for delivery/qty date headers like 9/21月, 9/21(月), or bare 月–日. */
function _isDateColumn(header) {
  if (!header) return false;
  const h = String(header).replace(/\s/g, '');
  if (!h) return false;
  // Nanohana / generic date field name
  if (/^(date|日付|納品日|発注日|配達日)$/i.test(h)) return true;
  // 9/21月, 9/21(月), 9/21（月）, 9月21日, bare weekday
  return /\d{1,2}\/\d{1,2}[月火水木金土日]/.test(h) ||
         /\d{1,2}\/\d{1,2}[\(（][月火水木金土日][\)）]/.test(h) ||
         /\d{1,2}月\d{1,2}日/.test(h) ||
         /^[月火水木金土日]$/.test(h);
}

function _parseWeekdayHeadingToken(raw) {
  if (raw == null) return null;
  const s = String(raw).trim();
  if (!s) return null;
  const mParen = s.match(/^(?:(\d{1,2})\s*[\/\.月\-]\s*(\d{1,2})\s*日?\s*)?[\(（]\s*([月火水木金土日])(?:曜日|曜)?\s*[\)）]\s*(.*)$/);
  if (mParen) {
    const extra = (mParen[4] || '').trim();
    if (/\d{1,2}\s*[\/\.月\-]\s*\d{1,2}/.test(extra)) return null;
    return {
      month: mParen[1] ? parseInt(mParen[1], 10) : null,
      day: mParen[2] ? parseInt(mParen[2], 10) : null,
      dow: mParen[3],
      extra,
    };
  }
  const mBare = s.match(/^(?:(\d{1,2})\s*[\/\.月\-]\s*(\d{1,2})\s*日?\s+)?([月火水木金土日])(?:曜日|曜)?(?:\s+(.*))?$/);
  if (mBare) {
    const extra = (mBare[4] || '').trim();
    if (/\d{1,2}\s*[\/\.月\-]\s*\d{1,2}/.test(extra)) return null;
    return {
      month: mBare[1] ? parseInt(mBare[1], 10) : null,
      day: mBare[2] ? parseInt(mBare[2], 10) : null,
      dow: mBare[3],
      extra,
    };
  }
  return null;
}

function _toIsoDateStr(year, month, day) {
  const dt = new Date(year, month - 1, day);
  return `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`;
}

function _inferSheetRefYear(sheet, resultOverride = null) {
  const result = resultOverride || (typeof _xlsResult !== 'undefined' ? _xlsResult : null);
  const jobId = resultOverride?.job_id || (typeof _xlsJobId !== 'undefined' ? _xlsJobId : null);
  const jobMeta = (typeof _orderAllJobs !== 'undefined' && Array.isArray(_orderAllJobs) && jobId)
    ? _orderAllJobs.find(j => j.job_id === jobId)
    : null;
  const titleText = (!resultOverride && typeof document !== 'undefined' ? document.getElementById('xlsTitle')?.textContent : '') || '';
  const candidates = [result?.filename, jobMeta?.filename, titleText, result?.fused_text, result?.text];
  if (sheet && Array.isArray(sheet.rows)) {
    for (const r of sheet.rows.slice(0, 20)) {
      if (Array.isArray(r)) candidates.push(r.join(' '));
    }
  }
  for (const src of candidates) {
    if (!src) continue;
    const ym = String(src).match(/(20\d{2})\s*[\/\.\-年]\s*(\d{1,2})\s*[\/\.\-月]\s*(\d{1,2})/);
    if (ym) return parseInt(ym[1], 10);
  }
  if (jobMeta?.created_at) {
    const jm = String(jobMeta.created_at).match(/(20\d{2})/);
    if (jm) return parseInt(jm[1], 10);
  }
  return new Date().getFullYear();
}

function _parseAnyDateInput(raw, fallbackYear, strictBodyCell = false) {
  if (raw == null) return null;
  const s = String(raw).trim();
  if (!s) return null;
  const yrDefault = fallbackYear || new Date().getFullYear();
  function validDate(yr, mo, da) {
    if (mo < 1 || mo > 12 || da < 1 || da > 31) return false;
    const d = new Date(yr, mo - 1, da);
    return d.getFullYear() === yr && d.getMonth() === mo - 1 && d.getDate() === da;
  }
  let m = s.match(/(?:^|[^\d])(20\d{2})\s*[\/\.\-年]\s*(\d{1,2})\s*[\/\.\-月]\s*(\d{1,2})\s*日?(?:\s*[\(（]?\s*([月火水木金土日])(?:曜日|曜)?\s*[\)）]?)?(?=$|[^\d])/);
  if (m) {
    const yr = parseInt(m[1], 10), mo = parseInt(m[2], 10), da = parseInt(m[3], 10);
    if (validDate(yr, mo, da)) return { year: yr, month: mo, day: da, dow: m[4] || null };
  }
  m = s.match(/(?:^|[^\d\/\.年\-])(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:\s*[\(（]?\s*([月火水木金土日])(?:曜日|曜)?\s*[\)）]?)?(?=$|[^\d])/);
  if (m) {
    const mo = parseInt(m[1], 10), da = parseInt(m[2], 10);
    if (validDate(yrDefault, mo, da)) return { year: yrDefault, month: mo, day: da, dow: m[3] || null };
  }
  m = s.match(/(?:^|[^\d\/\.年\-])(\d{1,2})\s*[\/\.\-]\s*(\d{1,2})\s*日?\s*[\(（]?\s*([月火水木金土日])(?:曜日|曜)?\s*[\)）]?(?=$|[^月火水木金土日曜\d])/);
  if (m) {
    const mo = parseInt(m[1], 10), da = parseInt(m[2], 10);
    if (validDate(yrDefault, mo, da)) return { year: yrDefault, month: mo, day: da, dow: m[3] };
  }
  if (strictBodyCell) return null;
  m = s.match(/^\s*(\d{1,2})\s*[\/\.\-]\s*(\d{1,2})\s*(?:[\(（]\s*([月火水木金土日])(?:曜日|曜)?\s*[\)）])?(?:\s+.*)?$/);
  if (m) {
    const mo = parseInt(m[1], 10), da = parseInt(m[2], 10);
    if (validDate(yrDefault, mo, da)) return { year: yrDefault, month: mo, day: da, dow: m[3] || null };
  }
  return null;
}

function _extractSheetWeekdayDates(sheet, resultOverride = null) {
  if (sheet && sheet.headingBaseDate) {
    const bm = String(sheet.headingBaseDate).trim().match(/^(20\d{2})-(\d{1,2})-(\d{1,2})$/);
    if (bm) {
      const yr = parseInt(bm[1], 10), mo = parseInt(bm[2], 10), da = parseInt(bm[3], 10);
      const baseDt = new Date(yr, mo - 1, da);
      if (!isNaN(baseDt.getTime())) {
        const dowMap = {};
        for (let off = 0; off < 7; off++) {
          const dt = new Date(yr, mo - 1, da + off);
          const dow = _DOW_CHARS[dt.getDay()];
          dowMap[dow] = `${dt.getMonth() + 1}/${dt.getDate()}`;
        }
        return dowMap;
      }
    }
  }
  const result = resultOverride || (typeof _xlsResult !== 'undefined' ? _xlsResult : null);
  const jobId = resultOverride?.job_id || (typeof _xlsJobId !== 'undefined' ? _xlsJobId : null);
  const jobMeta = (typeof _orderAllJobs !== 'undefined' && Array.isArray(_orderAllJobs) && jobId)
    ? _orderAllJobs.find(j => j.job_id === jobId)
    : null;
  const titleText = (!resultOverride && typeof document !== 'undefined' ? document.getElementById('xlsTitle')?.textContent : '') || '';
  const filename = result?.filename || jobMeta?.filename || titleText || '';

  const docChunks = [];
  if (sheet && Array.isArray(sheet.rows)) {
    for (const r of sheet.rows) {
      if (Array.isArray(r)) {
        const line = r.map(c => (c != null ? String(c).trim() : '')).filter(Boolean).join(' ');
        if (line) docChunks.push(line);
      }
    }
  }
  if (result && Array.isArray(result.tables)) {
    for (const tbl of result.tables) {
      if (!tbl) continue;
      if (tbl.caption) docChunks.push(String(tbl.caption));
      if (tbl.markdown) docChunks.push(String(tbl.markdown));
      if (Array.isArray(tbl.data)) {
        for (const row of tbl.data) {
          if (Array.isArray(row)) {
            docChunks.push(row.map(c => (c != null ? String(c) : '')).join(' '));
          } else if (row && typeof row === 'object') {
            docChunks.push(Object.keys(row).join(' '));
            docChunks.push(Object.values(row).map(v => (v != null ? String(v) : '')).join(' '));
          }
        }
      }
    }
  }
  const paddleLines = result?.paddle?.lines;
  if (Array.isArray(paddleLines) && paddleLines.length) {
    const pts = paddleLines
      .filter(ln => ln && ln.text)
      .map(ln => ({
        text: String(ln.text).trim(),
        y: Array.isArray(ln.bbox) && ln.bbox.length ? Math.min(...ln.bbox.map(p => p[1])) : 0,
        x: Array.isArray(ln.bbox) && ln.bbox.length ? Math.min(...ln.bbox.map(p => p[0])) : 0,
      }))
      .sort((a, b) => a.y - b.y || a.x - b.x);
    const rowGroups = [];
    for (const pt of pts) {
      const g = rowGroups.find(gr => Math.abs(pt.y - gr.refY) <= 18);
      if (g) g.items.push(pt);
      else rowGroups.push({ refY: pt.y, items: [pt] });
    }
    for (const g of rowGroups) {
      g.items.sort((a, b) => a.x - b.x);
      docChunks.push(g.items.map(i => i.text).join(' '));
    }
  }
  for (const txt of [
    result?.fused_text,
    result?.text,
    result?.deepseek?.markdown,
    result?.deepseek?.text,
    result?.docling?.markdown,
    result?.docling?.text,
  ]) {
    if (txt) docChunks.push(String(txt));
  }

  let refYear = new Date().getFullYear();
  let foundYear = false;
  for (const src of [filename, ...docChunks]) {
    if (!src) continue;
    const ym = String(src).match(/(20\d{2})\s*[\/\.\-年]\s*(\d{1,2})\s*[\/\.\-月]\s*(\d{1,2})/);
    if (ym) {
      refYear = parseInt(ym[1], 10);
      foundYear = true;
      break;
    }
  }
  if (!foundYear && jobMeta?.created_at) {
    const jm = String(jobMeta.created_at).match(/(20\d{2})/);
    if (jm) refYear = parseInt(jm[1], 10);
  }

  const dowMap = {};
  let anchor = null;
  const pairRe = /(?:(20\d{2})\s*[\/\.\-年]\s*)?(\d{1,2})\s*[\/\.月\-]\s*(\d{1,2})\s*日?\s*(?:[\(（]\s*([月火水木金土日])(?:曜日|曜)?\s*[\)）]|([月火水木金土日])(?:曜日|曜)?(?=\s|$|[変更要望発注納品数量\|]))/g;

  function scanExplicitPairs(chunks) {
    for (const chunk of chunks) {
      if (!chunk) continue;
      pairRe.lastIndex = 0;
      let m;
      while ((m = pairRe.exec(chunk)) !== null) {
        const yr = m[1] ? parseInt(m[1], 10) : refYear;
        const mo = parseInt(m[2], 10);
        const da = parseInt(m[3], 10);
        const dow = m[4] || m[5];
        if (mo >= 1 && mo <= 12 && da >= 1 && da <= 31 && dow) {
          if (!dowMap[dow]) dowMap[dow] = `${mo}/${da}`;
          if (!anchor) anchor = { year: yr, month: mo, day: da, dow };
        }
      }
    }
  }

  scanExplicitPairs(docChunks);

  let fnDate = null;
  if (filename) {
    let fm = filename.match(/(?:^|[^\d])(20\d{2})\s*[\/\.\-年]\s*(\d{1,2})\s*[\/\.\-月]\s*(\d{1,2})(?:\s*日)?(?=$|[^\d])/);
    if (fm) {
      const yr = parseInt(fm[1], 10), mo = parseInt(fm[2], 10), da = parseInt(fm[3], 10);
      if (mo >= 1 && mo <= 12 && da >= 1 && da <= 31) fnDate = { year: yr, month: mo, day: da };
    }
    if (!fnDate) {
      fm = filename.match(/(?:^|[^\d\/\.年\-])(\d{1,2})\s*[\/\.\-]\s*(\d{1,2})(?=$|[^\d])/);
      if (fm) {
        const mo = parseInt(fm[1], 10), da = parseInt(fm[2], 10);
        if (mo >= 1 && mo <= 12 && da >= 1 && da <= 31) fnDate = { year: refYear, month: mo, day: da };
      }
    }
    if (!fnDate) {
      fm = filename.match(/(?:^|[^\d])(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=$|[^\d])/);
      if (fm) {
        const mo = parseInt(fm[1], 10), da = parseInt(fm[2], 10);
        if (mo >= 1 && mo <= 12 && da >= 1 && da <= 31) fnDate = { year: refYear, month: mo, day: da };
      }
    }
  }

  function fillWeekFromAnchor(anch) {
    let startDow = anch.dow;
    const hdrCandidates = [
      ...(Array.isArray(sheet?.clientHeaders) ? sheet.clientHeaders : []),
      ...((sheet?.hasHeader && sheet?.headerIdx >= 0 && sheet?.rows?.[sheet.headerIdx]) ? sheet.rows[sheet.headerIdx] : []),
      ...(Array.isArray(sheet?.customHeaders) ? sheet.customHeaders : []),
    ];
    for (const h of hdrCandidates) {
      const p = _parseWeekdayHeadingToken(h);
      if (p && p.dow) { startDow = p.dow; break; }
    }
    if (fnDate) {
      const fnDt = new Date(fnDate.year, fnDate.month - 1, fnDate.day);
      const fnDow = _DOW_CHARS[fnDt.getDay()];
      if (dowMap[fnDow] === `${fnDate.month}/${fnDate.day}` || (anch.month === fnDate.month && anch.day === fnDate.day)) {
        startDow = fnDow;
      }
    }
    const startIdx = _DOW_CHARS.indexOf(startDow);
    const anchorPos = (_DOW_CHARS.indexOf(anch.dow) - startIdx + 7) % 7;
    for (const dChar of _DOW_CHARS) {
      if (!dowMap[dChar]) {
        const pos = (_DOW_CHARS.indexOf(dChar) - startIdx + 7) % 7;
        const delta = pos - anchorPos;
        const dt = new Date(anch.year, anch.month - 1, anch.day + delta);
        dowMap[dChar] = `${dt.getMonth() + 1}/${dt.getDate()}`;
      }
    }
  }

  const missingCount = _DOW_CHARS.filter(d => !dowMap[d]).length;
  if (missingCount > 0) {
    if (anchor) {
      fillWeekFromAnchor(anchor);
    } else if (fnDate) {
      for (let off = 0; off < 7; off++) {
        const dt = new Date(fnDate.year, fnDate.month - 1, fnDate.day + off);
        const dow = _DOW_CHARS[dt.getDay()];
        if (!dowMap[dow]) dowMap[dow] = `${dt.getMonth() + 1}/${dt.getDate()}`;
      }
    } else {
      const templateChunks = [];
      if (Array.isArray(sheet?.clientHeaders) && sheet.clientHeaders.length) templateChunks.push(sheet.clientHeaders.join(' '));
      if (Array.isArray(sheet?.customHeaders) && sheet.customHeaders.length) templateChunks.push(sheet.customHeaders.join(' '));
      scanExplicitPairs(templateChunks);
      if (anchor) {
        fillWeekFromAnchor(anchor);
      } else {
        let baseDate = null;
        for (const chunk of docChunks) {
          if (!chunk) continue;
          const dm = String(chunk).match(/(?:^|[^\d])(20\d{2})\s*[\/\.\-年]\s*(\d{1,2})\s*[\/\.\-月]\s*(\d{1,2})(?:\s*日)?(?=$|[^\d])/);
          if (dm) {
            const yr = parseInt(dm[1], 10), mo = parseInt(dm[2], 10), da = parseInt(dm[3], 10);
            if (mo >= 1 && mo <= 12 && da >= 1 && da <= 31) {
              baseDate = { year: yr, month: mo, day: da };
              break;
            }
          }
        }
        if (baseDate) {
          for (let off = 0; off < 7; off++) {
            const dt = new Date(baseDate.year, baseDate.month - 1, baseDate.day + off);
            const dow = _DOW_CHARS[dt.getDay()];
            if (!dowMap[dow]) dowMap[dow] = `${dt.getMonth() + 1}/${dt.getDate()}`;
          }
        }
      }
    }
  }

  return dowMap;
}

function _formatHeadingWithDate(raw, sheet, resultOverride = null) {
  const str = raw == null ? '' : String(raw).trim();
  if (!str) return '';
  const parsed = _parseWeekdayHeadingToken(str);
  if (!parsed) return str;
  // Prefer an explicit M/D already in the heading over a recomputed weekday map
  // (bare 「（土）」 must not jump to the next week's Saturday).
  let dateStr = '';
  if (parsed.month && parsed.day && parsed.month >= 1 && parsed.month <= 12 && parsed.day >= 1 && parsed.day <= 31) {
    dateStr = `${parsed.month}/${parsed.day}`;
  } else {
    const dowMap = _extractSheetWeekdayDates(sheet, resultOverride);
    dateStr = dowMap[parsed.dow] || '';
  }
  if (!dateStr) return str;
  return `${dateStr} (${parsed.dow})${parsed.extra ? ' ' + parsed.extra : ''}`;
}

function _detectSheetInitialIsoDate(sheet) {
  if (sheet && sheet.headingBaseDate && /^\d{4}-\d{2}-\d{2}$/.test(sheet.headingBaseDate)) {
    return sheet.headingBaseDate;
  }
  const dowMap = _extractSheetWeekdayDates(sheet);
  const refYear = _inferSheetRefYear(sheet);
  const entries = Object.values(dowMap).filter(Boolean);
  if (entries.length) {
    const dates = [];
    for (const md of entries) {
      const p = md.match(/^(\d{1,2})\/(\d{1,2})$/);
      if (p) {
        dates.push(new Date(refYear, parseInt(p[1], 10) - 1, parseInt(p[2], 10)));
      }
    }
    if (dates.length) {
      dates.sort((a, b) => a - b);
      const earliest = dates[0];
      return _toIsoDateStr(earliest.getFullYear(), earliest.getMonth() + 1, earliest.getDate());
    }
  }
  return '';
}

function _applyHeadingBaseDateToSheet(sheet, isoDateStr) {
  if (!sheet) return;
  const cleanIso = (isoDateStr && /^\d{4}-\d{2}-\d{2}$/.test(isoDateStr)) ? isoDateStr : null;
  sheet.headingBaseDate = cleanIso;

  const allClients = typeof _xlsAllClients !== 'undefined' ? _xlsAllClients : [];
  const hasClientHdrs = Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0;
  if (hasClientHdrs) {
    let baseCols = sheet.clientHeaders;
    if (sheet.clientHeadingId != null && Array.isArray(allClients)) {
      const clientObj = allClients.find(c => String(c.id) === String(sheet.clientHeadingId));
      if (clientObj) {
        const tmplCols = _parseClientHeadingCols(clientObj);
        if (tmplCols.length > 0) {
          baseCols = baseCols.map((existingCol, idx) => {
            if (_parseWeekdayHeadingToken(existingCol)) return existingCol;
            if (idx < tmplCols.length && _parseWeekdayHeadingToken(tmplCols[idx])) return tmplCols[idx];
            return existingCol;
          });
        }
      }
    }
    sheet.clientHeaders = baseCols.map(c => _formatHeadingWithDate(c, sheet));
  }

  if (sheet.hasHeader && sheet.headerIdx >= 0 && Array.isArray(sheet.rows) && sheet.rows[sheet.headerIdx]) {
    if (!cleanIso && Array.isArray(sheet._origHeaderRow)) {
      sheet.rows[sheet.headerIdx] = [...sheet._origHeaderRow];
      delete sheet._origHeaderRow;
    } else if (cleanIso && !hasClientHdrs) {
      if (!Array.isArray(sheet._origHeaderRow)) {
        sheet._origHeaderRow = [...sheet.rows[sheet.headerIdx]];
      }
      sheet.rows[sheet.headerIdx] = sheet.rows[sheet.headerIdx].map(cell => {
        return _parseWeekdayHeadingToken(cell) ? _formatHeadingWithDate(cell, sheet) : cell;
      });
    }
  }

  if (Array.isArray(sheet.customHeaders) && sheet.customHeaders.length > 0) {
    sheet.customHeaders = sheet.customHeaders.map(cell => {
      return _parseWeekdayHeadingToken(cell) ? _formatHeadingWithDate(cell, sheet) : cell;
    });
  }
}

function _syncSheetBaseDateFromEditedValue(sheet, ci, rawInput, prevHeading) {
  if (!sheet) return null;
  const refYear = _inferSheetRefYear(sheet);
  const parsedDate = _parseAnyDateInput(rawInput, refYear, false);
  if (!parsedDate) return null;

  const rawTok = _parseWeekdayHeadingToken(rawInput);
  const prevTok = _parseWeekdayHeadingToken(prevHeading);
  const tok = rawTok || prevTok;
  if (!tok || !tok.dow) return null;

  const colDow = rawTok ? rawTok.dow : prevTok.dow;
  let firstDow = colDow;
  const hdrCandidates = [
    ...(Array.isArray(sheet.clientHeaders) ? sheet.clientHeaders : []),
    ...((sheet.hasHeader && sheet.headerIdx >= 0 && sheet.rows?.[sheet.headerIdx]) ? sheet.rows[sheet.headerIdx] : []),
    ...(Array.isArray(sheet.customHeaders) ? sheet.customHeaders : []),
  ];
  for (const h of hdrCandidates) {
    const p = _parseWeekdayHeadingToken(h);
    if (p && p.dow) { firstDow = p.dow; break; }
  }

  const offset = (_DOW_CHARS.indexOf(colDow) - _DOW_CHARS.indexOf(firstDow) + 7) % 7;
  const baseDt = offset > 0
    ? new Date(parsedDate.year, parsedDate.month - 1, parsedDate.day - offset)
    : new Date(parsedDate.year, parsedDate.month - 1, parsedDate.day);

  _applyHeadingBaseDateToSheet(sheet, _toIsoDateStr(baseDt.getFullYear(), baseDt.getMonth() + 1, baseDt.getDate()));
  const actualDow = _DOW_CHARS[new Date(parsedDate.year, parsedDate.month - 1, parsedDate.day).getDay()];
  const normalizedDow = rawTok ? rawTok.dow : actualDow;
  const dowMap = _extractSheetWeekdayDates(sheet);
  const finalDateStr = dowMap[normalizedDow] || `${parsedDate.month}/${parsedDate.day}`;
  const extra = rawTok ? rawTok.extra : (prevTok ? prevTok.extra : '');
  return `${finalDateStr} (${normalizedDow})${extra ? ' ' + extra : ''}`;
}

function _resolveSheetColHeading(sheet, ci) {
  if (!sheet) return '';
  if (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) {
    const rawClientHdr = sheet.clientHeaders[ci] != null ? String(sheet.clientHeaders[ci]).trim() : '';
    if (rawClientHdr) return _formatHeadingWithDate(rawClientHdr, sheet);
    // Client template may be shorter than the sheet (灰吹屋 fixed cols only) —
    // fall through to the sheet's own header row for date/変更 columns.
  }
  const rows = sheet.rows || [];
  if (sheet.hasHeader && sheet.headerIdx >= 0 && sheet.headerIdx < rows.length) {
    const hdrRow = rows[sheet.headerIdx] || [];
    const raw = hdrRow[ci] != null ? String(hdrRow[ci]).trim() : '';
    const normCp = s => /^c\s*\/\s*p$/i.test(String(s || '').replace(/\u3000/g, ' ').trim());
    const hasSlashBelow = colIdx => {
      for (let r = sheet.headerIdx + 1; r < Math.min(rows.length, sheet.headerIdx + 8); r++) {
        if (String(rows[r]?.[colIdx] || '').trim() === '/') return true;
      }
      return false;
    };
    if (raw) {
      if (normCp(raw) && ci + 1 < hdrRow.length && !String(hdrRow[ci + 1] || '').trim() && hasSlashBelow(ci + 1)) {
        return 'C / P (C)';
      }
      return _formatHeadingWithDate(raw, sheet);
    }
    const prev1 = ci >= 1 ? (hdrRow[ci - 1] != null ? String(hdrRow[ci - 1]).trim() : '') : '';
    const prev2 = ci >= 2 ? (hdrRow[ci - 2] != null ? String(hdrRow[ci - 2]).trim() : '') : '';
    if (normCp(prev1) && hasSlashBelow(ci)) {
      return '/';
    }
    if (normCp(prev2) && !prev1 && hasSlashBelow(ci - 1)) {
      return 'C / P (P)';
    }
    if (sheet.headerIdx > 0) {
      const above = rows[sheet.headerIdx - 1]?.[ci];
      if (above != null && String(above).trim()) {
        return _formatHeadingWithDate(_cleanExcelCell(above).trim(), sheet);
      }
    }
    return '';
  }
  if (Array.isArray(sheet.customHeaders) && sheet.customHeaders[ci] != null) {
    const rawCustom = String(sheet.customHeaders[ci]).trim();
    return rawCustom ? _formatHeadingWithDate(rawCustom, sheet) : '';
  }
  return '';
}

function _syncHeaderSelect(sheet) {
  const select = document.getElementById('xlsHeaderSelect');
  if (!select) return;
  const rows = sheet.rows || [];
  let html = '<option value="-1">デフォルト (A, B, C...)</option>';

  if (_xlsAllClients && _xlsAllClients.length > 0) {
    html += '<optgroup label="取引先見出しフォーマット">';
    _xlsAllClients.forEach(c => {
      const cols = _parseClientHeadingCols(c);
      if (!cols.length) return;
      const colsPreview = cols.slice(0, 4).join(' | ') + (cols.length > 4 ? ` (+${cols.length - 4})` : '');
      const label = `${c.name_ja || c.code}: ${colsPreview}`;
      const isSel = sheet.clientHeadingId != null && String(sheet.clientHeadingId) === String(c.id);
      html += `<option value="client:${esc(c.id)}" ${isSel ? 'selected' : ''}>${esc(label)}</option>`;
    });
    html += '</optgroup>';
  }

  html += '<optgroup label="シート内の行">';
  rows.forEach((r, idx) => {
    const preview = r.filter(c => c != null && String(c).trim()).slice(0, 4).join(' | ');
    const previewTrimmed = preview.length > 32 ? preview.substring(0, 32) + '…' : preview;
    const label = `${idx + 1} 行目` + (previewTrimmed ? `: ${previewTrimmed}` : '');
    const isSelected = !sheet.clientHeadingId && sheet.hasHeader && sheet.headerIdx === idx;
    html += `<option value="${idx}" ${isSelected ? 'selected' : ''}>${esc(label)}</option>`;
  });
  html += '</optgroup>';

  select.innerHTML = html;
  if (sheet.clientHeadingId != null && _xlsAllClients.some(c => String(c.id) === String(sheet.clientHeadingId))) {
    select.value = `client:${sheet.clientHeadingId}`;
  } else if (!sheet.hasHeader || sheet.headerIdx < 0) {
    select.value = "-1";
  } else {
    select.value = String(sheet.headerIdx);
  }
}

function formatHeaderHtml(raw) {
  if (raw == null) return '';
  const str = String(raw).trim();
  if (!str) return '';
  const _looksLikeDate = s => /^\d{1,2}[\/\.\-]\d{1,2}/.test(s);
  if (str.includes('\n')) {
    const parts = str.split('\n').map(s => s.trim()).filter(Boolean);
    if (parts.length > 1) {
      // If the first part is a date, suppress any subsequent date lines (merged PDF cells).
      if (_looksLikeDate(parts[0])) {
        const nonDates = parts.slice(1).filter(p => !_looksLikeDate(p));
        return `<div class="hdr-main">${esc(parts[0])}</div>` + nonDates.map(p => `<div class="hdr-sub">${esc(p)}</div>`).join('');
      }
      return `<div class="hdr-main">${esc(parts[0])}</div>` + parts.slice(1).map(p => `<div class="hdr-sub">${esc(p)}</div>`).join('');
    }
  }
  const dateMatch = str.match(/^(\d{1,2}[\/\.-]\d{1,2})\s*(?:[\(（]([月火水木金土日])[\)）]|([月火水木金土日]))?\s*(.*)$/);
  if (dateMatch && (dateMatch[2] || dateMatch[3] || dateMatch[4])) {
    const d = dateMatch[1];
    const day = dateMatch[2] || dateMatch[3] || '';
    const extra = (dateMatch[4] || '').trim();
    const mainLabel = day ? `${d} (${day})` : d;
    let html = `<div class="hdr-main">${esc(mainLabel)}</div>`;
    if (extra && !_looksLikeDate(extra)) html += `<div class="hdr-extra">${esc(extra)}</div>`;
    return html;
  }
  const parenMatch = str.match(/^([^\(（]+)\s*([\(\（][^\)）]+[\)\）])$/);
  if (parenMatch) {
    return `<div class="hdr-main">${esc(parenMatch[1].trim())}</div><div class="hdr-sub">${esc(parenMatch[2].trim())}</div>`;
  }
  return `<div class="hdr-main">${esc(str)}</div>`;
}

function _renderHtmlTable(sheet) {
  const wrap = document.getElementById('xlsHtmlWrap');
  if (!wrap) return;

  const { rows, hasHeader, headerIdx } = sheet;
  if (!rows || rows.length === 0) {
    wrap.innerHTML = '<div class="xls-loading">データなし</div>';
    return;
  }

  const maxCols = Math.max(1, ...rows.map(r => r.length),
    (sheet.clientHeaders || []).length,
    (sheet.customHeaders || []).length);

  // Resolve column headers
  let headers = [];
  if (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) {
    headers = Array.from({ length: maxCols }, (_, ci) => sheet.clientHeaders[ci] ?? '');
  } else if (hasHeader && headerIdx >= 0 && headerIdx < rows.length) {
    headers = Array.from({ length: maxCols }, (_, ci) =>
      rows[headerIdx][ci] != null ? String(rows[headerIdx][ci]) : '');
  } else if (sheet.customHeaders && sheet.customHeaders.some(h => h != null && String(h).trim())) {
    headers = Array.from({ length: maxCols }, (_, ci) =>
      sheet.customHeaders[ci] != null ? String(sheet.customHeaders[ci]) : _colLetter(ci));
  }

  // Determine body start row
  const bodyStart = (hasHeader && headerIdx >= 0) ? headerIdx + 1 : 0;
  const bodyRows  = rows.slice(bodyStart);

  // Helper: is a row a category header (non-empty first cell, all others empty)?
  function isCategoryRow(row) {
    if (!row || !row.length) return false;
    const first = String(row[0] ?? '').trim();
    if (!first) return false;
    return row.slice(1).every(c => !String(c ?? '').trim());
  }

  let html = '<div class="html-tbl-wrap"><table class="html-tbl">';

  if (headers.length) {
    html += '<thead><tr>';
    headers.forEach(h => {
      const lines = String(h ?? '').split(/\n/);
      html += `<th>${lines.map(l => esc(l)).join('<br>')}</th>`;
    });
    html += '</tr></thead>';
  }

  html += '<tbody>';
  bodyRows.forEach(row => {
    if (!row) return;
    const cells = Array.from({ length: maxCols }, (_, ci) =>
      row[ci] != null ? String(row[ci]) : '');
    const allEmpty = cells.every(c => !c.trim());
    if (allEmpty) return; // skip spacer rows

    if (isCategoryRow(cells)) {
      html += `<tr class="html-tbl-category"><td colspan="${maxCols}">${esc(cells[0])}</td></tr>`;
      return;
    }

    html += '<tr>';
    cells.forEach((c, ci) => {
      const cls = (headers.length > 0 && headers[ci]) ? ` data-col="${esc(headers[ci])}"` : '';
      const isNum = /^[\d,.\-−]+$/.test(c.trim()) && c.trim() !== '';
      html += `<td${cls}${isNum ? ' class="html-tbl-num"' : ''}>${esc(c)}</td>`;
    });
    html += '</tr>';
  });
  html += '</tbody></table></div>';

  wrap.innerHTML = html;
}

function _setXlsHtmlMode(on) {
  _xlsHtmlMode = !!on;
  const gridWrap = document.getElementById('xlsGridWrap');
  const htmlWrap = document.getElementById('xlsHtmlWrap');
  const btn      = document.getElementById('xlsHtmlViewBtn');
  if (gridWrap) gridWrap.classList.toggle('hidden', _xlsHtmlMode);
  if (htmlWrap) htmlWrap.classList.toggle('hidden', !_xlsHtmlMode);
  if (btn) {
    btn.textContent = _xlsHtmlMode ? '⬡ スプレッドシート' : '📋 HTML表示';
    btn.title       = _xlsHtmlMode ? 'スプレッドシート表示に戻す' : 'HTML表形式で表示';
    btn.classList.toggle('active', _xlsHtmlMode);
  }
  if (_xlsHtmlMode) {
    const sheet = _xlsSheets[_xlsActiveSheet];
    if (sheet) _renderHtmlTable(sheet);
  }
}

document.getElementById('xlsHtmlViewBtn')?.addEventListener('click', () => {
  _setXlsHtmlMode(!_xlsHtmlMode);
});

function _renderXlsGrid(sheet) {
  const gridWrap  = document.getElementById('xlsGridWrap');
  const cellRefEl = document.getElementById('xlsCellRef');
  const cellValEl = document.getElementById('xlsCellVal');
  const statusEl  = document.getElementById('xlsStatusBar');
  const { rows, hasHeader, headerIdx } = sheet;
  if (!rows || rows.length === 0) { gridWrap.innerHTML = '<div class="xls-loading">No data</div>'; return; }

  _syncHeaderSelect(sheet);
  gridWrap.tabIndex = 0;

  const maxCols = Math.max(1, ...rows.map(r => r.length), (sheet.customHeaders || []).length, (sheet.clientHeaders || []).length);
  const colLetters = Array.from({ length: maxCols }, (_, i) => _colLetter(i));

  let selectedTd = null, selectedColIdx = -1, selectedRowIdx = -1;
  const cellMatrix = [];
  const trList = [];

  const table = document.createElement('table');
  table.className = 'xls-table';

  const thead = document.createElement('thead');
  const colHeaderRow = document.createElement('tr');
  const corner = document.createElement('th');
  corner.className = 'xls-th-corner';
  colHeaderRow.appendChild(corner);

  const colHeaders = colLetters.map((letter, ci) => {
    const th = document.createElement('th');
    th.className = 'xls-th-col';
    th.title = 'Double-click to edit column heading';
    colHeaderRow.appendChild(th);
    return th;
  });

  function refreshColHeader(ci) {
    const th = colHeaders[ci];
    if (!th) return;
    const headingVal = _resolveSheetColHeading(sheet, ci);
    const hasActiveSpan = !!(
      (sheet.hasHeader && sheet.headerIdx >= 0) ||
      (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) ||
      !!headingVal
    );

    th.classList.toggle('has-heading', !!headingVal);
    th.classList.toggle('in-header-span', hasActiveSpan);
    if (headingVal) {
      th.innerHTML = `<div class="xls-th-letter">${colLetters[ci]}</div><div class="xls-th-title" title="${esc(headingVal)}">${formatHeaderHtml(headingVal)}</div>`;
    } else {
      th.innerHTML = `<div class="xls-th-letter">${colLetters[ci]}</div>`;
    }
  }

  colHeaders.forEach((th, ci) => {
    refreshColHeader(ci);
    th.addEventListener('dblclick', (e) => {
      e.stopPropagation();
      if (th.querySelector('.xls-th-input')) return;
      let curVal = '';
      if (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) {
        curVal = sheet.clientHeaders[ci] != null ? String(sheet.clientHeaders[ci]) : '';
      } else if (sheet.hasHeader && sheet.headerIdx >= 0 && sheet.headerIdx < rows.length) {
        curVal = _resolveSheetColHeading(sheet, ci);
      } else if (sheet.customHeaders && sheet.customHeaders[ci] != null) {
        curVal = String(sheet.customHeaders[ci]);
      }
      th.innerHTML = `<div class="xls-th-letter">${colLetters[ci]}</div>`;
      const input = document.createElement('input');
      input.type = 'text';
      input.className = 'xls-th-input';
      input.value = curVal;
      th.appendChild(input);
      input.focus();
      input.select();

      let finished = false;
      function finishHeaderEdit(save) {
        if (finished) return;
        finished = true;
        if (save) {
          let newHeading = input.value;
          const synced = _syncSheetBaseDateFromEditedValue(sheet, ci, newHeading, curVal);
          if (synced) newHeading = synced;
          if (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) {
            while (sheet.clientHeaders.length <= ci) sheet.clientHeaders.push('');
            sheet.clientHeaders[ci] = newHeading;
          } else if (sheet.hasHeader && sheet.headerIdx >= 0 && sheet.headerIdx < rows.length) {
            while (rows[sheet.headerIdx].length <= ci) rows[sheet.headerIdx].push('');
            rows[sheet.headerIdx][ci] = newHeading;
          } else {
            sheet.customHeaders = sheet.customHeaders || [];
            sheet.customHeaders[ci] = newHeading;
          }
          if (newHeading !== curVal) _markXlsDirty(true);
          _renderXlsGrid(sheet);
          _updateXlsClientBarUI();
        } else {
          refreshColHeader(ci);
        }
      }
      input.addEventListener('blur', () => finishHeaderEdit(true));
      input.addEventListener('keydown', (ke) => {
        if (ke.key === 'Enter') { ke.preventDefault(); finishHeaderEdit(true); }
        else if (ke.key === 'Escape') { ke.preventDefault(); ke.stopPropagation(); finishHeaderEdit(false); }
      });
    });
  });

  thead.appendChild(colHeaderRow);
  table.appendChild(thead);

  const tbody = document.createElement('tbody');
  const rowNumCells = [];
  const hideHeaderRowInBody = !!(hasHeader && headerIdx >= 0 && headerIdx < rows.length && rows.length > 1);

  function stepRow(fromRi, delta) {
    let nextRi = fromRi + delta;
    if (hideHeaderRowInBody && nextRi === headerIdx) {
      nextRi += delta;
    }
    if (nextRi < 0 || nextRi >= rows.length) return fromRi;
    return nextRi;
  }

  function selectCell(ri, ci, focusGrid = false) {
    if (!rows.length) return;
    ri = Math.max(0, Math.min(rows.length - 1, ri));
    ci = Math.max(0, Math.min(maxCols - 1, ci));
    if (hideHeaderRowInBody && ri === headerIdx) {
      ri = headerIdx + 1 < rows.length ? headerIdx + 1 : Math.max(0, headerIdx - 1);
    }
    if (selectedTd) {
      selectedTd.classList.remove('xls-sel');
      if (selectedColIdx >= 0) colHeaders[selectedColIdx]?.classList.remove('xls-col-sel');
      if (selectedRowIdx >= 0) {
        rowNumCells[selectedRowIdx]?.classList.remove('xls-row-sel');
        trList[selectedRowIdx]?.classList.remove('xls-row-active');
      }
    }
    selectedRowIdx = ri;
    selectedColIdx = ci;
    selectedTd = cellMatrix[ri]?.[ci] || null;
    sheet._selRow = ri;
    sheet._selCol = ci;

    selectedTd?.classList.add('xls-sel');
    colHeaders[ci]?.classList.add('xls-col-sel');
    rowNumCells[ri]?.classList.add('xls-row-sel');
    trList[ri]?.classList.add('xls-row-active');

    cellRefEl.textContent = colLetters[ci] + (ri + 1);
    const val = (rows[ri] && rows[ri][ci] != null) ? String(rows[ri][ci]) : '';
    cellValEl.value = val;

    const setBtn = document.getElementById('xlsSetHeaderBtn');
    if (setBtn) {
      setBtn.textContent = `📌 Set Row ${ri + 1} as Header`;
    }
    selectedTd?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    if (focusGrid) gridWrap.focus({ preventScroll: true });
  }

  function updateCellValue(ri, ci, newVal) {
    if (!rows[ri]) rows[ri] = [];
    while (rows[ri].length <= ci) rows[ri].push('');
    const prevVal = rows[ri][ci] != null ? String(rows[ri][ci]) : '';
    if (prevVal === newVal) return;
    let finalCellVal = newVal;
    let dateSynced = false;
    const refYear = _inferSheetRefYear(sheet);
    if (sheet.hasHeader && ri === sheet.headerIdx) {
      const synced = _syncSheetBaseDateFromEditedValue(sheet, ci, newVal, prevVal);
      if (synced) {
        finalCellVal = synced;
        dateSynced = true;
      }
    } else {
      const parsedBodyDate = _parseAnyDateInput(newVal, refYear, true);
      if (parsedBodyDate) {
        const baseDt = new Date(parsedBodyDate.year, parsedBodyDate.month - 1, parsedBodyDate.day);
        _applyHeadingBaseDateToSheet(sheet, _toIsoDateStr(baseDt.getFullYear(), baseDt.getMonth() + 1, baseDt.getDate()));
        dateSynced = true;
      }
    }
    rows[ri][ci] = finalCellVal;
    const td = cellMatrix[ri]?.[ci];
    if (td && !td.classList.contains('xls-editing')) {
      if (sheet.hasHeader && ri === sheet.headerIdx && finalCellVal) {
        td.innerHTML = formatHeaderHtml(finalCellVal);
      } else {
        td.textContent = finalCellVal;
      }
      td.title = finalCellVal;
    }
    _markXlsDirty(true);
    if (dateSynced) {
      colHeaders.forEach((_, i) => refreshColHeader(i));
      _updateXlsClientBarUI();
      if (sheet.hasHeader && ri === sheet.headerIdx) _syncHeaderSelect(sheet);
    } else if (sheet.hasHeader && ri === sheet.headerIdx) {
      refreshColHeader(ci);
      _syncHeaderSelect(sheet);
    }
  }

  function startInlineEdit(ri, ci, initialChar = null) {
    selectCell(ri, ci, false);
    const td = cellMatrix[ri]?.[ci];
    if (!td || td.classList.contains('xls-editing')) return;
    const origVal = (rows[ri] && rows[ri][ci] != null) ? String(rows[ri][ci]) : '';
    td.classList.add('xls-editing');
    td.textContent = '';

    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'xls-cell-input';
    input.value = initialChar !== null ? initialChar : origVal;
    td.appendChild(input);
    input.focus();
    if (initialChar === null) {
      input.select();
    } else {
      input.setSelectionRange(input.value.length, input.value.length);
    }
    cellValEl.value = input.value;

    let committed = false;
    input.addEventListener('input', () => {
      cellValEl.value = input.value;
    });

    function finishEdit(save, nextAction = null) {
      if (committed) return;
      committed = true;
      const finalVal = save ? input.value : origVal;
      td.classList.remove('xls-editing');
      if (sheet.hasHeader && ri === sheet.headerIdx && finalVal) {
        td.innerHTML = formatHeaderHtml(finalVal);
      } else {
        td.textContent = finalVal;
      }
      td.title = finalVal;
      if (save) updateCellValue(ri, ci, finalVal);
      cellValEl.value = (rows[ri] && rows[ri][ci] != null) ? String(rows[ri][ci]) : '';
      if (nextAction === 'down') selectCell(stepRow(ri, 1), ci, true);
      else if (nextAction === 'right') selectCell(ri, Math.min(maxCols - 1, ci + 1), true);
      else if (nextAction === 'left') selectCell(ri, Math.max(0, ci - 1), true);
      else gridWrap.focus({ preventScroll: true });
    }

    input.addEventListener('blur', () => finishEdit(true));
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        finishEdit(true, 'down');
      } else if (e.key === 'Tab') {
        e.preventDefault();
        finishEdit(true, e.shiftKey ? 'left' : 'right');
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        finishEdit(false);
      }
    });
  }

  const _xlsClient = (typeof _getXlsSelectedClient === 'function') ? _getXlsSelectedClient() : null;
  const _sheetName = String(sheet.name || '');
  const _isChibaAutoSheet = _isChibaAutoClient(_xlsClient)
    || /千葉自動発注書/.test(_sheetName);
  // Do not match 千葉自動発注書 via bare 「週間発注書」.
  const _isChibaGunmaSheet = !_isChibaAutoSheet && (
    _isChibaGunmaWeeklyClient(_xlsClient)
    || /千葉[_・]?群馬週間発注書|千葉[_・]?群馬/.test(_sheetName)
  );
  // detect date columns for row filtering (qty days — not bare 「変更」 labels)
  const _dateColIndices = [];
  for (let _ci = 0; _ci < maxCols; _ci++) {
    const h = _resolveSheetColHeading(sheet, _ci);
    if (/^変更$/.test(String(h || '').trim())) continue;
    if (_isChibaGunmaSheet || _isChibaAutoSheet) {
      if (_isChibaGunmaDateHeader(h) && !/^\(?日付列\)?$/i.test(String(h || '').trim())
          && !/^納品日$/i.test(String(h || '').trim()) && !/^曜日$/i.test(String(h || '').trim())) {
        _dateColIndices.push(_ci);
      }
      continue;
    }
    if (_isDateColumn(h) || _parseWeekdayHeadingToken(h)) _dateColIndices.push(_ci);
  }
  // 灰吹屋 / ナショナル / 千葉_群馬 / 千葉自動: hide rows with no qty in any date column.
  const _isQtyFilterSheet = /灰吹屋|ナショナル/.test(String(sheet.name || '')) || _isChibaGunmaSheet || _isChibaAutoSheet;
  const _shouldHideRow = (rowCells) => {
    // 千葉_群馬: 箱休止 / 千葉経由 / 箱数 / ピノファーム FAX note → drop the whole row.
    if (_isChibaGunmaSheet && _chibaGunmaShouldSkipRow(rowCells)) return true;
    // 千葉自動発注書: 「休止」 in a date column → drop the whole row.
    if (_isChibaAutoSheet) {
      const hdrs = Array.from({ length: maxCols }, (_, ci) => _resolveSheetColHeading(sheet, ci) || '');
      if (_chibaAutoHasKyushiInDateCols(hdrs, rowCells)) return true;
    }
    if (_dateColIndices.length < 2) return false;
    const name0 = String(rowCells[0] ?? '').trim();
    // Skip section banners (葉物類 / 根菜類 / …) — no product / date data.
    if (_isQtyFilterSheet && !_isChibaGunmaSheet && name0 && (
      name0.endsWith('類') || name0.includes('イタリア') || name0.includes('レストラン')
      || name0.includes('ご確認') || name0.includes('サンプル') || name0.includes('今後の予定')
    )) return true;
    const datesBlank = _dateColIndices.every(ci => {
      const v = String(rowCells[ci] ?? '').trim();
      if (_isChibaAutoSheet) {
        // Empty / 休止 / unit text in a date cell → blank (need a real number).
        if (_chibaGunmaDateValueBlank(v)) return true;
        if (/^[ＰＰCＳScｓs\/\s]+$/i.test(v) || /^(ＣＳ|CS|ＰＣ|PC|pc|箱|本|kg|ＫＧ)$/i.test(v)) return true;
        return !/^\d+$/.test(v);
      }
      if (_isChibaGunmaSheet) return _chibaGunmaDateValueBlank(v);
      return v === '' || v === '0' || v === '-' || v === '変更';
    });
    // Qty-filter sheets: skip any row whose date columns are all empty.
    if (_isQtyFilterSheet) return datesBlank;
    if (!datesBlank) return false;
    // Other formats: hide only when the whole row is empty outside dates too.
    return !rowCells.some((cell, ci) => {
      if (_dateColIndices.includes(ci)) return false;
      return String(cell ?? '').trim() !== '';
    });
  };

  // Both qty-filter sheets and other formats: disable the filter if it would hide every
  // data row — always show something rather than a blank grid.
  const _nonHdrRows = rows.filter((_, ri) => !(hasHeader && ri === headerIdx));
  const _applyRowFilter = _isQtyFilterSheet
    ? ((_dateColIndices.length >= 2 || _isChibaGunmaSheet || _isChibaAutoSheet) && _nonHdrRows.some(r => !_shouldHideRow(r)))
    : (_nonHdrRows.length > 0 && _nonHdrRows.some(r => !_shouldHideRow(r)));

  let visibleRowNum = 0;
  rows.forEach((rowCells, ri) => {
    const isHdr = hasHeader && ri === headerIdx;
    if (hideHeaderRowInBody && isHdr) return;
    if (!isHdr && _applyRowFilter && _shouldHideRow(rowCells)) return;

    visibleRowNum += 1;
    const tr = document.createElement('tr');
    if (isHdr) {
      tr.className = 'xls-row-is-header';
    } else if (visibleRowNum % 2 === 0) {
      tr.className = 'xls-row-alt';
    }

    const rowNum = document.createElement('td');
    rowNum.className = 'xls-td-row' + (isHdr ? ' is-header-row' : '');
    rowNum.textContent = visibleRowNum;
    rowNum.title = isHdr
      ? `Row ${ri + 1} is currently the Header Row (click to unselect)`
      : `Click to set Row ${ri + 1} as Header Row`;

    rowNum.addEventListener('click', (e) => {
      e.stopPropagation();
      sheet.clientHeaders = [];
      sheet.clientHeadingId = null;
      if (sheet.hasHeader && sheet.headerIdx === ri) {
        sheet.hasHeader = false;
        sheet.headerIdx = -1;
        showToast('Header reset to default');
      } else {
        sheet.hasHeader = true;
        sheet.headerIdx = ri;
        showToast(`Row ${ri + 1} set as table heading`);
      }
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      _updateXlsClientBarUI();
    });

    tr.appendChild(rowNum);
    rowNumCells[ri] = rowNum;
    trList[ri] = tr;
    cellMatrix[ri] = [];

    for (let ci = 0; ci < maxCols; ci++) {
      const td = document.createElement('td');
      td.className = 'xls-cell' + (isHdr ? ' xls-hdr' : '');
      const val = rowCells[ci] != null ? String(rowCells[ci]) : '';
      td.title = val;
      if (isHdr && val) {
        td.innerHTML = formatHeaderHtml(val);
      } else {
        td.textContent = val;
      }

      td.addEventListener('click', () => selectCell(ri, ci, true));
      td.addEventListener('dblclick', (e) => {
        e.stopPropagation();
        startInlineEdit(ri, ci);
      });

      tr.appendChild(td);
      cellMatrix[ri][ci] = td;
    }
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);

  gridWrap.innerHTML = '';
  gridWrap.appendChild(table);

  cellValEl.onfocus = () => {
    cellValEl.dataset.origVal = cellValEl.value;
  };
  cellValEl.oninput = () => {
    if (selectedRowIdx >= 0 && selectedColIdx >= 0) {
      updateCellValue(selectedRowIdx, selectedColIdx, cellValEl.value);
      const td = cellMatrix[selectedRowIdx]?.[selectedColIdx];
      if (td) {
        td.textContent = cellValEl.value;
        td.title = cellValEl.value;
      }
    }
  };
  cellValEl.onkeydown = (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      if (selectedRowIdx >= 0 && selectedColIdx >= 0) {
        selectCell(stepRow(selectedRowIdx, 1), selectedColIdx, true);
      }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      const orig = cellValEl.dataset.origVal ?? '';
      if (selectedRowIdx >= 0 && selectedColIdx >= 0) {
        updateCellValue(selectedRowIdx, selectedColIdx, orig);
        const td = cellMatrix[selectedRowIdx]?.[selectedColIdx];
        if (td) {
          td.textContent = orig;
          td.title = orig;
        }
      }
      cellValEl.value = orig;
      gridWrap.focus({ preventScroll: true });
    }
  };

  gridWrap.onkeydown = (e) => {
    if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT')) return;
    if (selectedRowIdx < 0 || selectedColIdx < 0) return;
    if (e.key === 'ArrowUp') { e.preventDefault(); selectCell(stepRow(selectedRowIdx, -1), selectedColIdx, false); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); selectCell(stepRow(selectedRowIdx, 1), selectedColIdx, false); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); selectCell(selectedRowIdx, selectedColIdx - 1, false); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); selectCell(selectedRowIdx, selectedColIdx + 1, false); }
    else if (e.key === 'Tab') {
      e.preventDefault();
      selectCell(selectedRowIdx, selectedColIdx + (e.shiftKey ? -1 : 1), false);
    } else if (e.key === 'Enter' || e.key === 'F2') {
      e.preventDefault();
      startInlineEdit(selectedRowIdx, selectedColIdx);
    } else if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      updateCellValue(selectedRowIdx, selectedColIdx, '');
      cellValEl.value = '';
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      startInlineEdit(selectedRowIdx, selectedColIdx, e.key);
    }
  };

  selectCell(sheet._selRow || 0, sheet._selCol || 0, false);

  const dataRows = (hasHeader && headerIdx >= 0) ? Math.max(0, rows.length - 1) : rows.length;
  const activeClientObj = sheet.clientHeadingId != null ? _xlsAllClients.find(c => String(c.id) === String(sheet.clientHeadingId)) : null;
  const headerNote = activeClientObj
    ? ` · Heading: Client (${activeClientObj.name_ja || activeClientObj.code})`
    : ((hasHeader && headerIdx >= 0) ? ` · Heading: Row ${headerIdx + 1}` : '');
  statusEl.textContent = `${dataRows} data rows × ${maxCols} cols${headerNote}`;
  if (_xlsHtmlMode) _renderHtmlTable(sheet);
}

// ── 風水プロジェクト 発注書 Renderer ──
function _isFusuiClient(selClient, result) {
  const c = selClient || result?.client || null;
  if (!c) return false;
  const code = (c.code || '').toLowerCase();
  const name = c.name_ja || '';
  return code === 'fusui_project' || code.includes('fusui') || name.includes('風水プロジェクト');
}

function _buildFusuiTable(sheet) {
  const rows = sheet.rows || [];
  if (!rows.length) return '';
  const hIdx = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx : -1;
  const startRow = hIdx >= 0 ? hIdx + 1 : 0;
  const maxCols = Math.max(1, ...rows.map(r => r.length));

  let html = '<div class="fusui-hanchu-table-wrap"><table class="fusui-hanchu-table">';

  if (hIdx >= 0) {
    html += '<thead><tr>';
    for (let ci = 0; ci < maxCols; ci++) {
      const h = (_resolveSheetColHeading(sheet, ci) || _cleanExcelCell((rows[hIdx] || [])[ci])).trim();
      const isNum = ci > 0 && ci >= maxCols - 3;
      html += `<th class="fusui-hanchu-th${isNum ? ' fusui-hanchu-th-num' : ''}">${esc(h)}</th>`;
    }
    html += '</tr></thead>';
  }

  html += '<tbody>';
  let visibleRow = 0;
  for (let ri = startRow; ri < rows.length; ri++) {
    const vals = Array.from({length: maxCols}, (_, ci) => _cleanExcelCell((rows[ri] || [])[ci]));
    if (!vals.some(Boolean)) continue;
    visibleRow++;
    const hasTotal = vals.some(v => /合計|小計|TOTAL/i.test(v));
    const rowClass = hasTotal ? 'fusui-hanchu-row-total' : visibleRow % 2 === 0 ? 'fusui-hanchu-row-alt' : '';
    html += `<tr class="${rowClass}">`;
    for (let ci = 0; ci < maxCols; ci++) {
      const v = vals[ci] || '';
      const isNum = v && /^[\d,，.\-￥¥\s]+$/.test(v) && /\d/.test(v);
      html += `<td class="fusui-hanchu-td${isNum ? ' fusui-hanchu-td-num' : ''}">${esc(v)}</td>`;
    }
    html += '</tr>';
  }
  html += '</tbody></table></div>';
  return html;
}

function _renderFusuiHanchuView(result, wrap, selClient) {
  const dataSheet = _xlsSheets.find(s => s.name !== 'Full Text') || _xlsSheets[0];
  const fullText = (result.fused_text || result.text || '');
  const lines = fullText.split('\n').map(l => l.trim()).filter(Boolean);

  const hIdx = dataSheet && dataSheet.hasHeader && dataSheet.headerIdx >= 0 ? dataSheet.headerIdx : -1;
  const preambleRows = hIdx > 0 && dataSheet ? dataSheet.rows.slice(0, hIdx) : [];
  const preambleLines = preambleRows.map(r => r.filter(Boolean).join('　').trim()).filter(Boolean);
  const allMetaLines = [...preambleLines, ...lines];

  // Extract metadata helpers
  const findLine = (...kwds) => allMetaLines.find(l => kwds.some(k => l.includes(k))) || '';
  const extractVal = (line, ...labels) => {
    if (!line) return '';
    for (const label of labels) {
      const idx = line.indexOf(label);
      if (idx >= 0) return line.slice(idx + label.length).replace(/^[:：\s]+/, '').trim();
    }
    return line.trim();
  };

  const ateleLine     = findLine('宛先');
  const hatuchuLine   = allMetaLines.find(l => /(?:発|尭|韋|死|禿|飛)?注[日目]|発注日/.test(l) && !/納品|神品/.test(l)) || '';
  const nohinDateLine = findLine('納品指定日', '納品日');
  const nohinPlaceLine= findLine('納品場所');
  const postalLine    = findLine('〒');
  const telLine       = findLine('TEL', 'Tel', '電話');
  const faxLine       = findLine('FAX', 'Fax');

  const orderDate  = _extractOrderDate(result)
    || extractVal(hatuchuLine, '発注日', '禿注目', '尭注日', '死注日')
    || '';
  const nohinDate  = extractVal(nohinDateLine, '納品指定日', '納品日');
  const nohinPlace = extractVal(nohinPlaceLine, '納品場所');
  const vendor     = extractVal(ateleLine, '宛先') || (preambleLines[1] || '');

  const noteLines = lines.filter(l => l.startsWith('※') || l.startsWith('＊'));
  const clientObj = selClient || result?.client || {};
  const companyName = clientObj.name_ja || '風水プロジェクト';

  let html = '<div class="doc-view doc-fusui-hanchu">';

  // ── Title Header ──
  html += `<div class="fusui-hanchu-header">
    <div class="fusui-hanchu-title">発注書</div>
    <div class="fusui-hanchu-company">株式会社${esc(companyName)}（ゆうき市場）</div>
  </div>`;

  // ── Info Section ──
  html += '<div class="fusui-hanchu-info">';
  html += '<div class="fusui-hanchu-info-left">';
  html += '<div class="fusui-hanchu-info-label">宛先</div>';
  if (vendor) html += `<div class="fusui-hanchu-recipient">${esc(vendor)}　御中</div>`;
  html += '</div>';
  html += '<div class="fusui-hanchu-info-right">';
  html += '<div class="fusui-hanchu-info-label">発注元</div>';
  if (postalLine) html += `<div class="fusui-hanchu-addr-line">${esc(postalLine)}</div>`;
  if (telLine)    html += `<div class="fusui-hanchu-addr-line">${esc(telLine)}</div>`;
  if (faxLine)    html += `<div class="fusui-hanchu-addr-line">${esc(faxLine)}</div>`;
  if (!postalLine && !telLine) html += `<div class="fusui-hanchu-addr-line">${esc(companyName)}</div>`;
  html += '</div>';
  html += '</div>';

  // ── Date Row ──
  if (orderDate || nohinDate || nohinPlace) {
    html += '<div class="fusui-hanchu-dates">';
    if (orderDate)  html += `<div class="fusui-hanchu-date-item"><span class="fusui-hanchu-date-label">発注日:</span><span>${esc(orderDate)}</span></div>`;
    if (nohinDate)  html += `<div class="fusui-hanchu-date-item"><span class="fusui-hanchu-date-label">納品指定日:</span><span>${esc(nohinDate)}</span></div>`;
    if (nohinPlace) html += `<div class="fusui-hanchu-date-item"><span class="fusui-hanchu-date-label">納品場所:</span><span>${esc(nohinPlace)}</span></div>`;
    html += '</div>';
  }

  // ── Product Table ──
  if (dataSheet && Array.isArray(dataSheet.rows) && dataSheet.rows.length) {
    html += _buildFusuiTable(dataSheet);
  } else if (fullText) {
    html += `<div style="padding:16px 28px"><pre style="font-size:.82rem;white-space:pre-wrap">${esc(fullText)}</pre></div>`;
  }

  // ── Notes ──
  if (noteLines.length) {
    html += '<div class="fusui-hanchu-notes">';
    for (const note of noteLines) html += `<div class="fusui-hanchu-note">${esc(note)}</div>`;
    html += '</div>';
  }

  html += '</div>';
  wrap.innerHTML = html;
}
// ── End 風水プロジェクト Renderer ──

function _renderDocumentView(result) {
  const wrap = document.getElementById('xlsDocWrap');
  if (!wrap) return;
  if (!result) { wrap.innerHTML = '<div class="doc-empty">データがありません</div>'; return; }

  const dataSheet = _xlsSheets.find(s => s.name !== 'Full Text') || _xlsSheets[0];
  const selClient = typeof _getXlsSelectedClient === 'function' ? _getXlsSelectedClient() : null;
  const clientName = selClient ? (selClient.name_ja || '') : (result.client?.name_ja || '');

  // Client-specific renderers
  if (_isFusuiClient(selClient, result)) {
    _renderFusuiHanchuView(result, wrap, selClient);
    return;
  }

  const fullText = (result.fused_text || result.text || '');
  const lines = fullText.split('\n').map(l => l.trim()).filter(Boolean);
  const noteLines = lines.filter(l => l.startsWith('※') || l.startsWith('＊'));

  // Rows before the client header row are document preamble/metadata
  const hIdx = dataSheet && dataSheet.hasHeader && dataSheet.headerIdx >= 0 ? dataSheet.headerIdx : -1;
  const preambleRows = hIdx > 0 && dataSheet ? dataSheet.rows.slice(0, hIdx) : [];

  // Find document title: prefer preamble, fallback to full text
  const DOC_KEYWORDS = ['発注書','注文書','週間','明細書','連絡表','発注リスト','確認書','請求書','見積書'];
  let titleText = '';
  for (const row of preambleRows) {
    const t = row.filter(Boolean).join(' ').trim();
    if (DOC_KEYWORDS.some(kw => t.includes(kw))) { titleText = t; break; }
  }
  if (!titleText) for (const l of lines) { if (DOC_KEYWORDS.some(kw => l.includes(kw))) { titleText = l; break; } }
  if (!titleText && lines.length) titleText = lines[0];

  // Build metadata from preamble rows — skip title row and noise (email headers, @ addresses)
  const NOISE_RE = /^Gmail|@|^<|^\s*$|^Inbox|^Re:|^Fwd:/i;
  const metaItems = preambleRows
    .map(row => row.filter(Boolean).join('　').trim())
    .filter(t => t && t !== titleText && !NOISE_RE.test(t));

  let html = '<div class="doc-view">';

  // ── Header ──
  html += '<div class="doc-header">';
  if (titleText) html += `<div class="doc-title">${esc(titleText)}</div>`;
  if (clientName && !titleText.includes(clientName)) html += `<div class="doc-client-name">${esc(clientName)}</div>`;
  if (metaItems.length) {
    html += '<div class="doc-meta">';
    for (const item of metaItems) {
      const parts = item.split(/[\/／]/);
      html += '<div class="doc-meta-row">';
      for (const p of parts) if (p.trim()) html += `<span class="doc-meta-item">${esc(p.trim())}</span>`;
      html += '</div>';
    }
    html += '</div>';
  }
  html += '</div>';

  // ── Table (only rows from headerIdx onward) ──
  if (dataSheet && Array.isArray(dataSheet.rows) && dataSheet.rows.length) {
    html += _buildDocTable(dataSheet);
  } else {
    html += `<div class="doc-fulltext"><pre>${esc(fullText)}</pre></div>`;
  }

  // ── Notes ──
  if (noteLines.length) {
    html += '<div class="doc-notes">';
    for (const note of noteLines) html += `<div class="doc-note">${esc(note)}</div>`;
    html += '</div>';
  }
  html += '</div>';
  wrap.innerHTML = html;
}

function _buildDocTable(sheet) {
  const rows = sheet.rows || [];
  if (!rows.length) return '';
  const hIdx = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx : -1;
  const startRow = hIdx >= 0 ? hIdx + 1 : 0;   // data starts after header
  const maxCols = Math.max(1, ...rows.map(r => r.length));

  let html = '<div class="doc-table-wrap"><table class="doc-table">';

  // Client-aware column headers
  if (hIdx >= 0) {
    html += '<thead><tr>';
    for (let ci = 0; ci < maxCols; ci++) {
      const h = (_resolveSheetColHeading(sheet, ci) || _cleanExcelCell((rows[hIdx] || [])[ci])).trim();
      html += `<th class="doc-th">${esc(h)}</th>`;
    }
    html += '</tr></thead>';
  }

  // Only data rows (hIdx+1 onward)
  html += '<tbody>';
  let visibleRow = 0;
  for (let ri = startRow; ri < rows.length; ri++) {
    const vals = Array.from({length: maxCols}, (_, ci) => _cleanExcelCell((rows[ri] || [])[ci]));
    if (!vals.some(Boolean)) continue;
    visibleRow++;
    const hasTotal = vals.some(v => /合計|小計|TOTAL/i.test(v));
    const isCategory = vals.filter(Boolean).length <= 2 && !((vals[0] || '').match(/^\d/)) && maxCols > 2;
    const rowClass = hasTotal ? 'doc-row-total' : isCategory ? 'doc-row-category' : visibleRow % 2 === 0 ? 'doc-row-alt' : '';
    html += `<tr class="${rowClass}">`;
    for (let ci = 0; ci < maxCols; ci++) {
      const v = vals[ci] || '';
      const isNum = v && !isNaN(parseFloat(v.replace(/[¥円,，\s]/g, ''))) && /[\d]/.test(v);
      html += `<td class="doc-td${isNum ? ' doc-td-num' : ''}">${esc(v)}</td>`;
    }
    html += '</tr>';
  }
  html += '</tbody></table></div>';
  return html;
}

/** Exact client code from UI dropdown / DB — preferred over fuzzy name matching. */
function _clientCode(client) {
  return String(client?.code || '').toLowerCase().trim();
}

/**
 * Per-client OCR/発注書 profile (mirrors backend/client_ocr.py).
 * haibukiya_layout | wald | joso | generic | ''
 */
function _clientOcrProfile(client) {
  const code = _clientCode(client);
  if (!code) return '';
  if (code === 'haibukiya' || code === 'national' || code === 'national_azabu') return 'haibukiya_layout';
  if (code === 'worlddelica') return 'wald';
  if (code === 'greenwald') return 'greenwald';
  if (code === 'santoku') return 'santoku';
  if (code === 'chiba_auto' || code === 'chiba_jidou') return 'chiba_auto';
  if (code === 'chiba santoku' || code === 'chiba_santoku' || /^chiba[_-]?gunma$/.test(code)) return 'chiba_gunma';
  if (code === 'rosen') return 'rosen';
  if (code === 'joso' || code === 'jososeikyo') return 'joso';
  if (code === 'fusui_project' || code === 'fusui') return 'fusui';
  if (code === 'nanohana') return 'nanohana';
  return 'generic';
}

function _isGreenwaldClient(client) {
  return _clientOcrProfile(client) === 'greenwald';
}

/** 三徳 only — code=santoku, or name 三徳 (not 千葉_群馬). */
function _isSantokuClient(client) {
  if (!client) return false;
  if (_clientOcrProfile(client) === 'santoku') return true;
  const code = String(client.code || '').trim().toLowerCase();
  if (code === 'santoku') return true;
  // Never treat 千葉_群馬 / 千葉自動 / chiba santoku as 三徳 dedicated OCR.
  if (/chiba|群馬|gunma|自動発注/i.test(`${code} ${client.name_ja || ''}`)) return false;
  return /三徳/.test(String(client.name_ja || '')) || /三徳/.test(String(client.name_en || ''));
}

/** Printed 三徳 layout: 商品名|産地|規格|MM/DD…(OCR week)|総計 — e.g. 09/28|09/29|10/01|10/02 */
const _SAN_FIXED_HEADERS = ['商品名', '産地', '規格'];
const _SAN_NOISE_RE = /いつもお世話|宜しくお願い|よろしくお願い|㈱\s*三徳|株式会社三徳|\(株\)\s*三徳|御中|中小原|発注書です|の発注書/;

function _sanParseDateLabels(text) {
  const out = [];
  const s = String(text || '');
  const re = /(\d{1,2})\s*[\/／月]\s*(\d{1,2})/g;
  let m;
  while ((m = re.exec(s))) {
    const mo = parseInt(m[1], 10);
    const d = parseInt(m[2], 10);
    if (mo >= 1 && mo <= 12 && d >= 1 && d <= 31) {
      out.push(`${String(mo).padStart(2, '0')}/${String(d).padStart(2, '0')}`);
    }
  }
  // OCR glitch "111/14" — recover via digit+MM/DD when plain match missed.
  if (!out.length) {
    const re2 = /\d(\d{1,2})\s*[\/／月]\s*(\d{1,2})/g;
    while ((m = re2.exec(s))) {
      const mo = parseInt(m[1], 10);
      const d = parseInt(m[2], 10);
      if (mo >= 1 && mo <= 12 && d >= 1 && d <= 31) {
        out.push(`${String(mo).padStart(2, '0')}/${String(d).padStart(2, '0')}`);
      }
    }
  }
  return out;
}

/** Unique MM/DD from OCR week — no weekday names, no forced 7-day pad. */
function _sanUniqueWeekDates(dates, baseIso = '') {
  const cleaned = [];
  const seen = new Set();
  (dates || []).forEach(d => {
    _sanParseDateLabels(d).forEach(lab => {
      if (!seen.has(lab)) { seen.add(lab); cleaned.push(lab); }
    });
    const s = String(d || '').trim();
    if (/^\d{1,2}\/\d{1,2}$/.test(s)) {
      const [mo, da] = s.split('/');
      const lab = `${String(parseInt(mo, 10)).padStart(2, '0')}/${String(parseInt(da, 10)).padStart(2, '0')}`;
      if (!seen.has(lab)) { seen.add(lab); cleaned.push(lab); }
    }
  });
  if (!cleaned.length && baseIso) {
    const im = String(baseIso).match(/^(20\d{2})-(\d{1,2})-(\d{1,2})$/);
    if (im) {
      cleaned.push(`${String(parseInt(im[2], 10)).padStart(2, '0')}/${String(parseInt(im[3], 10)).padStart(2, '0')}`);
    }
  }
  return cleaned;
}

function _sanIsNoiseRow(cells) {
  const parts = (cells || []).map(c => String(c || '').trim());
  const blob = parts.join('').replace(/[　\s]/g, '');
  if (!blob) return true;
  if (_SAN_NOISE_RE.test(blob)) return true;
  if (/お願い|お世話|致します|いたします/.test(blob)) return true;
  // Date-range / meta lines that landed in 商品名 (e.g. 11/9〜ベジコープ 2026/11/09).
  const name = parts[0] || '';
  if (/\d{1,2}\s*[\/／]\s*\d{1,2}\s*[〜～~]/.test(name)) return true;
  if (/^20\d{2}[\/\-年]/.test(name) || /20\d{2}[\/\-]\d{1,2}[\/\-]\d{1,2}/.test(name)) return true;
  // Origin cell is a calendar date only.
  const origin = parts[1] || '';
  if (/^20\d{2}[\/\-]\d{1,2}[\/\-]\d{1,2}$/.test(origin.replace(/\s/g, ''))) return true;
  if (/^(株\)|㈱|\(株\))/.test(blob) && /御中|三徳|ベジコープ御中/.test(blob) && !/リーフ|レタス|菜/.test(blob)) return true;
  return false;
}

/** Keep only real product lines for 三徳 (drop greetings / address / signature). */
function _sanIsProductRow(name, origin, spec, qtys) {
  const n = String(name || '').trim();
  const o = String(origin || '').trim();
  const sp = String(spec || '').trim();
  const blob = `${n}${o}${sp}`.replace(/[　\s]/g, '');
  if (!blob) return false;
  if (_sanIsNoiseRow([n, o, sp])) return false;
  if (/ベジコープ|リーフ|レタス|菜|ねぎ|葱|ほうれん草|ハーブ|サニー|グリーン/.test(blob)) return true;
  if (n && o && /千葉|茨城|群馬|長野|栃木|埼玉|静岡|神奈川|東京|北海道/.test(o) && !/^\d+$/.test(n)) return true;
  if (n && (qtys || []).some(q => /^\d+$/.test(String(q)) && String(q) !== '0')) return true;
  return false;
}

/** DeepSeek HTML leaks / OCR misreads (th, #, $+ → 総計). */
function _sanCleanCell(text) {
  let t = String(text ?? '').replace(/<[^>]+>/g, '').trim();
  if (!t) return '';
  const compact = t.replace(/[\s　]+/g, '');
  if (/^(?:th|td|tr|thead|tbody|#|＃)$/i.test(compact)) return '';
  if (/^(?:\$\+?|＄\+?|\$\s*\+|＄\s*＋)$/.test(compact)) return '総計';
  if (/^(?:総計|合計|計)$/.test(compact)) return compact === '合計' ? '合計' : '総計';
  return t;
}

function _sanIsJunkCell(text) {
  const compact = String(text ?? '').replace(/<[^>]+>/g, '').replace(/\s+/g, '');
  return /^(?:th|td|tr|thead|tbody|#|＃)$/i.test(compact);
}

function _sanIsTotalAlias(text) {
  const compact = String(text ?? '').replace(/\s+/g, '');
  return /^(?:総計|合計|計|\$\+?|＄\+?|\$\s*\+|＄\s*＋)$/.test(compact);
}

function _sanRejoinSpecFragments(name, origin, spec, qtys) {
  name = String(name || '').trim();
  origin = String(origin || '').trim();
  spec = String(spec || '').trim();
  qtys = (qtys || []).map(q => String(q || '').trim());
  if (qtys.length && /^[gGｇＧ]$/.test(qtys[0] || '') && /\d/.test(spec)) {
    spec = spec.replace(/\s+/g, '') + qtys[0];
    qtys[0] = '0';
  }
  const m = spec.match(/^([０-９0-9]+)\s+([０-９0-9]{2})$/);
  if (m && !/[gGｇＧ本袋]/.test(spec)) spec = `${m[1]}${m[2]}g`;
  if (/^\d{1,3}$/.test(name)) name = '';
  if (/^F[-−–]?$/i.test(origin)) origin = '';
  return [name, origin, spec, qtys];
}

function _sanSplitLeftFields(name, origin, spec) {
  name = String(name || '').trim();
  origin = String(origin || '').trim();
  spec = String(spec || '').trim();
  const pullSpec = (text) => {
    const m = String(text || '').trim().match(/^(.+?)[\s　]+((?:[０-９0-9]+\s*[gGｇＧｋＫkKgG]*[gGｇＧ]?|[SMLＸXLx]{1,3}|[０-９0-9]+本|[０-９0-9]+袋))$/);
    return m ? [m[1].trim(), m[2].trim()] : [text, ''];
  };
  if (origin && (!spec || /^\d+$/.test(spec))) {
    const [o2, s2] = pullSpec(origin);
    if (s2) { origin = o2; spec = s2; }
  }
  if (!name && origin && origin.includes('ベジコープ') && !/[都道府県市区]|千葉|茨城|群馬|長野/.test(origin)) {
    name = origin; origin = '';
  }
  if (origin && /^(?:[０-９0-9]+[gGｇＧ]|[SMLＸXLx]{1,3})$/.test(origin.replace(/\s/g, '')) && !spec) {
    if (name && /千葉|茨城|群馬|長野|栃木/.test(name)) {
      spec = origin; origin = name; name = '';
    } else {
      spec = origin; origin = '';
    }
  }
  return [name, origin, spec];
}

function _sanExpandQtyCells(rawQtys, nDates) {
  const tokens = [];
  (rawQtys || []).forEach(q => {
    const parts = String(q || '').match(/\d+/g);
    if (parts && parts.length) tokens.push(...parts);
    else tokens.push('');
  });
  const out = [];
  for (let i = 0; i < tokens.length && out.length < nDates; i++) {
    out.push(tokens[i] !== '' ? tokens[i] : '0');
  }
  while (out.length < nDates) out.push('0');
  return out.slice(0, nDates);
}

/**
 * Force 三徳 headings to 商品名|産地|規格|MM/DD…(OCR week)|総計.
 * Example: 商品名|産地|規格|09/28|09/29|10/01|10/02|総計
 * Splits stacked date headers; never weekday names; drops greeting/noise rows.
 */
function _normalizeSantokuOrderRows(hdr, body, baseIso) {
  let header = (hdr || []).map(c => _sanCleanCell(c));
  let rows = (body || []).map(r => (Array.isArray(r) ? r.map(c => _sanCleanCell(c)) : []));

  // Drop leading row-index column when body col0 is all small ints + junk header.
  if (header.length > 4 && rows.length && rows.every(r => /^\d{1,3}$/.test(String(r[0] || '').trim() || 'x'))) {
    const h0 = String(header[0] || '').trim();
    if (!h0 || _sanIsJunkCell(h0) || h0 === '#' || /^No\.?$/i.test(h0)) {
      header = header.slice(1);
      rows = rows.map(r => r.slice(1));
    }
  }

  // Promote a body row that is really the date band into the header.
  if (rows.length) {
    const dateHits = rows[0].reduce((n, c) => n + (_sanParseDateLabels(c).length ? 1 : 0), 0);
    const hdrDates = header.reduce((n, c) => n + (_sanParseDateLabels(c).length ? 1 : 0), 0);
    if (dateHits >= 2 && hdrDates < 2) {
      header = rows[0].slice();
      rows = rows.slice(1);
    }
  }

  const collected = [];
  header.forEach(h => { _sanParseDateLabels(h).forEach(d => collected.push(d)); });
  // Also pull dates from early body rows if header still blank (dates-in-row bug).
  if (collected.length < 2) {
    rows.slice(0, 2).forEach(r => {
      (r || []).forEach(c => { _sanParseDateLabels(c).forEach(d => collected.push(d)); });
    });
  }
  const week = _sanUniqueWeekDates(collected, baseIso);
  const outHeader = [..._SAN_FIXED_HEADERS, ...week, '総計'];
  const nDates = week.length;

  // Locate original date / total indices on the source header.
  const srcDateIdx = [];
  let srcTotalIdx = -1;
  header.forEach((h, i) => {
    if (_sanParseDateLabels(h).length) srcDateIdx.push(i);
    else if (_sanIsTotalAlias(h)) srcTotalIdx = i;
  });
  // If dates lived only in promoted header cells that also hold other labels,
  // fall back to columns after the first 3 fixed.
  if (!srcDateIdx.length) {
    for (let i = 3; i < header.length; i++) {
      if (i === srcTotalIdx) continue;
      srcDateIdx.push(i);
    }
  }
  if (srcTotalIdx < 0 && header.length) {
    const last = header.length - 1;
    if (!srcDateIdx.includes(last)) srcTotalIdx = last;
  }

  const outBody = [];
  rows.forEach(r => {
    if (_sanIsNoiseRow(r)) return;
    // Skip a leftover date-band / th|#|$+ junk row.
    const filled = (r || []).filter(c => String(c || '').trim());
    const rowDateHits = (r || []).reduce((n, c) => n + (_sanParseDateLabels(c).length ? 1 : 0), 0);
    const junkHits = (r || []).reduce((n, c) => {
      if (_sanIsJunkCell(c)) return n + 1;
      const s = String(c || '');
      if (_sanIsTotalAlias(s) && !/総計|合計|計/.test(s.replace(/\s+/g, ''))) return n + 1;
      return n;
    }, 0);
    if (rowDateHits >= Math.max(2, Math.floor(filled.length * 0.5))) return;
    if (junkHits && junkHits + rowDateHits >= filled.length) return;

    let name0 = r[0] || '';
    let origin0 = r[1] || '';
    let spec0 = r[2] || '';
    let [name, origin, spec] = _sanSplitLeftFields(name0, origin0, spec0);
    let rawQtys = srcDateIdx.length
      ? srcDateIdx.map(i => r[i] || '')
      : r.slice(3, 3 + Math.max(nDates, 1));
    [name, origin, spec, rawQtys] = _sanRejoinSpecFragments(name, origin, spec, rawQtys);
    if (!name && !origin && !spec) {
      const qtyBlob = rawQtys.join('');
      if (!/\d/.test(qtyBlob)) return;
    }
    const qtys = nDates ? _sanExpandQtyCells(rawQtys, nDates) : [];
    let total = srcTotalIdx >= 0 ? _sanCleanCell(r[srcTotalIdx] || '') : '';
    if (total === '総計' || total === '合計' || _sanIsJunkCell(total)) total = '';
    if (!total && qtys.length) {
      total = String(qtys.reduce((s, q) => s + (parseInt(q, 10) || 0), 0));
    }
    if (!_sanIsProductRow(name, origin, spec, qtys)) return;
    outBody.push([name, origin, spec, ...qtys, total]);
  });

  return { header: outHeader, body: outBody };
}

function _isChibaAutoClient(client) {
  if (!client) return false;
  if (_clientOcrProfile(client) === 'chiba_auto') return true;
  const code = String(client.code || '').trim().toLowerCase();
  const name = String(client.name_ja || '');
  if (code === 'chiba_auto' || code === 'chiba_jidou') return true;
  // Distinct from 千葉_群馬週間発注書.
  if (/群馬|chiba\s*santoku|chiba[_-]?gunma/i.test(`${code} ${name}`)) return false;
  return /千葉自動発注書|chiba.?auto/i.test(`${code} ${name}`);
}

/** Date-column indices for 千葉自動発注書 (fallback: cols after 品目/単位). */
function _chibaAutoDateColIndices(headers) {
  const hdrs = headers || [];
  const idxs = hdrs
    .map((h, i) => (_isChibaGunmaDateHeader(h) ? i : -1))
    .filter(i => i >= 0);
  if (idxs.length) return idxs;
  // Skip 品目/単位/総計 — treat middle cols as dates.
  return hdrs
    .map((h, i) => {
      const s = String(h || '').trim();
      if (/^品目$|^単位$|^総計$|^合計$/.test(s)) return -1;
      if (i <= 1) return -1;
      return i;
    })
    .filter(i => i >= 0 && !/^総計$|^合計$/.test(String(hdrs[i] || '').trim()));
}

function _chibaAutoDateCellBlank(v) {
  const raw = String(v ?? '').trim();
  if (!raw || raw === '-' || /休止/.test(raw)) return true;
  if (/^(ＣＳ|CS|ＰＣ|PC|pc|箱|本|kg|ＫＧ)$/i.test(raw.replace(/\s+/g, ''))) return true;
  if (/^[ＰＰCＳScｓs\/\s]+$/i.test(raw)) return true;
  return !/\d/.test(raw);
}

/** True when any date-column cell contains 「休止」 (skip whole row). */
function _chibaAutoHasKyushiInDateCols(headers, row) {
  const cells = row || [];
  const dateIdxs = _chibaAutoDateColIndices(headers);
  if (dateIdxs.length) {
    return dateIdxs.some(ci => String(cells[ci] ?? '').includes('休止'));
  }
  return cells.slice(2).some(c => String(c ?? '').includes('休止'));
}

/** True when every date column is empty / non-numeric. */
function _chibaAutoAllDateColsEmpty(headers, row) {
  const cells = row || [];
  const dateIdxs = _chibaAutoDateColIndices(headers);
  if (!dateIdxs.length) return false;
  return dateIdxs.every(ci => _chibaAutoDateCellBlank(cells[ci]));
}

/** Drop rows with 「休止」 in dates, or all date columns empty (千葉自動発注書). */
function _filterChibaAutoKyushiRows(headers, bodyRows) {
  const hdrs = (headers || []).map(h => String(h ?? ''));
  const body = (bodyRows || [])
    .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []))
    .filter(r => r.some(v => String(v).trim()))
    .filter(r => !_chibaAutoHasKyushiInDateCols(hdrs, r))
    .filter(r => !_chibaAutoAllDateColsEmpty(hdrs, r));
  return { headers: hdrs, body };
}

function _isJosoClient(client) {
  if (!client) return false;
  if (_clientOcrProfile(client) === 'joso') return true;
  const code = String(client.code || '').trim().toLowerCase();
  const name = String(client.name_ja || '');
  return code === 'joso' || code === 'jososeikyo' || name.includes('常総');
}

function _isNanohanaClient(client) {
  if (!client) return false;
  if (_clientOcrProfile(client) === 'nanohana') return true;
  return /なのはな|nanohana/i.test(`${client.code || ''} ${client.name_ja || ''}`);
}

function _isHaibukiyaClient(client) {
  // ナショナル麻布 shares 灰吹屋 layout — exact codes only.
  return _clientOcrProfile(client) === 'haibukiya_layout';
}


/** ローゼン only — exact code=rosen. */
function _isRosenClient(client) {
  return _clientOcrProfile(client) === 'rosen';
}

function _normSkipCellText(s) {
  return String(s || '').replace(/[　\s]+/g, '').toLowerCase();
}

const _CHIBA_GUNMA_SKIP_TOKENS = [
  '休止', '箱休止', '千葉経由', '箱数', 'ピノファーム', 'ピノファ-ム', 'ピノファ',
  '別途fax', '別途ｆａｘ', '発注書を別途',
];

function _chibaGunmaShouldSkipRow(rowCells) {
  const cells = (rowCells || []).map(c => _normSkipCellText(c)).filter(Boolean);
  if (!cells.length) return false;
  return cells.some(cell =>
    _CHIBA_GUNMA_SKIP_TOKENS.some(tok => cell.includes(_normSkipCellText(tok)))
  );
}

function _chibaGunmaDateValueBlank(v) {
  const raw = String(v ?? '').trim();
  if (!raw || raw === '0' || raw === '-' || raw === '変更') return true;
  const n = _normSkipCellText(raw);
  return n === '箱休止' || n === '休止' || n === '千葉経由' || n.includes('箱数');
}

/** True for 千葉_群馬 weekday / MM/DD / N月N日 date headers (and legacy "(日付列)"). */
function _isChibaGunmaDateHeader(h) {
  const s = String(h ?? '').trim();
  if (!s) return false;
  if (/^\(?日付列\)?$/i.test(s) || /^納品日$/i.test(s) || /^曜日$/i.test(s)) return true;
  if (_parseWeekdayHeadingToken(s)) return true;
  if (_isDateColumn(s)) return true;
  if (/^\d{1,2}\s*[\/\.\-]\s*\d{1,2}/.test(s)) return true;
  if (/\d{1,2}\s*月\s*\d{1,2}\s*日/.test(s)) return true;
  return false;
}

function _isChibaGunmaWeeklyClient(client) {
  if (!client) return false;
  if (_clientOcrProfile(client) === 'chiba_gunma') return true;
  const blob = `${client.code || ''} ${client.name_ja || ''} ${client.name_en || ''}`;
  if (/^santoku$/i.test(String(client.code || '').trim())) return false;
  return /千葉[_・\s]?群馬|chiba\s*santoku|chiba[_.\s-]?gunma/i.test(blob);
}

/**
 * Dedupe Haibukiya date columns.
 * - Same calendar date (or same weekday when M/D missing) + 変更 flag → keep first L→R.
 * - When two full weeks were merged, keep the denser week (more filled cells); ties → first.
 * Returns { headers, keepIndices } so body cells stay aligned.
 */
function _dedupeHaibukiyaDateColumns(headers, bodyRows = []) {
  const hdrs = Array.isArray(headers) ? headers.map(c => String(c || '')) : [];
  const body = Array.isArray(bodyRows) ? bodyRows : [];
  const dateMeta = [];
  hdrs.forEach((h, i) => {
    const tok = _parseWeekdayHeadingToken(h);
    if (!tok || !tok.dow) return;
    const isChange = /変更/.test(h);
    const md = (tok.month && tok.day) ? `${tok.month}/${tok.day}` : '';
    dateMeta.push({ i, h, dow: tok.dow, md, isChange });
  });
  if (!dateMeta.length) {
    return { headers: hdrs, keepIndices: hdrs.map((_, i) => i) };
  }

  const fillScore = (ci) => body.reduce((n, r) => {
    const v = String((r || [])[ci] ?? '').trim();
    return n + (v && v !== '0' && v !== '-' && v !== '変更' ? 1 : 0);
  }, 0);

  // Group qty columns by weekday to detect a duplicated week.
  const qtyByDow = new Map();
  dateMeta.filter(m => !m.isChange).forEach(m => {
    if (!qtyByDow.has(m.dow)) qtyByDow.set(m.dow, []);
    qtyByDow.get(m.dow).push(m);
  });
  const hasDupWeek = [...qtyByDow.values()].some(arr => arr.length > 1);

  const drop = new Set();
  if (hasDupWeek) {
    // Score each "week slot" (0 = first occurrence of 月, 1 = second, …)
    const slotScores = new Map();
    qtyByDow.forEach(arr => {
      arr.forEach((m, slot) => {
        slotScores.set(slot, (slotScores.get(slot) || 0) + fillScore(m.i));
      });
    });
    let bestSlot = 0;
    let bestScore = -1;
    for (const [slot, sc] of slotScores.entries()) {
      if (sc > bestScore || (sc === bestScore && slot < bestSlot)) {
        bestScore = sc;
        bestSlot = slot;
      }
    }
    // When all empty, keep the first week (left-to-right).
    if (bestScore <= 0) bestSlot = 0;
    qtyByDow.forEach(arr => {
      arr.forEach((m, slot) => { if (slot !== bestSlot) drop.add(m.i); });
    });
    // Matching 変更 columns: same weekday slot order
    const chgByDow = new Map();
    dateMeta.filter(m => m.isChange).forEach(m => {
      if (!chgByDow.has(m.dow)) chgByDow.set(m.dow, []);
      chgByDow.get(m.dow).push(m);
    });
    chgByDow.forEach(arr => {
      arr.forEach((m, slot) => { if (slot !== bestSlot) drop.add(m.i); });
    });
  }

  // Exact same date label / same M/D+変更 → keep first only.
  const seenExact = new Set();
  dateMeta.forEach(m => {
    if (drop.has(m.i)) return;
    const key = m.md
      ? `${m.md}|${m.isChange ? 1 : 0}`
      : `${m.dow}|${m.isChange ? 1 : 0}|${m.h}`;
    if (seenExact.has(key)) {
      drop.add(m.i);
      return;
    }
    seenExact.add(key);
  });

  const keepIndices = hdrs.map((_, i) => i).filter(i => !drop.has(i));
  return {
    headers: keepIndices.map(i => hdrs[i]),
    keepIndices,
  };
}

function _dedupeHaibukiyaDateHeaders(headers, bodyRows = []) {
  return _dedupeHaibukiyaDateColumns(headers, bodyRows).headers;
}

function _haiIsCategoryRow(name) {
  const n = String(name || '').trim();
  if (!n) return false;
  return n.endsWith('類') || n.includes('イタリア') || n.includes('レストラン')
    || n.includes('ご確認') || n.includes('サンプル') || n.includes('今後の予定')
    || n.startsWith('【') || n.startsWith('▼');
}

function _haiDateValueBlank(v) {
  const s = String(v ?? '').trim();
  return s === '' || s === '0' || s === '-' || s === '変更';
}

function _haiRowHasDateData(row, dateIndices) {
  if (!dateIndices.length) return true;
  return dateIndices.some(ci => !_haiDateValueBlank((row || [])[ci]));
}

function _haiCleanCell(header, value) {
  let v = String(value ?? '').trim();
  if (!v) return '';
  const h = String(header || '');
  if (h.includes('JAN')) {
    const digits = v.replace(/\D/g, '');
    return digits.length >= 8 ? digits : v;
  }
  if (h.includes('単価') || /価格|金額/.test(h)) {
    return v.replace(/,/g, '');
  }
  return v;
}

function _isWaldClient(client) {
  // worlddelica — code-exact profile check.
  return _clientOcrProfile(client) === 'wald';
}



function _waldCompact(s) {
  return String(s || '').normalize('NFKC').replace(/[\s\u3000]/g, '');
}

function _waldHeaderRole(cell) {
  const c = _waldCompact(cell);
  if (!c) return '';
  if (c.includes('納品日') || c.includes('日付')) return 'date';
  if (c.includes('商品名') || c.includes('品名') || c === '商品') return 'name';
  if (c.includes('数量')) return 'qty';
  if (c.includes('単位')) return 'unit';
  if (c.includes('備考')) return 'note';
  return '';
}

// Map a scanned grid onto 納品日 / 商品名 / 数量 / 単位 / 備考 by header name.
// Client heading columns are not pasted on by index — that shifts 数量 into 単位.
function _alignRowsToWaldColumns(headers, bodyRows) {
  const hdrs = Array.isArray(headers) ? headers : [];
  const roles = hdrs.map(_waldHeaderRole);
  if (!roles.includes('name') || !(roles.includes('qty') || roles.includes('unit') || roles.includes('note'))) {
    return null;
  }
  if (!roles.includes('date')) {
    const blankIdx = roles.findIndex((role, i) => !role && !_waldCompact(hdrs[i]));
    if (blankIdx >= 0) {
      const sample = bodyRows.map(r => _waldCompact((r || [])[blankIdx])).filter(Boolean).slice(0, 8);
      const dateLike = sample.filter(s => /\d{1,2}[\/月]\d{1,2}/.test(s) || /曜日/.test(s)).length;
      if (sample.length && dateLike >= Math.max(1, Math.ceil(sample.length / 2))) roles[blankIdx] = 'date';
    }
  }
  const order = ['date', 'name', 'qty', 'unit', 'note'];
  const indexes = {};
  roles.forEach((role, i) => {
    if (!role) return;
    if (!indexes[role]) indexes[role] = [];
    indexes[role].push(i);
  });
  let carried = '';
  const rows = [];
  for (const src of bodyRows) {
    const cells = Array.isArray(src) ? src : [];
    const out = order.map(role => (indexes[role] || [])
      .map(i => String(cells[i] || '').trim())
      .filter(Boolean)
      .join(' '));
    if (out[0]) carried = out[0];
    else if (carried && (out[1] || out[2] || out[4])) out[0] = carried;
    if (!out[1] && !out[2] && !out[4]) continue;
    rows.push(out);
  }
  if (!rows.length) return null;
  return { headers: ['納品日', '商品名', '数量', '単位', '備考'], rows };
}

function _buildClientExtractedSheet(sheets, client) {
  if (!client) return null;
  const cols = _parseClientHeadingCols(client);
  if (!cols.length && !_isWaldClient(client) && !_isHaibukiyaClient(client) && !_isRosenClient(client) && !_isGreenwaldClient(client) && !_isSantokuClient(client) && !_isChibaGunmaWeeklyClient(client) && !_isChibaAutoClient(client) && !_isJosoClient(client) && !_isFusuiClient(client)) return null;

  const mainSheet = sheets.find(s => s.name !== 'Full Text') || sheets[0];
  if (!mainSheet || !mainSheet.rows || mainSheet.rows.length < 2) return null;

  // 千葉自動発注書: clone OCR sheet (品目|単位|dates|総計).
  if (_isChibaAutoClient(client)) {
    const caSheet = sheets.find(s => s && String(s.name || '').includes('千葉自動'))
      || sheets.find(s => s && s.name !== 'Full Text' && Array.isArray(s.rows)
        && (s.rows[0] || []).some(c => /品目/.test(String(c || '')) && (s.rows[0] || []).some(x => _isChibaGunmaDateHeader(x))))
      || mainSheet;
    const caRows = caSheet?.rows;
    if (Array.isArray(caRows) && caRows.length > 1) {
      const hdrIdx = (caSheet.hasHeader && caSheet.headerIdx >= 0) ? caSheet.headerIdx : 0;
      let hdr = (caRows[hdrIdx] || []).map(c => String(c ?? ''));
      const preferFixed = ['品目', '単位'];
      const firstDatePos = hdr.findIndex(h => _isChibaGunmaDateHeader(h));
      const fixedCount = firstDatePos > 0 ? Math.min(firstDatePos, preferFixed.length) : preferFixed.length;
      for (let ci = 0; ci < fixedCount; ci++) {
        if (!_isChibaGunmaDateHeader(hdr[ci]) && !/^総計$|^合計$/.test(String(hdr[ci] || '').trim())) {
          hdr[ci] = preferFixed[ci] || hdr[ci];
        }
      }
      while (hdr.length < 2) hdr.push(preferFixed[hdr.length] || '');
      for (let ci = 0; ci < 2; ci++) {
        if (!_isChibaGunmaDateHeader(hdr[ci]) && !/^総計$|^合計$/.test(String(hdr[ci] || '').trim())) {
          hdr[ci] = preferFixed[ci];
        }
      }
      const rawBody = caRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []));
      const filtered = _filterChibaAutoKyushiRows(hdr, rawBody);
      hdr = filtered.headers;
      const body = filtered.body;
      if (body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [hdr, ...body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: hdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
    return null;
  }

  // 常総: clone OCR sheet; force 発注日 → 納期 → OCR No. first (never append 発注日 last via date remapper).
  if (_isJosoClient(client)) {
    const josoSheet = sheets.find(s => s && String(s.name || '').includes('常総'))
      || mainSheet;
    const josoRows = josoSheet?.rows;
    if (Array.isArray(josoRows) && josoRows.length > 1) {
      const hdrIdx = (josoSheet.hasHeader && josoSheet.headerIdx >= 0) ? josoSheet.headerIdx : 0;
      let hdr = (josoRows[hdrIdx] || []).map(c => String(c ?? ''));
      let body = josoRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []))
        .filter(r => r.some(v => String(v).trim()));
      const resCtx = typeof _xlsResult !== 'undefined' ? _xlsResult : (typeof currentResult !== 'undefined' ? currentResult : null);
      const filled = _fillJosoMetaColumns(hdr, body, resCtx);
      hdr = filled.headers;
      body = filled.body;
      if (body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [hdr, ...body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: hdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
    return null;
  }

  if (_isWaldClient(client)) {
    const rows0 = mainSheet.rows;
    let hdrIdx0 = -1;
    for (let i = 0; i < rows0.length; i++) {
      const joined = (rows0[i] || []).map(_waldCompact).join('');
      if ((joined.includes('商品名') || joined.includes('品名')) && (joined.includes('数量') || joined.includes('単位') || joined.includes('備考'))) {
        hdrIdx0 = i;
        break;
      }
    }
    if (hdrIdx0 >= 0) {
      const aligned = _alignRowsToWaldColumns(rows0[hdrIdx0], rows0.slice(hdrIdx0 + 1));
      if (aligned) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [aligned.headers, ...aligned.rows],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: aligned.headers.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
  }

  // 灰吹屋: the OCR sheet already has 品目…備考 + that week's date/変更 columns.
  // Always clone it for 発注書 — never remap through the fixed-only client
  // template (8 cols), which would skip every delivery-date quantity.
  if (_isHaibukiyaClient(client)) {
    const haiSheet = sheets.find(s => s && /灰吹屋\s*OCR/.test(String(s.name || '')))
      || sheets.find(s => s && /ナショナル.*OCR/.test(String(s.name || '')))
      || sheets.find(s => s && String(s.name || '').includes('灰吹屋'))
      || sheets.find(s => s && String(s.name || '').includes('ナショナル'))
      || mainSheet;
    const haiRows = haiSheet?.rows;
    if (Array.isArray(haiRows) && haiRows.length > 1) {
      const hdrIdx = (haiSheet.hasHeader && haiSheet.headerIdx >= 0) ? haiSheet.headerIdx : 0;
      const hdr = (haiRows[hdrIdx] || []).map(c => String(c || ''));
      const body = haiRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []));
      let srcHdr = hdr.slice();
      if (!srcHdr.some(c => _isDateColumn(c) || _parseWeekdayHeadingToken(c))) {
        const ch = Array.isArray(haiSheet.clientHeaders) ? haiSheet.clientHeaders : [];
        if (ch.some(c => _isDateColumn(c) || _parseWeekdayHeadingToken(c))) {
          srcHdr = ch.map(c => String(c || ''));
        }
      }
      // No duplicate dates; keep denser week / first occurrence; align body cols.
      const deduped = _dedupeHaibukiyaDateColumns(srcHdr, body);
      const outHdr = deduped.headers;
      const keep = deduped.keepIndices;
      const dateIndices = outHdr
        .map((h, i) => (_isDateColumn(h) || _parseWeekdayHeadingToken(h)) ? i : -1)
        .filter(i => i >= 0);
      const outBody = body
        .map(r => keep.map((ci, oi) => _haiCleanCell(outHdr[oi], (r || [])[ci])))
        .filter(r => {
          if (_haiIsCategoryRow(r[0])) return false;
          if (!r.some(v => String(v).trim())) return false;
          // Skip rows with empty date data.
          return _haiRowHasDateData(r, dateIndices);
        });
      if (outBody.length) {
        const built = {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [outHdr, ...outBody],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: outHdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
          headingBaseDate: null,
        };
        const iso = _detectSheetInitialIsoDate(built);
        if (iso) built.headingBaseDate = iso;
        return built;
      }
    }
    // Do not fall through to the fixed-column remapper — that drops date qty.
    return null;
  }

  // 三徳: clone → normalize to 商品名|産地|規格|MM/DD…|総計.
  if (_isSantokuClient(client)) {
    const sanSheet = sheets.find(s => s && String(s.name || '') === '三徳 OCR')
      || sheets.find(s => s && String(s.name || '').includes('三徳'))
      || mainSheet;
    const sanRows = sanSheet?.rows;
    if (Array.isArray(sanRows) && sanRows.length > 1) {
      const hdrIdx = (sanSheet.hasHeader && sanSheet.headerIdx >= 0) ? sanSheet.headerIdx : 0;
      const hdr = (sanRows[hdrIdx] || []).map(c => String(c ?? ''));
      const body = sanRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []))
        .filter(r => r.some(v => String(v).trim()));
      const baseIso = sanSheet.headingBaseDate || _detectSheetInitialIsoDate(sanSheet) || '';
      const norm = _normalizeSantokuOrderRows(hdr, body, baseIso);
      if (norm.body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [norm.header, ...norm.body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: norm.header.slice(),
          clientHeadingId: client.id != null ? client.id : null,
          headingBaseDate: baseIso || null,
        };
      }
    }
    return null;
  }

  // グリーンワルド様: clone dedicated OCR sheet (keep blank ケース数/価格; always keep 発注日).
  if (_isGreenwaldClient(client)) {
    const gwSheet = sheets.find(s => s && String(s.name || '') === 'グリーンワルド OCR')
      || sheets.find(s => s && String(s.name || '').includes('グリーンワルド'))
      || mainSheet;
    const gwRows = gwSheet?.rows;
    if (Array.isArray(gwRows) && gwRows.length > 1) {
      const hdrIdx = (gwSheet.hasHeader && gwSheet.headerIdx >= 0) ? gwSheet.headerIdx : 0;
      let hdr = (gwRows[hdrIdx] || []).map(c => String(c ?? ''));
      // Ensure 発注日 column exists even if a generic sheet was used as fallback.
      if (!hdr.some(h => h.includes('発注日'))) {
        hdr = ['発注日', ...hdr];
      }
      let body = gwRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => {
          const cells = Array.isArray(r) ? r.map(c => String(c ?? '')) : [];
          if (hdr[0] === '発注日' && !(gwRows[hdrIdx] || [])[0]?.toString().includes('発注日')) {
            return ['', ...cells];
          }
          return cells;
        })
        .filter(r => r.some(v => String(v).trim()));
      body = _fillOrderDateColumn(hdr, body, typeof _xlsResult !== 'undefined' ? _xlsResult : (typeof currentResult !== 'undefined' ? currentResult : null));
      if (body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [hdr, ...body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: hdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
    return null;
  }

  // 風水プロジェクト: keep letterhead 発注日 on every product row.
  if (_isFusuiClient(client)) {
    const fusuiSheet = sheets.find(s => s && String(s.name || '') === '風水プロジェクト OCR')
      || sheets.find(s => s && String(s.name || '').includes('風水'))
      || mainSheet;
    const fusuiRows = fusuiSheet?.rows;
    if (Array.isArray(fusuiRows) && fusuiRows.length > 1) {
      const hdrIdx = (fusuiSheet.hasHeader && fusuiSheet.headerIdx >= 0) ? fusuiSheet.headerIdx : 0;
      let hdr = (fusuiRows[hdrIdx] || []).map(c => String(c ?? ''));
      let body = fusuiRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []))
        .filter(r => r.some(v => String(v).trim()));
      const resCtx = typeof _xlsResult !== 'undefined' ? _xlsResult : (typeof currentResult !== 'undefined' ? currentResult : null);
      const filled = _fillFusuiDateColumns(hdr, body, resCtx);
      hdr = filled.headers;
      body = filled.body;
      if (body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [hdr, ...body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: hdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
    return null;
  }

  // ローゼン: clone OCR sheet (商品コード|商品名|規格|数量|単価|dates; no 特売/金額).
  // Keep sparse blank day cells — do not remap through generic heading aligner.
  if (_isRosenClient(client)) {
    const rosenSheet = sheets.find(s => s && String(s.name || '') === 'ローゼン OCR')
      || sheets.find(s => s && String(s.name || '').includes('ローゼン'))
      || mainSheet;
    const rosenRows = rosenSheet?.rows;
    if (Array.isArray(rosenRows) && rosenRows.length > 1) {
      const hdrIdx = (rosenSheet.hasHeader && rosenSheet.headerIdx >= 0) ? rosenSheet.headerIdx : 0;
      let hdr = (rosenRows[hdrIdx] || []).map(c => String(c ?? ''));
      let body = rosenRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []))
        .filter(r => r.some(v => String(v).trim()));
      // Rosen-only: drop 特売 / 金額 if present.
      const dropIdx = hdr
        .map((h, i) => (/特売|金額/.test(String(h).replace(/\s+/g, '')) ? i : -1))
        .filter(i => i >= 0);
      if (dropIdx.length) {
        const keep = hdr.map((_, i) => i).filter(i => !dropIdx.includes(i));
        hdr = keep.map(i => hdr[i]);
        body = body.map(r => keep.map(i => r[i] ?? ''));
      }
      if (body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [hdr, ...body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: hdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
    return null;
  }

  // なのはな: drop 特価 and 入数 columns from display (Excel download keeps them).
  if (_isNanohanaClient(client)) {
    const nanaSheet = sheets.find(s => s && /なのはな.*OCR/i.test(String(s.name || '')));
    const nanaRows = nanaSheet && Array.isArray(nanaSheet.rows) ? nanaSheet.rows : null;
    const clientHdrs = Array.isArray(nanaSheet && nanaSheet.clientHeaders)
      ? nanaSheet.clientHeaders.map(c => String(c ?? ''))
      : [];
    if (clientHdrs.length && nanaRows && nanaRows.length) {
      const dropIdx = new Set(clientHdrs.map((h, i) => /特価|入数/.test(h) ? i : -1).filter(i => i >= 0));
      const keep = clientHdrs.map((_, i) => i).filter(i => !dropIdx.has(i));
      const hdr = keep.map(i => clientHdrs[i] ?? '');
      const body = nanaRows
        .map(r => keep.map(i => String((Array.isArray(r) ? r[i] : '') ?? '')))
        .filter(r => r.some(v => v.trim()));
      if (body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [hdr, ...body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: hdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
    return null;
  }

  // 千葉_群馬: clone OCR sheet as 産地|品目|規格|weekday dates (PDF layout).
  if (_isChibaGunmaWeeklyClient(client)) {
    const _cgHasDates = r => (r || []).filter(c => _isChibaGunmaDateHeader(c)).length >= 3;
    let cgSheet = sheets.find(s => s && /千葉[_・]?群馬.*OCR/i.test(String(s.name || '')));
    if (!cgSheet) {
      cgSheet = sheets.find(s => s && s.name !== 'Full Text' && Array.isArray(s.rows)
        && s.rows.slice(0, 8).some(_cgHasDates));
    }
    if (!cgSheet) {
      // Prefer a sheet that already looks like 産地/品目 rows (千葉/群馬 in col0).
      cgSheet = sheets.find(s => s && s.name !== 'Full Text' && Array.isArray(s.rows)
        && s.rows.some(r => /^(千葉|群馬)/.test(String((r || [])[0] || '').trim())));
    }
    const cgRows = cgSheet && Array.isArray(cgSheet.rows) ? cgSheet.rows : null;
    if (cgRows && cgRows.length > 1) {
      let hdrIdx = (cgSheet.hasHeader && cgSheet.headerIdx >= 0) ? cgSheet.headerIdx : 0;
      if (!(/千葉[_・]?群馬.*OCR/i.test(String(cgSheet.name || '')))) {
        for (let ri = 0; ri < Math.min(8, cgRows.length); ri++) {
          if (_cgHasDates(cgRows[ri])) { hdrIdx = ri; break; }
        }
      }
      let hdr = (cgRows[hdrIdx] || []).map(c => String(c ?? ''));
      // Force left labels; keep real weekday dates; drop "(日付列)" placeholder header text.
      const preferFixed = ['産地', '品目', '規格'];
      const firstDatePos = hdr.findIndex(h => _isChibaGunmaDateHeader(h));
      const fixedCount = firstDatePos > 0 ? Math.min(firstDatePos, preferFixed.length) : preferFixed.length;
      for (let ci = 0; ci < fixedCount; ci++) {
        if (!_isChibaGunmaDateHeader(hdr[ci]) && !/^総計$|^合計$/.test(String(hdr[ci] || '').trim())) {
          hdr[ci] = preferFixed[ci] || hdr[ci];
        }
      }
      // Ensure 産地/品目/規格 exist even when OCR header row was missing left labels.
      while (hdr.length < 3) hdr.push(preferFixed[hdr.length] || '');
      for (let ci = 0; ci < 3; ci++) {
        if (!_isChibaGunmaDateHeader(hdr[ci]) && !/^総計$|^合計$/.test(String(hdr[ci] || '').trim())) {
          hdr[ci] = preferFixed[ci];
        }
      }
      hdr = hdr.map(h => (/^\(?日付列\)?$/i.test(String(h).trim()) ? '' : h));
      const body = cgRows
        .filter((_, ri) => ri !== hdrIdx)
        .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []))
        .filter(r => r.some(v => String(v).trim()))
        .filter(r => !_chibaGunmaShouldSkipRow(r))
        .filter(r => !_cgHasDates(r));
      if (body.length) {
        return {
          name: (client.name_ja || client.code || '') + ' 発注書',
          rows: [hdr, ...body],
          hasHeader: true,
          headerIdx: 0,
          customHeaders: [],
          clientHeaders: hdr.slice(),
          clientHeadingId: client.id != null ? client.id : null,
        };
      }
    }
    // If no custom OCR sheet available, fall through to generic alignment below.
  }

  const rows = mainSheet.rows;
  const headerRowHint = Math.max(0, (parseInt(client.header_row, 10) || 1) - 1);

  const norm = s => String(s || '').replace(/[　\s]+/g, '').toLowerCase();

  const _headerCellScore = (cell, col) => {
    const cn = norm(cell); const colN = norm(col);
    if (!cn || !colN) return 0;
    if (cn === colN) return 1.0;
    if (cn.includes(colN) || colN.includes(cn)) {
      const shorter = Math.min(cn.length, colN.length);
      const longer = Math.max(cn.length, colN.length);
      // 産地 must not match 備考・今週の産地状況
      if (shorter <= 2 && cn !== colN && !cn.startsWith(colN) && !colN.startsWith(cn)
          && !cn.endsWith(colN) && !colN.endsWith(cn)) return 0;
      if (shorter / longer < 0.45) return 0.25;
      return 0.7;
    }
    const minLen = Math.min(cn.length, colN.length);
    if (minLen > 1) {
      let common = 0;
      for (let i = 0; i < minLen; i++) { if (cn[i] === colN[i]) common++; }
      return (common / Math.max(cn.length, colN.length)) * 0.5;
    }
    return 0;
  };

  const findHeaderRow = () => {
    let bestIdx = -1;
    let bestScore = 0;
    const scan = (start, end) => {
      for (let ri = start; ri < end; ri++) {
        let matches = 0;
        cols.forEach(col => {
          if (rows[ri].some(cell => _headerCellScore(cell, col) >= 0.45)) matches++;
        });
        const score = matches / cols.length;
        if (score > bestScore) { bestScore = score; bestIdx = ri; }
      }
    };
    scan(Math.max(0, headerRowHint - 2), Math.min(rows.length, headerRowHint + 10));
    if (bestScore < 0.3) scan(0, rows.length);
    return bestScore >= 0.3 ? bestIdx : -1;
  };

  const hdrIdx = findHeaderRow();
  if (hdrIdx < 0) return null;

  const hdrRow = rows[hdrIdx].map(c => String(c || ''));
  const colIndices = cols.map(clientCol => {
    let bestCi = -1; let bestScore = 0;
    hdrRow.forEach((cell, ci) => {
      const score = _headerCellScore(cell, clientCol);
      if (score > bestScore) { bestScore = score; bestCi = ci; }
    });
    return bestScore >= 0.45 ? bestCi : -1;
  });

  // Parse skip patterns: "pattern" (any col) or "col_name:pattern" (specific col)
  const skipRules = String(client.skip_patterns || '')
    .split(/[,\n]+/)
    .map(s => s.trim())
    .filter(Boolean)
    .map(s => {
      const ci = s.indexOf(':');
      if (ci > 0) {
        return { col: norm(s.slice(0, ci)), pattern: norm(s.slice(ci + 1)) };
      }
      return { col: null, pattern: norm(s) };
    })
    .filter(r => r.pattern);

  const colNormsMap = cols.map(norm);

  const shouldSkipRow = (outRow) => {
    if (!skipRules.length) return false;
    return skipRules.some(rule => {
      if (rule.col) {
        const ci = colNormsMap.indexOf(rule.col);
        if (ci < 0) return false;
        return norm(outRow[ci]).includes(rule.pattern);
      }
      return outRow.some(v => norm(v).includes(rule.pattern));
    });
  };

  // Fixed fields from the client template + date/変更 columns from the sheet.
  // Never keep template week dates AND append sheet week dates (that duplicated
  // columns, e.g. 10/12… then 11/9…). Prefer the sheet's own delivery week.
  const fixedCols = [];
  const fixedIndices = [];
  const _isCg = _isChibaGunmaWeeklyClient(client);
  cols.forEach((col, i) => {
    if (_isCg) {
      if (_isChibaGunmaDateHeader(col) || /^総計$|^合計$/.test(String(col).trim())) return;
    } else if (_isDateColumn(col) || _parseWeekdayHeadingToken(col)) {
      return;
    }
    fixedCols.push(col);
    fixedIndices.push(colIndices[i]);
  });
  const sourceDateIdx = [];
  hdrRow.forEach((cell, ci) => {
    if (_isCg ? _isChibaGunmaDateHeader(cell) : (_isDateColumn(cell) || _parseWeekdayHeadingToken(cell))) {
      sourceDateIdx.push(ci);
    }
  });
  let outHeader;
  let outIndices;
  if (sourceDateIdx.length) {
    if (_isCg) {
      // PDF order is positional: 産地 | 品目 | 規格 | dates (ignore wrong OCR labels).
      const firstDate = Math.min(...sourceDateIdx);
      const leftCount = Math.min(Math.max(firstDate, 3), 3);
      const left = ['産地', '品目', '規格'].slice(0, leftCount);
      while (left.length < 3) left.push(['産地', '品目', '規格'][left.length]);
      outHeader = left.concat(sourceDateIdx.map(ci => hdrRow[ci]));
      outIndices = [0, 1, 2].concat(sourceDateIdx);
    } else {
      outHeader = fixedCols.concat(sourceDateIdx.map(ci => hdrRow[ci]));
      outIndices = fixedIndices.concat(sourceDateIdx);
    }
  } else if (_isCg) {
    outHeader = ['産地', '品目', '規格'];
    outIndices = [0, 1, 2];
  } else {
    outHeader = cols.slice();
    outIndices = colIndices.slice();
  }

  const outRows = [outHeader];
  const clientBlob = `${client.code || ''} ${client.name_ja || ''} ${client.name_en || ''}`.toLowerCase();
  const isWald = /wald|ワルド|ワールドデリカ|worlddelica/.test(clientBlob);
  const dateCol = isWald ? colNormsMap.findIndex(c => c.includes('納品日') || c.includes('日付')) : -1;
  let carriedDate = '';

  // For columns like 発注日 that don't exist in the PDF, fill from OCR result.
  // Never leave 発注日 blank for グリーンワルド様 when letterhead date is known.
  const orderDate = _extractOrderDate(_xlsResult) || _extractOrderDate(typeof currentResult !== 'undefined' ? currentResult : null);
  const orderDateColIdx = outHeader.findIndex(h => String(h).includes('発注日'));

  for (let ri = hdrIdx + 1; ri < rows.length; ri++) {
    const outRow = outIndices.map(ci => ci >= 0 ? String(rows[ri][ci] || '') : '');
    if (outRow.every(v => !v.trim())) continue;

    // Fill 発注日 from OCR result when the column wasn't in the PDF / cell blank
    if (orderDate && orderDateColIdx >= 0 && !String(outRow[orderDateColIdx] || '').trim()) {
      outRow[orderDateColIdx] = orderDate;
    }

    if (isWald && dateCol >= 0) {
      const dateCell = String(outRow[dateCol] || '').trim();
      if (dateCell) carriedDate = dateCell;
      else if (carriedDate) outRow[dateCol] = carriedDate;
    }

    // ワルドデリカ: a product, quantity, or note is order data. A blank 数量
    // or a skip pattern must not drop it. Merged date bands with no product stay out.
    if (isWald) {
      const nameIdx = colNormsMap.findIndex(c => c.includes('商品名') || c.includes('品名'));
      const qtyIdx = colNormsMap.findIndex(c => c.includes('数量'));
      const noteIdx = colNormsMap.findIndex(c => c.includes('備考'));
      const name = nameIdx >= 0 ? String(outRow[nameIdx] || '').trim() : '';
      const qty = qtyIdx >= 0 ? String(outRow[qtyIdx] || '').trim() : '';
      const note = noteIdx >= 0 ? String(outRow[noteIdx] || '').trim() : '';
      if (!name && !qty && !note) continue;
    } else if (shouldSkipRow(outRow)) {
      continue;
    }

    // 千葉_群馬週間発注書: drop 箱休止 / 千葉経由 / 箱数 / ピノファーム note
    // and rows with no Mon–Sat qty.
    if (_isChibaGunmaWeeklyClient(client)) {
      if (_chibaGunmaShouldSkipRow(outRow)) continue;
      const dateIdxs = outHeader
        .map((h, i) => (_isDateColumn(h) || _parseWeekdayHeadingToken(h)) ? i : -1)
        .filter(i => i >= 0);
      if (dateIdxs.length >= 2) {
        const datesBlank = dateIdxs.every(ci => _chibaGunmaDateValueBlank(outRow[ci]));
        if (datesBlank) continue;
      }
    }

    outRows.push(outRow);
  }
  if (outRows.length <= 1) return null;

  return {
    name: (client.name_ja || client.code || '') + ' 発注書',
    rows: outRows,
    hasHeader: true,
    headerIdx: 0,
    customHeaders: [],
    clientHeaders: outHeader.slice(),
    clientHeadingId: client.id != null ? client.id : null,
  };
}

function _nanohanaNorm(s) {
  return String(s || '').normalize('NFKC').replace(/[\s\u3000]+/g, '');
}

function _nanohanaIsCpHeader(cell) {
  const n = _nanohanaNorm(cell).replace(/Ｃ/g, 'C').replace(/Ｐ/g, 'P').replace(/／/g, '/');
  return /^C\/P$/i.test(n);
}

function _nanohanaFormatDate(raw) {
  const s = String(raw || '').trim();
  if (!s || s === '納品日' || s === '下記の通り') return '';
  const wdHit = s.match(/[（(]([月火水木金土日])[）)]/);
  const m = s.replace(/年/g, '/').replace(/月/g, '/').replace(/日/g, '')
    .match(/(?:(\d{4})[/-])?(\d{1,2})\s*[/／]\s*(\d{1,2})/);
  if (!m) return s;
  const mo = parseInt(m[2], 10);
  const d = parseInt(m[3], 10);
  let wd = wdHit ? wdHit[1] : '';
  if (!wd && m[1]) {
    const dt = new Date(Number(m[1]), mo - 1, d);
    if (!Number.isNaN(dt.getTime())) wd = '月火水木金土日'[dt.getDay() === 0 ? 6 : dt.getDay() - 1];
  }
  return wd ? `${mo} / ${d} (${wd})` : `${mo} / ${d}`;
}

function _nanohanaDualHeaders(upper, lower) {
  const n = Math.max(upper.length, lower.length);
  const out = [];
  for (let i = 0; i < n; i++) {
    const u = String(upper[i] || '').trim();
    const lo = String(lower[i] || '').trim();
    out.push(u && lo && u !== lo ? `${u}\n${lo}` : (u || lo));
  }
  return out;
}

function _nanohanaNumStr(val) {
  const t = String(val || '').trim();
  return /^\d+\.0+$/.test(t) ? t.split('.')[0] : t;
}

function _nanohanaCpValue(cells) {
  const parts = (cells || []).map(c => _nanohanaNumStr(c)).filter(Boolean);
  if (!parts.length) return '';
  if (parts.length >= 2 && /^[／/]$/.test(parts[0]) && /^\d+(?:\.\d+)?$/.test(parts[1])) {
    return `/ ${parts[1]}`;
  }
  const joined = parts.join(' ');
  return /^[／/]$/.test(joined) ? '' : joined;
}

function _buildNanohanaExtractedSheet(sheets) {
  // Prefer backend OCR sheet when already extracted (2-row printed heading).
  const backend = (sheets || []).find(s => s && /なのはな\s*OCR/.test(String(s.name || '')));
  if (backend && Array.isArray(backend.rows) && backend.rows.length > 2
      && String(backend.rows[0]?.[0] || '').includes('注文') && backend.rows[1]?.[3] === '規格容量') {
    const upper = backend.rows[0].map(c => String(c || ''));
    const lower = backend.rows[1].map(c => String(c || ''));
    const dual = Array.isArray(backend.clientHeaders) && backend.clientHeaders.length
      ? backend.clientHeaders.map(c => String(c || ''))
      : _nanohanaDualHeaders(upper, lower);
    // Drop 特価 (col 1) and 入数 (col 5) for display
    const bDrop = new Set([1, 5]);
    const bKeep = upper.map((_, i) => i).filter(i => !bDrop.has(i));
    return {
      name: 'なのはな発注書',
      rows: backend.rows.map(r => bKeep.map(i => String((r || [])[i] ?? ''))),
      hasHeader: true,
      headerIdx: 1,
      customHeaders: [],
      clientHeaders: bKeep.map(i => dual[i] ?? ''),
      clientHeadingId: backend.clientHeadingId != null ? backend.clientHeadingId : null,
    };
  }

  const mainSheet = (sheets || []).find(s => s && s.name !== 'Full Text' && !/なのはな\s*OCR/.test(String(s.name || '')))
    || (sheets || [])[0];
  if (!mainSheet || !mainSheet.rows || mainSheet.rows.length < 3) return null;
  const rows = mainSheet.rows;

  let hdrIdx = -1;
  for (let i = 0; i < Math.min(rows.length, 40); i++) {
    const rStr = _nanohanaNorm((rows[i] || []).map(c => String(c || '')).join(''));
    if ((rStr.includes('注文No') || rStr.includes('注文№') || rStr.includes('注文番号')) && rStr.includes('商品名')) {
      hdrIdx = i; break;
    }
  }
  if (hdrIdx < 0) return null;

  const hdrRow = (rows[hdrIdx] || []).map(c => String(c || '').trim());
  const dateRow = hdrIdx > 0 ? (rows[hdrIdx - 1] || []).map(c => String(c || '').trim()) : [];

  const findCol = (...terms) => {
    for (let ci = 0; ci < hdrRow.length; ci++) {
      const n = _nanohanaNorm(hdrRow[ci]);
      if (terms.some(t => n.includes(_nanohanaNorm(t)))) return ci;
    }
    return -1;
  };
  const colOrderNo = findCol('注文No', '注文№', '注文No.');
  const colName = findCol('商品名');
  const colSpec = findCol('規格容量', '規格・容量');
  const colPrice = findCol('納入価格', '仕入価格');
  if (colOrderNo < 0 || colName < 0) return null;

  const pairs = [];
  for (let ci = 0; ci < hdrRow.length; ci++) {
    if (!_nanohanaIsCpHeader(hdrRow[ci])) continue;
    let qtyCi = -1;
    for (let nj = ci + 1; nj < Math.min(hdrRow.length, ci + 5); nj++) {
      if (_nanohanaNorm(hdrRow[nj]).includes('総数')) { qtyCi = nj; break; }
    }
    if (qtyCi < 0) continue;
    let dateLabel = '';
    for (let di = ci; di <= qtyCi; di++) {
      dateLabel = _nanohanaFormatDate(dateRow[di] || '');
      if (dateLabel) break;
    }
    if (!dateLabel && ci > 0) dateLabel = _nanohanaFormatDate(dateRow[ci - 1] || '');
    pairs.push({ cpCol: ci, qtyCol: qtyCi, dateLabel });
    ci = qtyCi;
  }

  const activePairs = pairs.filter(p => {
    if (!p.dateLabel) return false;
    for (let ri = hdrIdx + 1; ri < rows.length; ri++) {
      const row = (rows[ri] || []).map(c => String(c || '').trim());
      const cpVal = _nanohanaCpValue(row.slice(p.cpCol, p.qtyCol));
      const qtyVal = _nanohanaNumStr(row[p.qtyCol] || '');
      if (qtyVal || (cpVal && cpVal !== '/' && cpVal !== '／')) return true;
    }
    return false;
  });

  const upper = ['注文No.', '商品名', '納品日', ''];
  const lower = ['', '', '規格容量', '納入価格'];
  activePairs.forEach(p => {
    upper.push(p.dateLabel, '');
    lower.push('C／P', '総数');
  });

  const outRows = [lower];
  for (let ri = hdrIdx + 1; ri < rows.length; ri++) {
    const row = (rows[ri] || []).map(c => String(c || '').trim());
    const orderVal = (row[colOrderNo] || '').trim();
    if (!orderVal || !/^\d/.test(orderVal)) continue;
    const name = (row[colName] || '').trim();
    if (!name) continue;
    const outRow = [
      orderVal.replace(/\s+/g, ''),
      name,
      colSpec >= 0 ? (row[colSpec] || '') : '',
      _nanohanaNumStr(colPrice >= 0 ? (row[colPrice] || '') : ''),
    ];
    let anyQty = false;
    for (const p of activePairs) {
      const cpVal = _nanohanaCpValue(row.slice(p.cpCol, p.qtyCol));
      const qtyVal = _nanohanaNumStr(row[p.qtyCol] || '');
      if (qtyVal || (cpVal && cpVal !== '/' && cpVal !== '／')) anyQty = true;
      outRow.push(cpVal, qtyVal);
    }
    if (activePairs.length && !anyQty) continue;
    outRows.push(outRow);
  }

  if (outRows.length <= 1) return null;

  return {
    name: 'なのはな発注書',
    rows: outRows,
    hasHeader: true,
    headerIdx: 0,
    customHeaders: [],
    clientHeaders: _nanohanaDualHeaders(upper, lower),
    clientHeadingId: null,
  };
}

async function openOrderPreview(jobId, filename, opts = {}) {
  const modal       = document.getElementById('xlsModal');
  const titleEl     = document.getElementById('xlsTitle');
  const loading     = document.getElementById('xlsLoading');
  const gridWrap    = document.getElementById('xlsGridWrap');
  const sheetTabsEl = document.getElementById('xlsSheetTabs');
  if (!modal) return;

  // 発注一覧 previews: hide Client Heading Active / column chips / customize bar.
  _xlsHideClientHeadingBar = !!(opts && opts.fromOrderList);
  _setXlsClientHeadingBarVisible(!_xlsHideClientHeadingBar);

  titleEl.textContent = (filename || jobId);
  loading.textContent = 'Loading…';
  loading.classList.remove('hidden');
  gridWrap.classList.add('hidden');
  sheetTabsEl.innerHTML = '';
  document.getElementById('xlsCellRef').textContent = 'A1';
  document.getElementById('xlsCellVal').value = '';
  document.getElementById('xlsStatusBar').textContent = '';
  const clientSelectEl = document.getElementById('xlsClientSelect');
  const clientColsEl   = document.getElementById('xlsClientColsPreview');
  if (clientSelectEl) clientSelectEl.innerHTML = '<option value="">取引先を読み込み中…</option>';
  if (clientColsEl) clientColsEl.innerHTML = '';
  _xlsJobId = jobId;
  _xlsResult = null;
  _markXlsDirty(false);
  _setXlsHtmlMode(true);
  const delOrderBtn = document.getElementById('xlsDeleteOrderBtn');
  if (delOrderBtn) {
    delOrderBtn.disabled = false;
    delOrderBtn.onclick = async () => {
      const ok = await deleteOrderJob(_xlsJobId, filename || titleEl.textContent, delOrderBtn);
      if (ok) closeXlsModal();
    };
  }
  modal.classList.remove('hidden');

  let result = null;
  try {
    const [r] = await Promise.all([
      dbFetch('/api/ocr/result/' + encodeURIComponent(jobId)),
      _ensureXlsClientsLoaded(),
    ]);
    if (r && r.ok) result = await r.json();
  } catch {}
  if (!result && typeof currentJobId !== 'undefined' && jobId === currentJobId && currentResult) {
    result = currentResult;
  }

  if (!result) { loading.textContent = 'データを読み込めませんでした。'; return; }

  try {
  _xlsResult = result;
  _xlsSheets = _buildSheets(result);
  _xlsActiveSheet = 0;

  // 三徳: rewrite every data sheet in place (Sheet1/Table 1/発注書) so greetings,
  // 御中, stacked dates, and th/#/$+ never remain — even if clientHeadingId was set.
  {
    const sanClientEarly = (() => {
      const cid = result.client?.id;
      if (cid != null) {
        const byId = _xlsAllClients.find(c => String(c.id) === String(cid));
        if (byId) return byId;
      }
      const fromSel = clientSelectEl && clientSelectEl.value
        ? _xlsAllClients.find(c => String(c.id) === String(clientSelectEl.value))
        : null;
      if (fromSel && _isSantokuClient(fromSel)) return fromSel;
      return _xlsAllClients.find(c => _isSantokuClient(c)) || null;
    })();
    if (sanClientEarly && _isSantokuClient(sanClientEarly)) {
      _xlsSheets.forEach(sheet => {
        if (!sheet || sheet.name === 'Full Text') return;
        const hIdx = (sheet.hasHeader && sheet.headerIdx >= 0) ? sheet.headerIdx : 0;
        const hdr = Array.isArray(sheet.rows?.[hIdx]) ? sheet.rows[hIdx].map(c => String(c ?? '')) : [];
        const body = (sheet.rows || []).filter((_, ri) => ri !== hIdx)
          .map(r => (Array.isArray(r) ? r.map(c => String(c ?? '')) : []));
        const baseIso = sheet.headingBaseDate || _detectSheetInitialIsoDate(sheet) || result.client?.headingBaseDate || '';
        const norm = _normalizeSantokuOrderRows(hdr, body, baseIso);
        if (norm.header.length >= 4) {
          sheet.rows = [norm.header, ...norm.body];
          sheet.hasHeader = true;
          sheet.headerIdx = 0;
          sheet.clientHeaders = norm.header.slice();
          sheet.clientHeadingId = sanClientEarly.id != null ? sanClientEarly.id : sheet.clientHeadingId;
          if (baseIso) sheet.headingBaseDate = baseIso;
          if (/^Sheet1$/i.test(String(sheet.name || ''))) sheet.name = 'Table 1';
        }
      });
    }
  }

  // Populate Client Format dropdown & detect matched client
  if (clientSelectEl) {
    clientSelectEl.innerHTML = '<option value="">— Select Client —</option>' +
      _xlsAllClients.map(c => `<option value="${c.id}">${esc(c.name_ja)}${c.name_en ? ' / ' + esc(c.name_en) : ''}</option>`).join('');

    const jobMeta = Array.isArray(_orderAllJobs) ? _orderAllJobs.find(j => j.job_id === jobId) : null;
    let initialClientId = result.client?.id || jobMeta?.client_id || null;
    if (!initialClientId && _xlsSheets[0]?.clientHeadingId != null) {
      initialClientId = _xlsSheets[0].clientHeadingId;
    }
    if (!initialClientId && _xlsAllClients.length) {
      // Robust client matching using 検出キーワード (detection keywords), names, and codes
      const hayNorm = `${filename || ''} ${result.fused_text || ''} ${result.text || ''}`.toLowerCase();
      const hayStrip = hayNorm.replace(/\s+/g, '');
      let bestScore = 0;
      let bestMatch = null;
      _xlsAllClients.forEach(c => {
        let score = 0;
        const nameJa = (c.name_ja || '').toLowerCase();
        const code = (c.code || '').toLowerCase();
        if (nameJa && (hayNorm.includes(nameJa) || hayStrip.includes(nameJa.replace(/\s+/g, '')))) score += 100;
        if (code && hayNorm.includes(code)) score += 80;
        const kws = String(c.keywords || '').split(/[,、\n\r\t;]+/).map(s => s.trim().toLowerCase()).filter(Boolean);
        kws.forEach(kw => {
          const kwStrip = kw.replace(/\s+/g, '');
          if (hayNorm.includes(kw) || (kwStrip && hayStrip.includes(kwStrip))) {
            score += kwStrip.length >= 4 ? 25 : 8;
          }
        });
        if (score > bestScore) {
          bestScore = score;
          bestMatch = c;
        }
      });
      if (bestMatch && bestScore >= 8) initialClientId = bestMatch.id;
    }
    clientSelectEl.value = initialClientId ? String(initialClientId) : '';
    clientSelectEl.onchange = () => _updateXlsClientBarUI();
    // Auto-apply client heading for the detected client across all sheets
    if (initialClientId) {
      const detectedClient = _xlsAllClients.find(c => String(c.id) === String(initialClientId));
      if (detectedClient) {
        _xlsSheets.forEach(sheet => {
          if (!sheet || sheet.name === 'Full Text') return;
          if (_isSantokuClient(detectedClient)) {
            sheet.clientHeadingId = null;
            _applyClientHeadingToSheet(sheet, detectedClient);
            if (/^Sheet1$/i.test(String(sheet.name || ''))) sheet.name = 'Table 1';
          } else if (sheet.clientHeadingId == null) {
            _applyClientHeadingToSheet(sheet, detectedClient);
          }
        });
      }
    }
  }

  // Inject extracted sheet as first tab: なのはな uses special multi-date extraction; other clients use heading_columns config
  {
    const jobMeta2 = Array.isArray(_orderAllJobs) ? _orderAllJobs.find(j => j.job_id === jobId) : null;
    const detectedClientId2 = clientSelectEl ? clientSelectEl.value : '';
    const detectedClient2 = detectedClientId2
      ? _xlsAllClients.find(c => String(c.id) === String(detectedClientId2))
      : null;
    const isNanohana =
      _isNanohanaClient(detectedClient2) ||
      (jobMeta2?.client_name_ja || '').includes('なのはな') ||
      (result.fused_text || result.text || '').includes('なのはな');
    if (isNanohana) {
      const nanoSheet = _buildNanohanaExtractedSheet(_xlsSheets);
      if (nanoSheet) {
        if (detectedClient2 && detectedClient2.id != null) nanoSheet.clientHeadingId = detectedClient2.id;
        _xlsSheets.unshift(nanoSheet);
      }
    } else {
      const detectedClientId = clientSelectEl ? clientSelectEl.value : '';
      if (detectedClientId) {
        const detectedClient = _xlsAllClients.find(c => String(c.id) === String(detectedClientId));
        if (detectedClient && detectedClient.heading_columns) {
          const extractedSheet = _buildClientExtractedSheet(_xlsSheets, detectedClient);
          if (extractedSheet) _xlsSheets.unshift(extractedSheet);
        }
      }
    }
  }

  // Document View tab (default)
  const docTab = document.createElement('div');
  docTab.className = 'xls-sheet-tab xls-sheet-tab-doc';
  docTab.textContent = '文書プレビュー';
  docTab.addEventListener('click', () => {
    _xlsActiveSheet = -1;
    sheetTabsEl.querySelectorAll('.xls-sheet-tab').forEach(t => t.classList.remove('active'));
    docTab.classList.add('active');
    document.getElementById('xlsGridWrap').classList.add('hidden');
    document.getElementById('xlsDocWrap').classList.remove('hidden');
    document.querySelector('.xls-formulabar').classList.add('xls-formulabar-hidden');
    _setXlsClientHeadingBarVisible(false);
    _renderDocumentView(_xlsResult);
  });
  sheetTabsEl.appendChild(docTab);

  _xlsSheets.forEach((sheet, i) => {
    const tab = document.createElement('div');
    tab.className = 'xls-sheet-tab';
    tab.textContent = sheet.name;
    tab.addEventListener('click', () => {
      _xlsActiveSheet = i;
      sheetTabsEl.querySelectorAll('.xls-sheet-tab').forEach(t => t.classList.remove('active'));
      tab.classList.add('active');
      document.getElementById('xlsDocWrap').classList.add('hidden');
      document.getElementById('xlsGridWrap').classList.remove('hidden');
      document.querySelector('.xls-formulabar').classList.remove('xls-formulabar-hidden');
      _setXlsClientHeadingBarVisible(true);
      _renderXlsGrid(_xlsSheets[i]);
      _updateXlsClientBarUI();
    });
    sheetTabsEl.appendChild(tab);
  });

  // Wire Heading Base Date picker (auto-updates weekday headings on date input)
  const baseDateEl = document.getElementById('xlsHeadingBaseDate');
  if (baseDateEl) {
    const handleBaseDateChange = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet) return;
      const val = (baseDateEl.value || '').trim();
      if (val && !/^\d{4}-\d{2}-\d{2}$/.test(val)) return;
      _applyHeadingBaseDateToSheet(sheet, val || null);
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      _updateXlsClientBarUI();
    };
    baseDateEl.oninput = handleBaseDateChange;
    baseDateEl.onchange = handleBaseDateChange;
  }

  // Wire Client Heading Format bar actions
  const applyClientBtn = document.getElementById('xlsApplyClientHeadingBtn');
  if (applyClientBtn) {
    applyClientBtn.onclick = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      const client = _getXlsSelectedClient();
      if (!client) { showToast('Please select a client first', true); return; }
      if (sheet.clientHeadingId != null && String(sheet.clientHeadingId) === String(client.id)) {
        sheet.clientHeaders = [];
        sheet.clientHeadingId = null;
        _markXlsDirty(true);
        _renderXlsGrid(sheet);
        _updateXlsClientBarUI();
        showToast('Reverted to sheet row heading');
        return;
      }
      if (_applyClientHeadingToSheet(sheet, client)) {
        const cols = _parseClientHeadingCols(client);
        showToast(`Applied ${client.name_ja} heading format (${cols.length} cols)`);
      }
    };
  }

  const saveToClientBtn = document.getElementById('xlsSaveToClientHeadingBtn');
  if (saveToClientBtn) {
    saveToClientBtn.onclick = async () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      const client = _getXlsSelectedClient();
      if (!client) { showToast('Please select a client first', true); return; }
      if (!sheet) return;

      const maxCols = Math.max(
        1,
        ...(sheet.rows || []).map(r => r.length),
        (sheet.customHeaders || []).length,
        (sheet.clientHeaders || []).length
      );
      const resolvedCols = Array.from({ length: maxCols }, (_, ci) => _resolveSheetColHeading(sheet, ci).trim());
      while (resolvedCols.length && !resolvedCols[resolvedCols.length - 1]) resolvedCols.pop();
      const nonEmptyCols = resolvedCols.filter(Boolean);
      if (!nonEmptyCols.length) {
        showToast('No column headings found in current sheet', true);
        return;
      }
      const headerRowNum = (sheet.hasHeader && sheet.headerIdx >= 0) ? (sheet.headerIdx + 1) : (client.header_row || 1);
      saveToClientBtn.disabled = true;
      saveToClientBtn.textContent = 'Saving…';
      try {
        const r = await dbFetch(`/api/db/clients/${client.id}/heading-format`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            header_row: headerRowNum,
            heading_columns: nonEmptyCols.join(', '),
          }),
        });
        if (!r || !r.ok) {
          const err = r ? await r.json().catch(() => ({})) : {};
          throw new Error(err.detail || 'Save failed');
        }
        await _ensureXlsClientsLoaded(true);
        _updateXlsClientBarUI();
        _syncHeaderSelect(sheet);
        if (typeof reloadClientsSheet === 'function' && _clientsViewLoaded) await reloadClientsSheet();
        if (typeof reloadProductSheet === 'function' && _productsLoaded) await reloadProductSheet();
        showToast(`Saved Row ${headerRowNum} headings (${nonEmptyCols.length} cols) to ${client.name_ja}`);
      } catch (e) {
        showToast('Failed to save to client: ' + e.message, true);
      } finally {
        saveToClientBtn.disabled = false;
        saveToClientBtn.textContent = '📌 Save Header to Client';
      }
    };
  }

  const editClientBtn = document.getElementById('xlsEditClientHeadingBtn');
  if (editClientBtn) {
    editClientBtn.onclick = () => {
      const client = _getXlsSelectedClient();
      if (!client) { showToast('Please select a client first', true); return; }
      openClientHeadingModal(client);
    };
  }

  // Wire header controls
  const headerSelect = document.getElementById('xlsHeaderSelect');
  if (headerSelect) {
    headerSelect.onchange = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet) return;
      const rawVal = headerSelect.value;
      if (rawVal && rawVal.startsWith('client:')) {
        const cid = rawVal.slice(7);
        const client = _xlsAllClients.find(c => String(c.id) === cid);
        if (client) {
          if (clientSelectEl) clientSelectEl.value = String(client.id);
          if (_applyClientHeadingToSheet(sheet, client)) {
            showToast(`Applied ${client.name_ja} heading format`);
          }
        }
        return;
      }
      const val = parseInt(rawVal, 10);
      sheet.clientHeaders = [];
      sheet.clientHeadingId = null;
      if (val >= 0) {
        sheet.hasHeader = true;
        sheet.headerIdx = val;
        showToast(`Row ${val + 1} set as table heading`);
      } else {
        sheet.hasHeader = false;
        sheet.headerIdx = -1;
        showToast('Headers reset to default (A, B, C...)');
      }
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      _updateXlsClientBarUI();
    };
  }

  const setHeaderBtn = document.getElementById('xlsSetHeaderBtn');
  if (setHeaderBtn) {
    setHeaderBtn.textContent = '📌 Set as Header';
    setHeaderBtn.onclick = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet) return;
      const match = (document.getElementById('xlsCellRef').textContent || '').match(/\d+/);
      const rowNum = match ? parseInt(match[0], 10) - 1 : 0;
      if (rowNum >= 0 && rowNum < (sheet.rows || []).length) {
        sheet.clientHeaders = [];
        sheet.clientHeadingId = null;
        sheet.hasHeader = true;
        sheet.headerIdx = rowNum;
        _markXlsDirty(true);
        _renderXlsGrid(sheet);
        _updateXlsClientBarUI();
        showToast(`Row ${rowNum + 1} set as table heading`);
      }
    };
  }

  const resetHeaderBtn = document.getElementById('xlsResetHeaderBtn');
  if (resetHeaderBtn) {
    resetHeaderBtn.onclick = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet) return;
      sheet.hasHeader = false;
      sheet.headerIdx = -1;
      sheet.customHeaders = [];
      sheet.clientHeaders = [];
      sheet.clientHeadingId = null;
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      _updateXlsClientBarUI();
      showToast('Headers reset to default (A, B, C...)');
    };
  }

  const addRowBtn = document.getElementById('xlsAddRowBtn');
  if (addRowBtn) {
    addRowBtn.onclick = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet) return;
      const maxCols = Math.max(1, ...(sheet.rows || []).map(r => r.length), (sheet.customHeaders || []).length, (sheet.clientHeaders || []).length);
      sheet.rows = sheet.rows || [];
      sheet.rows.push(Array(maxCols).fill(''));
      sheet._selRow = sheet.rows.length - 1;
      sheet._selCol = 0;
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      showToast('Added new row');
    };
  }

  const addColBtn = document.getElementById('xlsAddColBtn');
  if (addColBtn) {
    addColBtn.onclick = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet) return;
      sheet.rows = sheet.rows || [[]];
      const maxCols = Math.max(1, ...sheet.rows.map(r => r.length), (sheet.customHeaders || []).length, (sheet.clientHeaders || []).length);
      sheet.rows.forEach(r => { while (r.length <= maxCols) r.push(''); });
      sheet._selCol = maxCols;
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      showToast('Added column ' + _colLetter(maxCols));
    };
  }

  const delRowBtn = document.getElementById('xlsDelRowBtn');
  if (delRowBtn) {
    delRowBtn.onclick = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet || !Array.isArray(sheet.rows) || !sheet.rows.length) return;
      const ri = sheet._selRow != null ? sheet._selRow : 0;
      if (ri < 0 || ri >= sheet.rows.length) return;
      if (sheet.rows.length <= 1) {
        sheet.rows[0] = sheet.rows[0].map(() => '');
        sheet.hasHeader = false;
        sheet.headerIdx = -1;
        sheet._selRow = 0;
        _markXlsDirty(true);
        _renderXlsGrid(sheet);
        _updateXlsClientBarUI();
        showToast('行 1 の内容をクリアしました');
        return;
      }
      sheet.rows.splice(ri, 1);
      if (sheet.hasHeader && sheet.headerIdx >= 0) {
        if (sheet.headerIdx === ri) {
          sheet.hasHeader = false;
          sheet.headerIdx = -1;
        } else if (sheet.headerIdx > ri) {
          sheet.headerIdx -= 1;
        }
      }
      sheet._selRow = Math.min(ri, sheet.rows.length - 1);
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      _updateXlsClientBarUI();
      showToast(`行 ${ri + 1} を削除しました`);
    };
  }

  const delColBtn = document.getElementById('xlsDelColBtn');
  if (delColBtn) {
    delColBtn.onclick = () => {
      const sheet = _xlsSheets[_xlsActiveSheet];
      if (!sheet || !Array.isArray(sheet.rows) || !sheet.rows.length) return;
      const maxCols = Math.max(1, ...sheet.rows.map(r => r.length), (sheet.customHeaders || []).length, (sheet.clientHeaders || []).length);
      const ci = sheet._selCol != null ? sheet._selCol : 0;
      if (ci < 0 || ci >= maxCols) return;
      const colName = _colLetter(ci);
      if (maxCols <= 1) {
        sheet.rows.forEach(r => { if (r.length > 0) r[0] = ''; });
        if (Array.isArray(sheet.customHeaders) && sheet.customHeaders.length > 0) sheet.customHeaders[0] = '';
        if (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) sheet.clientHeaders[0] = '';
        sheet._selCol = 0;
        _markXlsDirty(true);
        _renderXlsGrid(sheet);
        _updateXlsClientBarUI();
        showToast(`列 ${colName} の内容をクリアしました`);
        return;
      }
      sheet.rows.forEach(r => { if (ci < r.length) r.splice(ci, 1); });
      if (Array.isArray(sheet.customHeaders) && ci < sheet.customHeaders.length) {
        sheet.customHeaders.splice(ci, 1);
      }
      if (Array.isArray(sheet.clientHeaders) && ci < sheet.clientHeaders.length) {
        sheet.clientHeaders.splice(ci, 1);
      }
      sheet._selCol = Math.min(ci, maxCols - 2);
      _markXlsDirty(true);
      _renderXlsGrid(sheet);
      _updateXlsClientBarUI();
      showToast(`列 ${colName} を削除しました`);
    };
  }

  const saveXlsBtn = document.getElementById('xlsSaveBtn');
  if (saveXlsBtn) {
    // Allow saving current grid into order_items_<client> even before edits.
    saveXlsBtn.disabled = false;
    saveXlsBtn.title = '取引先フォーマットに対応する order_items_<code> へ明細を保存';
    saveXlsBtn.onclick = async () => {
      if (!_xlsJobId || !_xlsResult) return;
      const selClient = _getXlsSelectedClient();
      if (!selClient) {
        showToast('先に「取引先フォーマット」を選択してください', true);
        return;
      }
      saveXlsBtn.disabled = true;
      saveXlsBtn.textContent = '保存中…';
      try {
        const cleanSheets = _xlsSheets.map(s => ({
          name: s.name,
          rows: s.rows,
          hasHeader: !!s.hasHeader,
          headerIdx: s.headerIdx != null ? s.headerIdx : -1,
          customHeaders: Array.isArray(s.customHeaders) ? s.customHeaders : [],
          clientHeaders: Array.isArray(s.clientHeaders) ? s.clientHeaders : [],
          clientHeadingId: s.clientHeadingId != null ? s.clientHeadingId : null,
          headingBaseDate: s.headingBaseDate || null,
        }));
        _xlsResult.custom_sheets = cleanSheets;

        const fullTextSheet = cleanSheets.find(s => s.name === 'Full Text');
        if (fullTextSheet && Array.isArray(fullTextSheet.rows)) {
          _xlsResult.fused_text = fullTextSheet.rows.map(r => r.join('\t')).join('\n');
        }

        const tableSheets = cleanSheets.filter(s => s.name !== 'Full Text');
        if (tableSheets.length > 0 && Array.isArray(_xlsResult.tables) && _xlsResult.tables.length > 0) {
          _xlsResult.tables = tableSheets.map((s, idx) => {
            const existing = _xlsResult.tables[idx] || {};
            const rows = s.rows || [];
            const cols = rows.length ? Math.max(...rows.map(r => r.length)) : 0;
            return {
              ...existing,
              caption: existing.caption || s.name,
              data: rows,
              shape: [rows.length, cols],
            };
          });
        }

        _xlsResult.client = {
          id: selClient.id,
          code: selClient.code,
          name_ja: selClient.name_ja,
          name_en: selClient.name_en,
          header_row: selClient.header_row || 1,
          heading_columns: selClient.heading_columns || '',
        };

        // Build product-line dicts from the visible sheet → order_items_<code>
        const saveSheet = _pickSheetForOrderItemsSave();
        const itemRows = _buildOrderItemRowsFromSheet(saveSheet);
        _xlsResult.paddle_extracted_rows = itemRows;
        // Keep client-specific keys in sync so extract_order_item_rows prefers fresh grid data.
        const code = String(selClient.code || '').toLowerCase();
        if (code === 'haibukiya') _xlsResult.haibukiya_extracted_rows = itemRows;
        else if (code === 'greenwald') _xlsResult.greenwald_extracted_rows = itemRows;
        else if (code === 'santoku') _xlsResult.santoku_extracted_rows = itemRows;
        else if (code === 'worlddelica') _xlsResult.wald_extracted_rows = itemRows;
        else if (code === 'rosen') _xlsResult.rosen_extracted_rows = itemRows;
        else if (code === 'fusui_project') _xlsResult.fusui_extracted_rows = itemRows;
        else if (code === 'joso') _xlsResult.joso_extracted_rows = itemRows;
        else if (code === 'chiba_auto') _xlsResult.chiba_auto_extracted_rows = itemRows;
        else if (code === 'nanohana') _xlsResult.nanohana_extracted_rows = itemRows;

        const r = await dbFetch('/api/ocr/result/' + encodeURIComponent(_xlsJobId), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ result: _xlsResult, sync_order_items: true }),
        });
        if (!r || !r.ok) {
          const err = r ? await r.json().catch(() => ({})) : {};
          throw new Error(err.detail || 'Failed to save changes');
        }
        const body = await r.json().catch(() => ({}));
        if (typeof currentJobId !== 'undefined' && currentJobId === _xlsJobId && currentResult) {
          currentResult = _xlsResult;
          const resCard = document.getElementById('resultsCard');
          if (resCard && !resCard.classList.contains('hidden') && typeof renderResults === 'function') {
            renderResults(currentResult);
          }
        }
        _markXlsDirty(false);
        saveXlsBtn.disabled = false;
        saveXlsBtn.textContent = '💾 保存';
        const tableName = body.order_items_table || (`order_items_${selClient.code}`);
        const n = body.order_items_saved != null ? body.order_items_saved : itemRows.length;
        showToast(`${selClient.name_ja} → ${tableName} に ${n} 行保存しました`);
      } catch (e) {
        saveXlsBtn.disabled = false;
        saveXlsBtn.textContent = '💾 保存';
        showToast('保存に失敗しました: ' + e.message, true);
      }
    };
  }

  loading.classList.add('hidden');
  if (_xlsSheets.length > 0) {
    // Prefer 発注書 for most clients; 三徳 defaults to Table 1.
    let defaultIdx = 0;
    const _xlsClient = (typeof _getXlsSelectedClient === 'function' && _getXlsSelectedClient())
      || (clientSelectEl && clientSelectEl.value
        ? _xlsAllClients.find(c => String(c.id) === String(clientSelectEl.value))
        : null);
    if (_xlsClient && _isSantokuClient(_xlsClient)) {
      _xlsSheets.forEach(s => {
        if (s && /^Sheet1$/i.test(String(s.name || ''))) s.name = 'Table 1';
      });
      const dataTabs = Array.from(sheetTabsEl.querySelectorAll('.xls-sheet-tab:not(.xls-sheet-tab-doc)'));
      dataTabs.forEach((tab, i) => { if (_xlsSheets[i]) tab.textContent = _xlsSheets[i].name; });
      const t1 = _xlsSheets.findIndex(s => /^Table\s*1$/i.test(String(s?.name || '').trim()));
      if (t1 >= 0) defaultIdx = t1;
      else {
        const nonOrder = _xlsSheets.findIndex(s =>
          s && s.name !== 'Full Text' && !/発注書|発注リスト/.test(String(s.name || ''))
        );
        if (nonOrder >= 0) defaultIdx = nonOrder;
      }
    } else {
      const _orderIdx = _xlsSheets.findIndex(s => s && /発注書|発注リスト/.test(String(s.name || '')));
      defaultIdx = _orderIdx >= 0 ? _orderIdx : 0;
    }
    _xlsActiveSheet = defaultIdx;
    document.getElementById('xlsDocWrap').classList.add('hidden');
    document.getElementById('xlsGridWrap').classList.remove('hidden');
    const _fbar = document.querySelector('.xls-formulabar');
    if (_fbar) _fbar.classList.remove('xls-formulabar-hidden');
    _setXlsClientHeadingBarVisible(true);
    const _allSheetTabs = Array.from(sheetTabsEl.querySelectorAll('.xls-sheet-tab:not(.xls-sheet-tab-doc)'));
    _allSheetTabs.forEach(t => t.classList.remove('active'));
    const _targetTab = _allSheetTabs[_xlsActiveSheet] || _allSheetTabs[0];
    if (_targetTab) _targetTab.classList.add('active');
    _renderXlsGrid(_xlsSheets[_xlsActiveSheet]);
    _updateXlsClientBarUI();
  } else {
    _xlsActiveSheet = -1;
    document.getElementById('xlsDocWrap').classList.remove('hidden');
    const _fbar = document.querySelector('.xls-formulabar');
    if (_fbar) _fbar.classList.add('xls-formulabar-hidden');
    _setXlsClientHeadingBarVisible(false);
    docTab.classList.add('active');
    _renderDocumentView(_xlsResult);
  }

  } catch(err) {
    loading.classList.remove('hidden');
    loading.textContent = 'エラー: ' + (err && err.message ? err.message : String(err));
    console.error('[openOrderPreview]', err);
    return;
  }

  document.getElementById('xlsCsvBtn').onclick = () => {
    const sheet = _xlsSheets[_xlsActiveSheet];
    if (!sheet || !sheet.rows) return;

    let exportRows = [];
    if (Array.isArray(sheet.clientHeaders) && sheet.clientHeaders.length > 0) {
      const maxCols = Math.max(1, ...sheet.rows.map(r => r.length), sheet.clientHeaders.length);
      const hdrRow = Array.from({ length: maxCols }, (_, ci) => sheet.clientHeaders[ci] ?? '');
      exportRows.push(hdrRow);
      const startRow = (sheet.hasHeader && sheet.headerIdx >= 0 && sheet.headerIdx < sheet.rows.length) ? sheet.headerIdx + 1 : 0;
      for (let d = startRow; d < sheet.rows.length; d++) {
        exportRows.push(sheet.rows[d]);
      }
    } else if (sheet.hasHeader && sheet.headerIdx >= 0 && sheet.headerIdx < sheet.rows.length) {
      for (let m = 0; m < sheet.headerIdx; m++) {
        const line = sheet.rows[m].filter(c => c != null && String(c).trim()).join(' | ');
        if (line) exportRows.push(['# ' + line]);
      }
      exportRows.push(sheet.rows[sheet.headerIdx]);
      for (let d = sheet.headerIdx + 1; d < sheet.rows.length; d++) {
        exportRows.push(sheet.rows[d]);
      }
    } else {
      if (sheet.customHeaders && sheet.customHeaders.some(h => h != null && String(h).trim())) {
        const maxCols = Math.max(1, ...sheet.rows.map(r => r.length), sheet.customHeaders.length);
        const hdrRow = Array.from({ length: maxCols }, (_, ci) => sheet.customHeaders[ci] ?? _colLetter(ci));
        exportRows.push(hdrRow);
      }
      exportRows.push(...sheet.rows);
    }

    const csv = exportRows.map(r => r.map(c => '"' + String(c == null ? '' : c).replace(/"/g, '""') + '"').join(',')).join('\r\n');
    const blob = new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8' });
    const url  = URL.createObjectURL(blob);
    const a    = Object.assign(document.createElement('a'), { href: url, download: (filename || 'table') + '_' + sheet.name.replace(/\s+/g, '_') + '.csv' });
    document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
    showToast('Downloaded ' + sheet.name + ' as CSV');
  };
}

function closeXlsModal() {
  const modal = document.getElementById('xlsModal');
  modal?.classList.add('hidden');
  modal?.classList.remove('xls-from-order-list');
  _xlsHideClientHeadingBar = false;
  const bar = document.getElementById('xlsClientHeadingBar');
  if (bar) {
    bar.classList.remove('xls-client-bar-hidden');
    bar.style.display = '';
  }
}
document.getElementById('xlsClose')?.addEventListener('click', closeXlsModal);
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const chModal = document.getElementById('clientHeadingModalBackdrop');
    if (chModal && !chModal.classList.contains('hidden')) {
      closeClientHeadingModal();
      return;
    }
    const active = document.activeElement;
    if (active && (active.classList.contains('xls-cell-input') || active.classList.contains('xls-th-input') || active.id === 'xlsCellVal')) {
      return;
    }
    closeXlsModal();
  }
});

document.getElementById('orderPreviewClose')?.addEventListener('click', () => {
  document.getElementById('orderPreview')?.classList.add('hidden');
});

let selectedFile   = null;
let selectedEngine = "all";
let currentResult  = null;
let currentJobId   = null;
let gpuAvailable   = false;  // updated from /api/health on load

function _normClientMatchText(s) {
  return String(s || '').normalize('NFKC').toLowerCase();
}

function _stripClientMatchSpaces(s) {
  return _normClientMatchText(s).replace(/[\s_\-]+/g, '');
}

function _clientKeywordMatches(normHay, normKw) {
  if (!normHay || !normKw) return false;
  if (/^[a-z0-9 _-]+$/.test(normKw)) {
    const escaped = normKw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp(`(?<![a-z0-9])${escaped}(?![a-z0-9])`).test(normHay);
  }
  return normHay.includes(normKw);
}

function _detectClientFromFilenameClientSide(filename, clients) {
  if (!filename || !Array.isArray(clients) || !clients.length) return null;
  const fnNorm = _normClientMatchText(filename);
  const fnStrip = _stripClientMatchSpaces(filename);
  if (!fnStrip) return null;

  let bestScore = 0;
  let bestClient = null;
  for (const c of clients) {
    let score = 0;
    for (const rawTok of [c.name_ja, c.name_en, c.code]) {
      if (!rawTok) continue;
      const ntok = _normClientMatchText(rawTok);
      const stok = _stripClientMatchSpaces(rawTok);
      if (stok && (fnStrip.includes(stok) || _clientKeywordMatches(fnNorm, ntok))) {
        score += 150 + stok.length * 5;
      }
    }
    const kws = String(c.keywords || '').split(/[,、\n\r\t;]+/).map(s => s.trim()).filter(Boolean);
    for (const kw of kws) {
      const nkw = _normClientMatchText(kw);
      const skw = _stripClientMatchSpaces(kw);
      if (skw && (fnStrip.includes(skw) || _clientKeywordMatches(fnNorm, nkw))) {
        score += 50 + skw.length * 2;
      }
    }
    if (score > bestScore) {
      bestScore = score;
      bestClient = c;
    }
  }
  return bestScore >= 8 ? bestClient : null;
}

function populateHomeClientSelects(clients) {
  const list = Array.isArray(clients) ? clients : [];
  const upSel = document.getElementById('uploadClientSelect');
  if (upSel) {
    const prev = upSel.value;
    upSel.innerHTML =
      '<option value="" disabled>— 取引先を選択（必須） —</option>' +
      list.map(c => `<option value="${esc(c.id)}">${esc(c.name_ja)}${c.name_en ? ' / ' + esc(c.name_en) : ''} (${esc(c.code)})</option>`).join('');
    if (prev && list.some(c => String(c.id) === String(prev))) {
      upSel.value = prev;
    } else {
      upSel.selectedIndex = 0;
    }
  }
  const resSel = document.getElementById('resultsClientSelect');
  if (resSel) {
    const prev = resSel.value;
    resSel.innerHTML =
      '<option value="">— 取引先未指定 (標準抽出) —</option>' +
      list.map(c => `<option value="${esc(c.id)}">${esc(c.name_ja)}${c.name_en ? ' / ' + esc(c.name_en) : ''}</option>`).join('');
    if (prev && list.some(c => String(c.id) === String(prev))) resSel.value = prev;
  }
}

function getEffectiveUploadClient() {
  const upSel = document.getElementById('uploadClientSelect');
  const cid = upSel?.value ? String(upSel.value) : '';
  if (cid) {
    const found = _xlsAllClients.find(c => String(c.id) === cid) || null;
    return found ? { mode: 'manual', client: found } : null;
  }
  if (selectedFile && _xlsAllClients.length) {
    const auto = _detectClientFromFilenameClientSide(selectedFile.name, _xlsAllClients);
    if (auto) return { mode: 'auto', client: auto };
  }
  return null;
}

function updateUploadClientPreview() {
  const preview = document.getElementById('uploadClientPreview');
  const modeBadge = document.getElementById('uploadClientModeBadge');
  const nameEl = document.getElementById('uploadClientName');
  const rowBadge = document.getElementById('uploadClientRowBadge');
  const colsEl = document.getElementById('uploadClientCols');
  if (!preview) return;

  const info = getEffectiveUploadClient();
  if (!info) {
    preview.classList.add('hidden');
    return;
  }
  const { mode } = info;
  preview.classList.remove('hidden');

  if (mode === 'today_fmt') {
    if (modeBadge) {
      modeBadge.classList.toggle('mode-manual', true);
      modeBadge.classList.toggle('mode-auto', false);
      modeBadge.textContent = '📋 発注書フォーマット指定';
    }
    if (nameEl) nameEl.textContent = info.label;
    if (rowBadge) rowBadge.textContent = `${info.cfg.cols} 列`;
    if (colsEl) colsEl.textContent = info.cfg.downloadName.replace(/\.xlsx?$/i, '');
    return;
  }

  if (!info.client) { preview.classList.add('hidden'); return; }
  const { client } = info;
  if (modeBadge) {
    modeBadge.classList.toggle('mode-manual', mode === 'manual');
    modeBadge.classList.toggle('mode-auto', mode === 'auto');
    modeBadge.textContent = mode === 'manual' ? '🎯 指定取引先' : '✨ ファイル名から自動判別';
  }
  if (nameEl) {
    nameEl.textContent = `${client.name_ja}${client.name_en ? ' / ' + client.name_en : ''} (${client.code})`;
  }
  if (rowBadge) {
    rowBadge.textContent = `見出し: ${client.header_row || 1}行目`;
  }
  if (colsEl) {
    colsEl.innerHTML = buildClientHeadingColsHtml(client.heading_columns, 16, 'schema');
  }
}

async function loadHomeUploadClients(force = false) {
  const clients = await _ensureXlsClientsLoaded(force);
  populateHomeClientSelects(clients);
  updateUploadClientPreview();
  return clients;
}

function _clearUploadClientRequiredError() {
  document.getElementById('uploadClientSelect')?.classList.remove('is-invalid');
  document.getElementById('uploadClientSection')?.classList.remove('is-missing');
}

/** Returns selected client id, or null after toast + highlight when missing (required). */
function _requireUploadClientId() {
  const upSel = document.getElementById('uploadClientSelect');
  const section = document.getElementById('uploadClientSection');
  const raw = String(upSel?.value || '').trim();
  const ok = !!raw;
  if (!ok) {
    upSel?.classList.add('is-invalid');
    section?.classList.add('is-missing');
    upSel?.focus();
    showToast('取引先 (Client) を選択してください（必須）', true);
    return null;
  }
  _clearUploadClientRequiredError();
  return raw;
}

document.getElementById('uploadClientSelect')?.addEventListener('change', () => {
  _clearUploadClientRequiredError();
  updateUploadClientPreview();
});
document.getElementById('uploadClientHeadingBtn')?.addEventListener('click', () => {
  const info = getEffectiveUploadClient();
  if (!info) {
    showToast('見出しを設定する取引先をプルダウンから選択してください', true);
    return;
  }
  if (info.mode === 'today_fmt') {
    showToast('本日の発注書フォーマットには見出し設定はありません。取引先マスタから選択してください。', true);
    return;
  }
  if (!info.client) {
    showToast('見出しを設定する取引先をプルダウンから選択してください', true);
    return;
  }
  openClientHeadingModal(info.client);
});
document.getElementById('uploadAddClientBtn')?.addEventListener('click', () => openClientModal(null));
loadHomeUploadClients(false);

// Engine selector — seamlessly supports CPU mode (e.g. AWS EC2 CPU) and CUDA GPU
document.querySelectorAll(".toggle").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".toggle").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    selectedEngine = btn.dataset.engine;
  });
});

// Update DeepSeek indicator based on hardware health check (GPU vs CPU mode)
(async function checkGpu() {
  try {
    const r = await fetch(`${API_BASE}/api/health`);
    const j = await r.json();
    gpuAvailable = !!j.gpu_available;
  } catch { gpuAvailable = false; }
  const dsBtn = document.querySelector('.toggle[data-engine="deepseek"]');
  if (dsBtn) {
    if (gpuAvailable) {
      dsBtn.title = "DeepSeek-OCR (CUDA GPU 加速)";
    } else {
      dsBtn.title = "DeepSeek-OCR (CPU モード・自動レイアウト抽出)";
      if (!dsBtn.querySelector(".gpu-badge")) {
        const badge = document.createElement("span");
        badge.className = "gpu-badge";
        badge.textContent = " CPU";
        dsBtn.appendChild(badge);
      }
    }
  }
})();

/** Activate a results tab by data-tab id (e.g. "tables"). */
function _activateResultTab(tabId) {
  const target = String(tabId || "tables");
  document.querySelectorAll(".tab").forEach(t => {
    const on = t.dataset.tab === target && !t.classList.contains("hidden");
    t.classList.toggle("active", on);
    t.setAttribute("aria-selected", String(on));
  });
  document.querySelectorAll(".tab-panel").forEach(p => p.classList.add("hidden"));
  const panel = document.getElementById("tab-" + target);
  if (panel) panel.classList.remove("hidden");
}

// Tab switching
document.querySelectorAll(".tab").forEach(tab => {
  tab.addEventListener("click", () => {
    _activateResultTab(tab.dataset.tab);
  });
});

// Drop zone
const dz = document.getElementById("dropZone");
dz.addEventListener("dragover",  e => { e.preventDefault(); dz.classList.add("drag-over"); });
dz.addEventListener("dragleave", ()  => dz.classList.remove("drag-over"));
dz.addEventListener("drop",      e  => { e.preventDefault(); dz.classList.remove("drag-over"); pickFile(e.dataTransfer.files[0]); });
dz.addEventListener("keydown",   e  => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); document.getElementById("fileInput").click(); } });
document.getElementById("fileInput").addEventListener("change", e => pickFile(e.target.files[0]));

function pickFile(file) {
  if (!file) return;
  selectedFile = file;
  document.getElementById("processBtn").disabled = false;

  // Auto-select matching client from filename (still required — must land on a real id)
  const upSel = document.getElementById('uploadClientSelect');
  if (upSel && _xlsAllClients.length) {
    const autoClient = _detectClientFromFilenameClientSide(file.name, _xlsAllClients);
    if (autoClient) {
      upSel.value = String(autoClient.id);
      _clearUploadClientRequiredError();
    } else {
      upSel.selectedIndex = 0;
    }
  }

  const ext   = file.name.split(".").pop().toLowerCase();
  const isImg = /^(jpg|jpeg|png|bmp|gif|webp|tif|tiff)$/.test(ext);
  const extLabel = ext === "xlsx" || ext === "xls" || ext === "xlsm" ? "EXCEL" : ext.toUpperCase();

  document.getElementById("previewArea").classList.remove("hidden");
  document.getElementById("fileExt").textContent   = extLabel;
  document.getElementById("fileName").textContent  = file.name;
  document.getElementById("previewMeta").textContent = fmtBytes(file.size) + " · " + (file.type || extLabel);

  if (isImg) {
    document.getElementById("previewImg").src = URL.createObjectURL(file);
    document.getElementById("previewImg").classList.remove("hidden");
    document.getElementById("fileIcon").classList.add("hidden");
  } else {
    document.getElementById("previewImg").classList.add("hidden");
    document.getElementById("fileIcon").classList.remove("hidden");
  }
  updateUploadClientPreview();
}

function fmtBytes(b) {
  if (b < 1024) return b + " B";
  if (b < 1048576) return (b / 1024).toFixed(1) + " KB";
  return (b / 1048576).toFixed(1) + " MB";
}

function setProgress(pct, lbl) {
  document.getElementById("progressBar").style.width = pct + "%";
  document.getElementById("progressLabel").textContent = lbl;
}

// Process button
document.getElementById("processBtn").addEventListener("click", async () => {
  if (!selectedFile) return;
  // 取引先 is required before OCR — block early so we don't start a job.
  const selectedClientId = _requireUploadClientId();
  if (!selectedClientId) return;

  currentJobId  = null;
  currentResult = null;
  const saveBtn = document.getElementById("saveDbBtn");
  if (saveBtn) {
    saveBtn.disabled = false;
    saveBtn.setAttribute("aria-disabled", "true");
    saveBtn.classList.add("is-disabled");
    saveBtn.textContent = "DBに保存";
    saveBtn.classList.remove("saved");
  }
  const dlTgl = document.getElementById("dlToggle");
  if (dlTgl) { dlTgl.disabled = true; document.getElementById("dlMenu")?.classList.add("hidden"); }

  document.getElementById("resultsCard").classList.add("hidden");
  document.getElementById("progressWrap").classList.remove("hidden");
  document.getElementById("processBtn").disabled = true;
  document.getElementById("procIcon") && document.getElementById("procIcon").classList.add("hidden");
  document.getElementById("spinner").classList.remove("hidden");
  document.getElementById("btn-text") || (document.querySelector(".btn-text").textContent = "Processing…");
  document.querySelector(".btn-text").textContent = "Processing…";

  try {
    setProgress(8, "Uploading file…");
    const form = new FormData();
    form.append("file", selectedFile);
    if (selectedClientId) form.append("client_id", selectedClientId);
    const uploadUrl = `${API_BASE}/api/ocr/upload?engine=${encodeURIComponent(selectedEngine)}` +
      (selectedClientId ? `&client_id=${encodeURIComponent(selectedClientId)}` : "");
    const uploadRes = await fetch(uploadUrl, {
      method: "POST",
      body: form,
    });
    if (!uploadRes.ok) {
      const err = await uploadRes.json().catch(() => ({ detail: uploadRes.statusText }));
      throw new Error(err.detail || "Upload failed");
    }
    const { job_id } = await uploadRes.json();
    currentJobId = job_id;
    setProgress(20, "File uploaded — running OCR engines…");

    const STAGES = [
      [36, "PaddleOCR: detecting text regions…"],
      [52, "PaddleOCR: running recognition…"],
      [65, "Docling: analyzing document layout…"],
      [78, "Docling: extracting tables & structure…"],
      [88, "DeepSeek-OCR: generating Markdown…"],
      [96, "Fusing engine outputs…"],
    ];
    let si = 0;
    while (true) {
      const sr = await fetch(`${API_BASE}/api/ocr/status/${job_id}`);
      if (!sr.ok) throw new Error("Status check failed");
      const job = await sr.json();

      if (job.status === "done") {
        const rr = await fetch(`${API_BASE}/api/ocr/result/${job_id}`);
        if (!rr.ok) throw new Error("Failed to retrieve result");
        currentResult = await rr.json();
        if (!currentResult) throw new Error("Server returned an empty result");
        await _ensureXlsClientsLoaded();
        if (currentResult && selectedClientId) {
          const picked = _xlsAllClients.find(c => String(c.id) === String(selectedClientId));
          if (picked && (!currentResult.client || String(currentResult.client.id) !== String(picked.id))) {
            currentResult.client = { ...picked };
          }
        }
        break;
      }
      if (job.status === "error") throw new Error(job.error || "OCR processing failed");

      if (si < STAGES.length) { const [p, l] = STAGES[si++]; setProgress(p, l); }
      await sleep(1200);
    }

    setProgress(100, "Complete");
    await sleep(300);
    document.getElementById("progressWrap").classList.add("hidden");
    if (currentJobId && currentResult && !currentResult.job_id) {
      currentResult.job_id = currentJobId;
    }
    try {
      renderResults(currentResult);
    } catch (renderErr) {
      console.error("renderResults failed", renderErr);
      document.getElementById("resultsCard")?.classList.remove("hidden");
      showToast("結果表示でエラーが発生しましたが、DB保存は試せます。", true, 5000);
    }
    // Re-assert Tables as the default view after all result panels are filled.
    _activateResultTab("tables");
    _enableSaveDbButton();
    // Persist automatically so Job History / 発注一覧 update without relying on a click.
    // Button remains available to re-save / jump to 発注一覧.
    try {
      const saved = await saveCurrentResultToDb({ navigate: false, silent: true });
      if (saved) {
        _enableSaveDbButton();
        const btn = document.getElementById("saveDbBtn");
        if (btn) {
          btn.classList.add("saved");
          btn.textContent = "保存済み ✓";
        }
        showToast(`DBに自動保存しました（${saved.filename || "OCR結果"}）`, false, 3500);
      } else {
        showToast("自動保存に失敗しました。『DBに保存』を押してください。", true, 5000);
      }
    } catch (saveErr) {
      console.error("auto-save after OCR failed", saveErr);
      showToast("自動保存に失敗しました。『DBに保存』を押してください。", true, 5000);
    }

  } catch (err) {
    document.getElementById("progressWrap").classList.add("hidden");
    showToast("Error: " + err.message, true);
  }

  document.getElementById("processBtn").disabled = false;
  document.getElementById("procIcon") && document.getElementById("procIcon").classList.remove("hidden");
  document.getElementById("spinner").classList.add("hidden");
  document.querySelector(".btn-text").textContent = "Process Document";
});

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

function _resolveResultClient(res) {
  if (!res || !res.client) return null;
  const c = res.client;
  const match = (c.id != null && Array.isArray(_xlsAllClients))
    ? _xlsAllClients.find(x => String(x.id) === String(c.id))
    : null;
  return match ? { ...c, ...match } : c;
}

function _getClientEnrichedHeaders(activeClient, rows2D, res) {
  if (!activeClient) return [];
  const rawCols = _parseClientHeadingCols(activeClient);
  if (!rawCols.length) return [];
  const headerIdx = Math.max(0, (parseInt(activeClient.header_row, 10) || 1) - 1);
  const sheetCtx = { rows: Array.isArray(rows2D) ? rows2D : [], headerIdx };
  return rawCols.map(col => _formatHeadingWithDate(col, sheetCtx, res));
}

function _applyClientFormattingToTable(origHeaders, bodyRows2D, activeClient, res, opts = {}) {
  const { headerIncludedInRows = false, allowDeepHeaderSkip = false, fallbackHeaderIdx = -1 } = opts;
  const safeHeaders = Array.isArray(origHeaders) ? origHeaders.map(h => _cleanExcelCell(h)) : [];
  const safeRows = Array.isArray(bodyRows2D)
    ? bodyRows2D.map(r => Array.isArray(r) ? r.map(c => _cleanExcelCell(c)) : [_cleanExcelCell(r)])
    : [];

  if (!activeClient) {
    return { headerCols: safeHeaders, bodyRows: safeRows, isClientFormatted: false };
  }
  if (_isWaldClient(activeClient)) {
    let srcHeaders = safeHeaders;
    let srcBody = safeRows;
    if (headerIncludedInRows) {
      const idx = (() => {
        const found = safeRows.findIndex(r => {
          const joined = (r || []).map(_waldCompact).join('');
          return (joined.includes('商品名') || joined.includes('品名')) && (joined.includes('数量') || joined.includes('単位') || joined.includes('備考'));
        });
        if (found >= 0) return found;
        return fallbackHeaderIdx >= 0 ? fallbackHeaderIdx : 0;
      })();
      srcHeaders = safeRows[idx] || [];
      srcBody = safeRows.slice(idx + 1);
    }
    const aligned = _alignRowsToWaldColumns(srcHeaders, srcBody);
    if (aligned) {
      return { headerCols: aligned.headers, bodyRows: aligned.rows, isClientFormatted: true, maxCols: aligned.headers.length };
    }
  }
  // 灰吹屋 sheets already carry the document week — don't overlay a second
  // week from heading_columns (that duplicated date columns in the grid).
  if (_isHaibukiyaClient(activeClient) && safeHeaders.some(h => _isDateColumn(h) || _parseWeekdayHeadingToken(h))) {
    const rawBody = headerIncludedInRows && safeRows.length > 1 ? safeRows.slice(1) : safeRows;
    const deduped = _dedupeHaibukiyaDateColumns(safeHeaders, rawBody);
    const dateIndices = deduped.headers
      .map((h, i) => (_isDateColumn(h) || _parseWeekdayHeadingToken(h)) ? i : -1)
      .filter(i => i >= 0);
    const body = rawBody
      .map(r => deduped.keepIndices.map((ci, oi) => _haiCleanCell(deduped.headers[oi], (r || [])[ci])))
      .filter(r => !_haiIsCategoryRow(r[0]) && _haiRowHasDateData(r, dateIndices));
    return {
      headerCols: deduped.headers,
      bodyRows: body,
      isClientFormatted: true,
      maxCols: deduped.headers.length,
    };
  }
  // 三徳: never leave th/#/$+ or date-band rows in the Tables grid.
  if (_isSantokuClient(activeClient)) {
    let srcHeaders = safeHeaders;
    let srcBody = safeRows;
    if (headerIncludedInRows && safeRows.length > 1) {
      const det = _detectHeaderRow(safeRows);
      const idx = det >= 0 ? det : (fallbackHeaderIdx >= 0 ? fallbackHeaderIdx : 0);
      srcHeaders = safeRows[idx] || safeHeaders;
      srcBody = safeRows.filter((_, i) => i !== idx);
    }
    const baseIso = (res && (res.headingBaseDate || res.client?.headingBaseDate)) || '';
    const norm = _normalizeSantokuOrderRows(srcHeaders, srcBody, baseIso);
    return {
      headerCols: norm.header,
      bodyRows: norm.body,
      isClientFormatted: true,
      maxCols: norm.header.length,
    };
  }
  const allSampleRows = safeHeaders.length ? [safeHeaders, ...safeRows] : safeRows;
  const enrichedCols = _getClientEnrichedHeaders(activeClient, allSampleRows, res);
  if (!enrichedCols.length) {
    return { headerCols: safeHeaders, bodyRows: safeRows, isClientFormatted: false };
  }

  const cfgIdx = Math.max(0, (parseInt(activeClient.header_row, 10) || 1) - 1);
  const detIdx = _detectHeaderRow(safeRows);
  let finalBodyRows;

  if (!headerIncludedInRows) {
    const headersArePlaceholders = safeHeaders.length > 0 &&
      safeHeaders.every(h => !h || !isNaN(Number(h)) || /^Unnamed/i.test(h));
    if (headersArePlaceholders && detIdx === 0 && safeRows.length > 1) {
      finalBodyRows = safeRows.slice(1);
    } else if (allowDeepHeaderSkip && cfgIdx > 0 && cfgIdx < safeRows.length && detIdx === cfgIdx) {
      finalBodyRows = safeRows.slice(cfgIdx + 1);
    } else {
      finalBodyRows = safeRows;
    }
  } else {
    if (allowDeepHeaderSkip && cfgIdx > 0 && cfgIdx < safeRows.length && detIdx === cfgIdx) {
      finalBodyRows = safeRows.slice(cfgIdx + 1);
    } else if (detIdx >= 0) {
      finalBodyRows = safeRows.slice(detIdx + 1);
    } else if (fallbackHeaderIdx >= 0 && safeRows.length > fallbackHeaderIdx + 1) {
      finalBodyRows = [...safeRows.slice(0, fallbackHeaderIdx), ...safeRows.slice(fallbackHeaderIdx + 1)];
    } else if (allowDeepHeaderSkip && cfgIdx > 0 && cfgIdx < safeRows.length) {
      finalBodyRows = safeRows.slice(cfgIdx + 1);
    } else if (safeRows.length > 1) {
      finalBodyRows = safeRows.slice(1);
    } else {
      finalBodyRows = safeRows;
    }
  }

  const maxCols = Math.max(1, enrichedCols.length, safeHeaders.length, ...finalBodyRows.map(r => r.length));
  const finalHeaders = Array.from({ length: maxCols }, (_, ci) =>
    enrichedCols[ci] != null ? enrichedCols[ci] : (safeHeaders[ci] || _colLetter(ci))
  );
  return { headerCols: finalHeaders, bodyRows: finalBodyRows, isClientFormatted: true, maxCols };
}

function _renderResultsClientBar(res, activeClient) {
  const barEl = document.getElementById('resultsClientBar');
  const selEl = document.getElementById('resultsClientSelect');
  const rowBadge = document.getElementById('resultsClientRowBadge');
  const colsEl = document.getElementById('resultsClientCols');
  const editBtn = document.getElementById('resultsEditHeadingBtn');
  if (!barEl) return;

  barEl.classList.remove('hidden');
  if (selEl) {
    if (selEl.options.length <= 1 && _xlsAllClients.length) populateHomeClientSelects(_xlsAllClients);
    selEl.value = activeClient ? String(activeClient.id) : '';
    selEl.onchange = async () => {
      if (!currentResult) return;
      const newCid = selEl.value;
      const chosen = newCid ? (_xlsAllClients.find(c => String(c.id) === String(newCid)) || null) : null;
      if (chosen) {
        const cols = _parseClientHeadingCols(chosen);
        const hdrIdx = Math.max(0, (parseInt(chosen.header_row, 10) || 1) - 1);
        currentResult.client = {
          id: chosen.id,
          code: chosen.code,
          name_ja: chosen.name_ja,
          name_en: chosen.name_en,
          header_row: chosen.header_row || 1,
          heading_columns: chosen.heading_columns || '',
        };
        currentResult.client_ocr = {
          client_id: chosen.id,
          code: chosen.code,
          name_ja: chosen.name_ja,
          name_en: chosen.name_en,
          header_row: chosen.header_row || 1,
          heading_columns: chosen.heading_columns || '',
          parsed_columns: cols,
          matched_mode: 'manual',
        };
        if (Array.isArray(currentResult.custom_sheets)) {
          currentResult.custom_sheets.forEach(s => {
            if (!s || s.name === 'Full Text') return;
            const enriched = _getClientEnrichedHeaders(chosen, s.rows || [], currentResult);
            s.clientHeadingId = chosen.id;
            if (enriched.length) s.clientHeaders = enriched;
            if (Array.isArray(s.rows) && s.rows.length) {
              s.hasHeader = true;
              s.headerIdx = Math.min(hdrIdx, s.rows.length - 1);
            }
          });
        }
      } else {
        currentResult.client = null;
        currentResult.client_ocr = { matched_mode: 'unassigned' };
        if (Array.isArray(currentResult.custom_sheets)) {
          currentResult.custom_sheets.forEach(s => {
            if (!s || s.name === 'Full Text') return;
            s.clientHeaders = [];
            s.clientHeadingId = null;
          });
        }
      }
      if (currentJobId) {
        dbFetch('/api/ocr/result/' + encodeURIComponent(currentJobId), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ result: currentResult }),
        }).catch(() => {});
      }
      renderResults(currentResult, { preserveTab: true });
      showToast(chosen ? `取引先「${chosen.name_ja}」のフォーマットを適用しました` : '取引先指定を解除しました');
    };
  }

  if (rowBadge) {
    rowBadge.textContent = activeClient ? `見出し: ${activeClient.header_row || 1}行目` : '標準';
  }
  if (colsEl) {
    if (activeClient) {
      const enriched = _getClientEnrichedHeaders(activeClient, [], res);
      const colStr = enriched.length ? enriched.join(', ') : (activeClient.heading_columns || '');
      colsEl.innerHTML = buildClientHeadingColsHtml(colStr, 16, 'schema');
    } else {
      colsEl.innerHTML = '<span class="sheet-unassigned" style="font-size:11.5px">取引先を選択すると、見出しフォーマットで表を整形します</span>';
    }
  }
  if (editBtn) {
    editBtn.disabled = !activeClient;
    editBtn.onclick = () => {
      if (!activeClient) {
        showToast('見出しを設定する取引先を選択してください', true);
        return;
      }
      openClientHeadingModal(activeClient);
    };
  }
  const xlsBtn = document.getElementById('openResultXlsBtn');
  if (xlsBtn) {
    xlsBtn.disabled = !currentResult;
    xlsBtn.onclick = () => {
      if (!currentResult) return;
      const fn = (selectedFile && selectedFile.name) || currentResult.filename || 'OCR Result';
      openOrderPreview(currentJobId || 'preview', fn);
    };
  }
}

function renderResults(res, opts = {}) {
  if (!res) return;
  const { preserveTab = false } = opts;
  const activeClient = _resolveResultClient(res);
  const conf = res.confidence_avg ? (res.confidence_avg * 100).toFixed(1) + "%" : null;
  const confClass = (res.confidence_avg || 0) >= 0.9 ? "good" : "warn";
  const displayClient = activeClient || res.client;
  const clientModeTag = res.client_ocr?.matched_mode === 'manual' ? '指定' : (displayClient ? '自動判別' : '');
  const clientPill = displayClient
    ? `<span class="meta-pill client">${esc(displayClient.name_ja)}${displayClient.name_en ? ' / ' + esc(displayClient.name_en) : ''}${clientModeTag ? ` (${esc(clientModeTag)})` : ''}</span>`
    : "";
  document.getElementById("resultsMeta").innerHTML =
    clientPill +
    `<span class="meta-pill engine">${esc(res.primary_engine || "—")}</span>` +
    (conf ? `<span class="meta-pill ${confClass}">${conf} confidence</span>` : "") +
    (res.processing_time_s ? `<span class="meta-pill">${res.processing_time_s}s</span>` : "");

  _renderResultsClientBar(res, activeClient);

  document.getElementById("fusedText").textContent   = res.fused_text || "(no text extracted)";
  document.getElementById("doclingText").textContent  = res.docling?.markdown || res.docling?.text || "(Docling produced no output)";
  const dsErr = res.deepseek?.error || "";
  const dsNotice = res.deepseek?.notice ? `\n\n[${res.deepseek.notice}]` : "";
  document.getElementById("deepseekText").textContent =
    (res.deepseek?.markdown || res.deepseek?.text ||
    (dsErr ? dsErr : "(DeepSeek-OCR produced no output)")) + dsNotice;

  const lines = res.paddle?.lines || [];
  const paddleToolbar = document.getElementById("paddleToolbar");
  const paddleFilterChk = document.getElementById("paddleProductFilter");
  if (paddleToolbar) paddleToolbar.classList.toggle("hidden", lines.length === 0);

  // Filter: group lines into y-bands (same approach as _bboxToTable, 40px tolerance).
  // A band is "primary" if any line in it has a digit or |.
  // Keep ALL lines in primary bands; skip lines in non-primary bands (page headers/footers).
  // Falls back to text-only test when bbox is absent.
  function _paddleProductFilter(allLines) {
    const hasBbox = allLines.length && allLines[0] && allLines[0].bbox;
    const isPrimary = ln => ln.text && (ln.text.includes('|') || /\d/.test(ln.text));
    if (!hasBbox) return allLines.filter(isPrimary);
    // Build row bands by y-coordinate
    const withY = allLines.map((ln, i) => ({ i, ln, y: Math.min(...ln.bbox.map(pt => pt[1])) }))
                          .sort((a, b) => a.y - b.y);
    const bands = [];
    for (const item of withY) {
      const band = bands.find(b => Math.abs(item.y - b.refY) <= 40);
      if (band) band.items.push(item);
      else bands.push({ refY: item.y, items: [item] });
    }
    // Mark keep set: all indices in bands that have at least one primary line
    const keep = new Set();
    for (const band of bands) {
      if (band.items.some(it => isPrimary(it.ln))) band.items.forEach(it => keep.add(it.i));
    }
    return allLines.filter((_, i) => keep.has(i));
  }

  function _renderPaddleLines() {
    const filterOn = paddleFilterChk && paddleFilterChk.checked;
    const visible = filterOn ? _paddleProductFilter(lines) : lines;
    document.getElementById("paddleLines").innerHTML = visible.length
      ? visible.map(ln => {
          const p   = (ln.confidence * 100).toFixed(1);
          const cls = ln.confidence >= 0.9 ? "conf-high" : ln.confidence >= 0.7 ? "conf-mid" : "conf-low";
          const barColor = ln.confidence >= 0.9 ? "#16a34a" : ln.confidence >= 0.7 ? "#d97706" : "#dc2626";
          return `<div class="line-item">
            <span class="line-text">${esc(ln.text)}</span>
            <div class="conf-bar-wrap"><div class="conf-bar" style="width:${p}%;background:${barColor}"></div></div>
            <span class="conf-label ${cls}">${p}%</span>
          </div>`;
        }).join("")
      : (lines.length ? `<p class="empty-msg">フィルター適用後、表示できる行がありません。</p>` : `<p class="empty-msg">No PaddleOCR lines returned.</p>`);
  }
  if (paddleFilterChk) paddleFilterChk.onchange = _renderPaddleLines;
  _renderPaddleLines();

  // ── Table/CSV shared helpers ─────────────────────────────────────────────
  // A separator row contains only |, -, :, and whitespace AND must have a dash
  const isSepRow = l => l.includes('-') && l.replace(/[\s|:\-]/g, "").length === 0;
  const mdRowToCsv = line =>
    line.replace(/^\|/, "").replace(/\|$/, "")
      .split("|").map(c => `"${String(c.trim()).replace(/"/g, '""')}"`).join(",");

  function extractMdTables(md) {
    if (!md) return [];
    const result = [];
    let cur = null;
    for (const rawL of md.replace(/\r\n/g, "\n").split("\n")) {
      const l = rawL.trim();
      if (l.startsWith("|")) {
        if (!cur) cur = [];
        cur.push(l);
      } else if (cur) {
        if (cur.length) result.push(cur);
        cur = null;
      }
    }
    if (cur && cur.length) result.push(cur);
    return result;
  }

  // Reconstruct a table from PaddleOCR bbox data by grouping lines by y-coordinate.
  // Uses the row with the most columns as the header (most likely the actual column headers).
  function reconstructTableFromBbox(lines) {
    if (!lines || !lines.length || !lines[0].bbox) return null;
    // Annotate each line with its top-y and left-x
    const annotated = lines.map(ln => ({
      text: ln.text,
      y: Math.min(...ln.bbox.map(pt => pt[1])),
      x: Math.min(...ln.bbox.map(pt => pt[0]))
    })).sort((a, b) => a.y - b.y);
    // Cluster by y with 40px tolerance
    const groups = [];
    for (const item of annotated) {
      const match = groups.find(g => Math.abs(item.y - g.refY) <= 40);
      if (match) match.items.push(item);
      else groups.push({ refY: item.y, items: [item] });
    }
    // Build rows sorted by x
    const rows = groups.map(g => ({
      cells: g.items.sort((a, b) => a.x - b.x).map(i => i.text)
    }));
    if (rows.length < 1) return null;
    // Use the row with the most columns as the table header
    const maxCols = Math.max(...rows.map(r => r.cells.length));
    const headerIdx = rows.findIndex(r => r.cells.length === maxCols);
    return { rows, maxCols, headerIdx };
  }

  // Render a reconstructed bbox table as an HTML string (with optional client headings).
  function renderBboxTable(caption, recon) {
    const { rows, maxCols, headerIdx } = recon;
    const rawRows2D = rows.map(r => r.cells);
    const defaultHeaders = (rows[headerIdx]?.cells || []).map(c => String(c ?? ''));
    const defaultBodyRows = [...rows.slice(0, headerIdx), ...rows.slice(headerIdx + 1)].map(r => r.cells);

    let headerCols = defaultHeaders;
    let bodyRows = defaultBodyRows;
    let colCount = maxCols;
    let clientTag = '';

    if (activeClient) {
      const formatted = _applyClientFormattingToTable(defaultHeaders, rawRows2D, activeClient, res, {
        headerIncludedInRows: true,
        allowDeepHeaderSkip: true,
        fallbackHeaderIdx: headerIdx,
      });
      if (formatted.isClientFormatted) {
        headerCols = formatted.headerCols;
        bodyRows = formatted.bodyRows;
        colCount = formatted.maxCols || headerCols.length;
        clientTag = ` · ${esc(activeClient.name_ja)}`;
      }
    }

    const thead = `<thead><tr>${Array.from({ length: colCount }, (_, ci) => `<th>${esc(headerCols[ci] || '')}</th>`).join('')}</tr></thead>`;
    const tbody = `<tbody>${bodyRows.map((r, ri) =>
      `<tr class="${ri % 2 === 1 ? 'tbl-alt' : ''}">${
        Array.from({ length: colCount }, (_, ci) => `<td>${esc(r[ci] || '')}</td>`).join('')
      }</tr>`
    ).join('')}</tbody>`;
    return `<div class="tbl-block">
      <div class="tbl-header">
        <span class="tbl-title">${caption} <small style="font-weight:400;color:var(--muted)">(layout reconstructed${clientTag})</small></span>
        <span class="tbl-meta">${bodyRows.length} rows × ${colCount} cols</span>
      </div>
      <div class="tbl-scroll"><table class="tbl-grid">${thead}${tbody}</table></div>
    </div>`;
  }

  // Parse pipe-table lines into {headers, bodyRows}
  function parseMdTable(lines) {
    const sepIdx = lines.findIndex(l => isSepRow(l));
    if (sepIdx < 1) return null; // need at least one header row + separator
    const headerLine = lines[sepIdx - 1];
    const headers = headerLine.replace(/^\|/, "").replace(/\|$/, "")
      .split("|").map(c => c.trim());
    if (!headers.length || headers.every(h => h === "")) return null;
    const bodyLines = lines.slice(sepIdx + 1).filter(l => l.startsWith("|") && !isSepRow(l));
    const bodyRows = bodyLines.map(l =>
      l.replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim())
    );
    return { headers, bodyRows };
  }

  function renderHtmlTableBlock(titleHtml, headerCols, bodyRows2D, isClientFormatted = false) {
    const colCount = Math.max(1, headerCols.length, ...bodyRows2D.map(r => r.length));
    const thead = `<thead><tr>${Array.from({ length: colCount }, (_, ci) => `<th>${esc(headerCols[ci] ?? '')}</th>`).join('')}</tr></thead>`;
    const tbody = `<tbody>${bodyRows2D.map((r, ri) =>
      `<tr class="${ri % 2 === 1 ? 'tbl-alt' : ''}">${
        Array.from({ length: colCount }, (_, ci) => `<td>${esc(r[ci] ?? '')}</td>`).join('')
      }</tr>`
    ).join('')}</tbody>`;
    const badge = isClientFormatted && activeClient
      ? ` <small style="font-weight:500;color:#2563eb">(${esc(activeClient.name_ja)})</small>`
      : '';
    return `<div class="tbl-block">
      <div class="tbl-header">
        <span class="tbl-title">${titleHtml}${badge}</span>
        <span class="tbl-meta">${bodyRows2D.length} rows × ${colCount} cols</span>
      </div>
      <div class="tbl-scroll"><table class="tbl-grid">${thead}${tbody}</table></div>
    </div>`;
  }

  const tables = res.tables || res.docling?.tables || [];
  const customSheets = Array.isArray(res.custom_sheets)
    ? res.custom_sheets.filter(s => s && s.name !== 'Full Text' && Array.isArray(s.rows) && s.rows.length > 0)
    : [];

  // Prefer exact client profile — do not show another client's extracted sheet.
  const waldSheet = _isWaldClient(activeClient)
    ? customSheets.find(s => s && s.name === 'ワルドデリカ OCR' && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  const greenwaldSheet = _isGreenwaldClient(activeClient)
    ? customSheets.find(s => s && s.name === 'グリーンワルド OCR' && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  const santokuSheet = _isSantokuClient(activeClient)
    ? customSheets.find(s => s && s.name === '三徳 OCR' && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  const chibaAutoSheet = _isChibaAutoClient(activeClient)
    ? customSheets.find(s => s && String(s.name || '').includes('千葉自動') && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  const rosenSheet = _isRosenClient(activeClient)
    ? customSheets.find(s => s && s.name === 'ローゼン OCR' && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  const fusuiSheet = _isFusuiClient(activeClient)
    ? customSheets.find(s => s && s.name === '風水プロジェクト OCR' && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  const josoSheet = _isJosoClient(activeClient)
    ? customSheets.find(s => s && String(s.name || '').includes('常総') && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  const haiSheet = _isHaibukiyaClient(activeClient)
    ? customSheets.find(s => s && /^(灰吹屋 OCR|ナショナル麻布 OCR)$/.test(String(s.name || '')) && Array.isArray(s.rows) && s.rows.length > 1)
    : null;
  if (waldSheet) {
    const wIdx = waldSheet.headerIdx >= 0 ? waldSheet.headerIdx : 0;
    const wHeaders = (waldSheet.rows[wIdx] || []).map(c => String(c ?? ''));
    const wBody = waldSheet.rows.slice(wIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(waldSheet.name || 'ワルドデリカ'), wHeaders, wBody, true
    );
  } else if (greenwaldSheet) {
    const gIdx = greenwaldSheet.headerIdx >= 0 ? greenwaldSheet.headerIdx : 0;
    const gHeaders = (greenwaldSheet.rows[gIdx] || []).map(c => String(c ?? ''));
    let gBody = greenwaldSheet.rows.slice(gIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
    gBody = _fillOrderDateColumn(gHeaders, gBody, res);
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(greenwaldSheet.name || 'グリーンワルド様'), gHeaders, gBody, true
    );
  } else if (santokuSheet) {
    const sIdx = santokuSheet.headerIdx >= 0 ? santokuSheet.headerIdx : 0;
    const sHeadersRaw = (santokuSheet.rows[sIdx] || []).map(c => String(c ?? ''));
    const sBodyRaw = santokuSheet.rows.slice(sIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
    const baseIso = santokuSheet.headingBaseDate || _detectSheetInitialIsoDate(santokuSheet) || '';
    const norm = _normalizeSantokuOrderRows(sHeadersRaw, sBodyRaw, baseIso);
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(santokuSheet.name || '三徳'), norm.header, norm.body, true
    );
  } else if (chibaAutoSheet) {
    const cIdx = chibaAutoSheet.headerIdx >= 0 ? chibaAutoSheet.headerIdx : 0;
    const cHeaders = (chibaAutoSheet.rows[cIdx] || []).map(c => String(c ?? ''));
    const cBody = chibaAutoSheet.rows.slice(cIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
    const filtered = _filterChibaAutoKyushiRows(cHeaders, cBody);
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(chibaAutoSheet.name || '千葉自動発注書'), filtered.headers, filtered.body, true
    );
  } else if (rosenSheet) {
    // Keep sparse blank day qty — do not shift cols via generic remapper.
    // Rosen-only: never show 特売 / 金額.
    const rIdx = rosenSheet.headerIdx >= 0 ? rosenSheet.headerIdx : 0;
    let rHeaders = (rosenSheet.rows[rIdx] || []).map(c => String(c ?? ''));
    let rBody = rosenSheet.rows.slice(rIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
    const dropIdx = rHeaders
      .map((h, i) => (/特売|金額/.test(String(h).replace(/\s+/g, '')) ? i : -1))
      .filter(i => i >= 0);
    if (dropIdx.length) {
      const keep = rHeaders.map((_, i) => i).filter(i => !dropIdx.includes(i));
      rHeaders = keep.map(i => rHeaders[i]);
      rBody = rBody.map(r => keep.map(i => r[i] ?? ''));
    }
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(rosenSheet.name || 'ローゼン'), rHeaders, rBody, true
    );
  } else if (fusuiSheet) {
    const fIdx = fusuiSheet.headerIdx >= 0 ? fusuiSheet.headerIdx : 0;
    let fHeaders = (fusuiSheet.rows[fIdx] || []).map(c => String(c ?? ''));
    let fBody = fusuiSheet.rows.slice(fIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
    const filled = _fillFusuiDateColumns(fHeaders, fBody, res);
    fHeaders = filled.headers;
    fBody = filled.body;
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(fusuiSheet.name || '風水プロジェクト'), fHeaders, fBody, true
    );
  } else if (josoSheet) {
    const jIdx = josoSheet.headerIdx >= 0 ? josoSheet.headerIdx : 0;
    let jHeaders = (josoSheet.rows[jIdx] || []).map(c => String(c ?? ''));
    let jBody = josoSheet.rows.slice(jIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
    const filled = _fillJosoMetaColumns(jHeaders, jBody, res);
    jHeaders = filled.headers;
    jBody = filled.body;
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(josoSheet.name || '常総生協'), jHeaders, jBody, true
    );
  } else if (haiSheet) {
    const hIdx = haiSheet.headerIdx >= 0 ? haiSheet.headerIdx : 0;
    const hOrigHdrs = (haiSheet.rows[hIdx] || []).map(c => String(c ?? ''));
    // Apply empty-date / category filter (same as 発注書) — hide rows with no qty.
    const formatted = _applyClientFormattingToTable(hOrigHdrs, haiSheet.rows, activeClient, res, {
      headerIncludedInRows: true,
      allowDeepHeaderSkip: true,
      fallbackHeaderIdx: hIdx,
    });
    document.getElementById("tablesOutput").innerHTML = renderHtmlTableBlock(
      esc(haiSheet.name || '灰吹屋'), formatted.headerCols, formatted.bodyRows, true
    );
  } else if (!tables.length && customSheets.length > 0) {
    document.getElementById("tablesOutput").innerHTML = customSheets.map((s, si) => {
      const caption = esc(s.name || `Sheet ${si + 1}`);
      const hIdx = (s.hasHeader && s.headerIdx >= 0 && s.headerIdx < s.rows.length) ? s.headerIdx : 0;
      const origHdrs = (s.rows[hIdx] || []).map(c => _cleanExcelCell(c));
      const formatted = _applyClientFormattingToTable(origHdrs, s.rows, activeClient, res, {
        headerIncludedInRows: true,
        allowDeepHeaderSkip: true,
        fallbackHeaderIdx: hIdx,
      });
      return renderHtmlTableBlock(caption, formatted.headerCols, formatted.bodyRows, formatted.isClientFormatted);
    }).join('');
  } else if (!tables.length) {
    // Use backend bbox-aligned rows first (most accurate for structured order forms)
    const paddleExtracted = res.paddle_extracted_rows;
    if (Array.isArray(paddleExtracted) && paddleExtracted.length > 0 && activeClient) {
      const clientCols = _parseClientHeadingCols(activeClient);
      const allKeys = [...clientCols];
      paddleExtracted.forEach(row => {
        Object.keys(row).forEach(k => { if (!allKeys.includes(k)) allKeys.push(k); });
      });
      if (_isGreenwaldClient(activeClient) && !allKeys.some(k => String(k).includes('発注日'))) {
        allKeys.unshift('発注日');
      }
      const orderDate = _isGreenwaldClient(activeClient) ? (_extractOrderDate(res) || '') : '';
      let bodyRows2D = paddleExtracted.map(row => allKeys.map(k => {
        if (k === '発注日' || String(k).includes('発注日')) {
          return row[k] || orderDate || '';
        }
        return row[k] || '';
      }));
      if (_isChibaAutoClient(activeClient)) {
        const filtered = _filterChibaAutoKyushiRows(allKeys, bodyRows2D);
        document.getElementById("tablesOutput").innerHTML =
          renderHtmlTableBlock('Table 1', filtered.headers, filtered.body, true);
      } else {
        document.getElementById("tablesOutput").innerHTML =
          renderHtmlTableBlock('Table 1', allKeys, bodyRows2D, true);
      }
    } else {
      const recon = reconstructTableFromBbox(res.paddle?.lines);
      document.getElementById("tablesOutput").innerHTML = recon
        ? renderBboxTable("Table 1", recon)
        : `<div class="tbl-empty">
            <svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M9 3v18"/></svg>
            <span>No tables detected in this document.</span>
          </div>`;
    }
  } else {
    document.getElementById("tablesOutput").innerHTML = tables.map((tbl, i) => {
      const rows = tbl.data || [];
      const caption = tbl.caption ? esc(tbl.caption) : `Table ${i + 1}`;

      // --- Priority 1: use backend-aligned rows when available ----------
      const backendExtracted = tbl.client_extracted_rows;
      if (Array.isArray(backendExtracted) && backendExtracted.length > 0 && activeClient) {
        const clientCols = _parseClientHeadingCols(activeClient);
        // Collect all keys present across extracted rows (preserve client order first)
        const allKeys = [...clientCols];
        backendExtracted.forEach(row => {
          Object.keys(row).forEach(k => { if (!allKeys.includes(k)) allKeys.push(k); });
        });
        const headerCols = allKeys;
        const orderDate = _extractOrderDate(res);
        let bodyRows2D = backendExtracted.map(row => allKeys.map(k => {
          if (k === '発注日' && !row[k] && orderDate) return orderDate;
          return row[k] || '';
        }));
        if (_isChibaAutoClient(activeClient)) {
          const filtered = _filterChibaAutoKyushiRows(headerCols, bodyRows2D);
          return renderHtmlTableBlock(caption, filtered.headers, filtered.body, true);
        }
        return renderHtmlTableBlock(caption, headerCols, bodyRows2D, true);
      }

      // If no row data, try to parse the markdown or fall back to docling full markdown
      if (!rows.length) {
        const tblMdLines = (tbl.markdown || "").replace(/\r\n/g, "\n")
          .split("\n").map(l => l.trim()).filter(l => l.startsWith("|"));
        let parsed = parseMdTable(tblMdLines);

        if (!parsed) {
          const docMdTables = extractMdTables(res.docling?.markdown);
          if (docMdTables[i]) parsed = parseMdTable(docMdTables[i]);
        }

        if (parsed && parsed.headers.length) {
          const formatted = _applyClientFormattingToTable(parsed.headers, parsed.bodyRows, activeClient, res, {
            headerIncludedInRows: false,
            allowDeepHeaderSkip: true,
          });
          return renderHtmlTableBlock(caption, formatted.headerCols, formatted.bodyRows, formatted.isClientFormatted);
        }

        // Final fallback: reconstruct from PaddleOCR bbox (only on first table to avoid duplication)
        if (i === 0) {
          // Use backend bbox-extracted rows if available
          const paddleExtracted = res.paddle_extracted_rows;
          if (Array.isArray(paddleExtracted) && paddleExtracted.length > 0 && activeClient) {
            const clientCols = _parseClientHeadingCols(activeClient);
            const allKeys = [...clientCols];
            paddleExtracted.forEach(row => {
              Object.keys(row).forEach(k => { if (!allKeys.includes(k)) allKeys.push(k); });
            });
            const bodyRows2D = paddleExtracted.map(row => allKeys.map(k => row[k] || ''));
            return renderHtmlTableBlock(caption, allKeys, bodyRows2D, true);
          }
          const recon = reconstructTableFromBbox(res.paddle?.lines);
          if (recon) return renderBboxTable(caption || `Table ${i + 1}`, recon);
        }

        return `<div class="tbl-block">
          <div class="tbl-header">
            <span class="tbl-title">${caption}</span>
            <span class="tbl-meta">Structure not extracted — see Fused Output</span>
          </div>
        </div>`;
      }

      const cols = Object.keys(rows[0]);
      const numericKeys = cols.every(c => !isNaN(Number(c)));
      let origHeaderCols, bodyRows2D;
      if (numericKeys && rows.length > 1) {
        origHeaderCols = cols.map(c => _cleanExcelCell(rows[0][c]));
        bodyRows2D = rows.map(r => cols.map(c => _cleanExcelCell(r[c])));
        const formatted = _applyClientFormattingToTable(origHeaderCols, bodyRows2D, activeClient, res, {
          headerIncludedInRows: true,
          allowDeepHeaderSkip: true,
          fallbackHeaderIdx: 0,
        });
        return renderHtmlTableBlock(caption, formatted.headerCols, formatted.bodyRows, formatted.isClientFormatted);
      } else {
        origHeaderCols = cols.map(c => _cleanExcelCell(c));
        bodyRows2D = rows.map(r => cols.map(c => _cleanExcelCell(r[c])));
        const formatted = _applyClientFormattingToTable(origHeaderCols, bodyRows2D, activeClient, res, {
          headerIncludedInRows: false,
          allowDeepHeaderSkip: true,
        });
        return renderHtmlTableBlock(caption, formatted.headerCols, formatted.bodyRows, formatted.isClientFormatted);
      }
    }).join('');
  }

  document.getElementById("rawJson").textContent = JSON.stringify(res, null, 2);

  // CSV tab — full fused text + all client-formatted table blocks
  (function renderCsv() {
    const q = s => `"${String(s == null ? '' : s).replace(/"/g, '""')}"`;

    // ── Section 1: complete fused text ───────────────────────────
    const fusedLines = (res.fused_text || "").split("\n");
    const textSection = "# Full Text\r\nline\r\n" + fusedLines.map(q).join("\r\n");

    // ── Section 2: tables ─────────────────────────────────────────
    const docMd = res.docling?.markdown || res.deepseek?.markdown || "";
    const docMdTables = extractMdTables(docMd);
    const hasClientHeading = !!(activeClient && _parseClientHeadingCols(activeClient).length > 0);

    let tableSections = [];
    // 風水: always emit 発注日 + product cols from the dedicated sheet (never drop / misalign).
    if (_isFusuiClient(activeClient) && fusuiSheet) {
      const fIdx = fusuiSheet.headerIdx >= 0 ? fusuiSheet.headerIdx : 0;
      let fHeaders = (fusuiSheet.rows[fIdx] || []).map(c => String(c ?? ''));
      let fBody = fusuiSheet.rows.slice(fIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
      const filled = _fillFusuiDateColumns(fHeaders, fBody, res);
      fHeaders = filled.headers;
      fBody = filled.body;
      const maxCols = Math.max(1, fHeaders.length, ...fBody.map(r => r.length));
      const hdrCsv = Array.from({ length: maxCols }, (_, ci) => q(fHeaders[ci] ?? '')).join(",");
      const bodyCsv = fBody.map(r =>
        Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")
      ).join("\r\n");
      tableSections = [`# ${fusuiSheet.name || '風水プロジェクト OCR'}\r\n${hdrCsv}${bodyCsv ? '\r\n' + bodyCsv : ''}`];
    } else if (_isJosoClient(activeClient) && josoSheet) {
      // 常総: always emit 発注日 / 納期 / OCR No. (never drop / misalign from heading remap).
      const jIdx = josoSheet.headerIdx >= 0 ? josoSheet.headerIdx : 0;
      let jHeaders = (josoSheet.rows[jIdx] || []).map(c => String(c ?? ''));
      let jBody = josoSheet.rows.slice(jIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
      const filled = _fillJosoMetaColumns(jHeaders, jBody, res);
      jHeaders = filled.headers;
      jBody = filled.body;
      const maxCols = Math.max(1, jHeaders.length, ...jBody.map(r => r.length));
      const hdrCsv = Array.from({ length: maxCols }, (_, ci) => q(jHeaders[ci] ?? '')).join(",");
      const bodyCsv = jBody.map(r =>
        Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")
      ).join("\r\n");
      tableSections = [`# ${josoSheet.name || '常総生協 OCR'}\r\n${hdrCsv}${bodyCsv ? '\r\n' + bodyCsv : ''}`];
    } else if (_isChibaAutoClient(activeClient) && chibaAutoSheet) {
      const cIdx = chibaAutoSheet.headerIdx >= 0 ? chibaAutoSheet.headerIdx : 0;
      const cHeaders = (chibaAutoSheet.rows[cIdx] || []).map(c => String(c ?? ''));
      const cBody = chibaAutoSheet.rows.slice(cIdx + 1).map(r => (r || []).map(c => String(c ?? '')));
      const filtered = _filterChibaAutoKyushiRows(cHeaders, cBody);
      const maxCols = Math.max(1, filtered.headers.length, ...filtered.body.map(r => r.length));
      const hdrCsv = Array.from({ length: maxCols }, (_, ci) => q(filtered.headers[ci] ?? '')).join(",");
      const bodyCsv = filtered.body.map(r =>
        Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")
      ).join("\r\n");
      tableSections = [`# ${chibaAutoSheet.name || '千葉自動発注書 OCR'}\r\n${hdrCsv}${bodyCsv ? '\r\n' + bodyCsv : ''}`];
    } else if (customSheets.length > 0 && !tables.length) {
      tableSections = customSheets.map((s, si) => {
        const caption = s.name || `Sheet ${si + 1}`;
        const hIdx = (s.hasHeader && s.headerIdx >= 0 && s.headerIdx < s.rows.length) ? s.headerIdx : 0;
        const origHdrs = (s.rows[hIdx] || []).map(c => _cleanExcelCell(c));
        const formatted = _applyClientFormattingToTable(origHdrs, s.rows, activeClient, res, {
          headerIncludedInRows: true,
          allowDeepHeaderSkip: true,
          fallbackHeaderIdx: hIdx,
        });
        const maxCols = Math.max(1, formatted.headerCols.length, ...formatted.bodyRows.map(r => r.length));
        const hdrCsv = Array.from({ length: maxCols }, (_, ci) => q(formatted.headerCols[ci] ?? '')).join(",");
        const bodyCsv = formatted.bodyRows.map(r =>
          Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")
        ).join("\r\n");
        return `# ${caption}\r\n${hdrCsv}${bodyCsv ? '\r\n' + bodyCsv : ''}`;
      });
    } else if (docMdTables.length > 0) {
      tableSections = docMdTables.map((lines, i) => {
        if (hasClientHeading) {
          const parsed = parseMdTable(lines);
          if (parsed && parsed.headers.length) {
            const formatted = _applyClientFormattingToTable(parsed.headers, parsed.bodyRows, activeClient, res, {
              headerIncludedInRows: false,
              allowDeepHeaderSkip: true,
            });
            const maxCols = Math.max(1, formatted.headerCols.length, ...formatted.bodyRows.map(r => r.length));
            const hdrCsv = Array.from({ length: maxCols }, (_, ci) => q(formatted.headerCols[ci] ?? '')).join(",");
            const bodyCsv = formatted.bodyRows.map(r =>
              Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")
            ).join("\r\n");
            return `# Table ${i + 1}\r\n${hdrCsv}${bodyCsv ? '\r\n' + bodyCsv : ''}`;
          }
        }
        const dataLines = lines.filter(l => !isSepRow(l) && l.replace(/[\s|]/g, "").length > 0);
        if (!dataLines.length) return null;
        return `# Table ${i + 1}\r\n` + dataLines.map(mdRowToCsv).join("\r\n");
      }).filter(Boolean);
    } else {
      const tblList = res.tables || res.docling?.tables || [];
      tableSections = tblList.map((tbl, i) => {
        const caption = tbl.caption || `Table ${i + 1}`;
        const rows = tbl.data || [];

        if (rows.length) {
          const cols = Object.keys(rows[0]);
          const numericKeys = cols.every(c => !isNaN(Number(c)));
          let formatted;
          if (numericKeys && rows.length > 1) {
            const origHdrs = cols.map(c => _cleanExcelCell(rows[0][c]));
            const allRows2D = rows.map(r => cols.map(c => _cleanExcelCell(r[c])));
            formatted = _applyClientFormattingToTable(origHdrs, allRows2D, activeClient, res, {
              headerIncludedInRows: true,
              allowDeepHeaderSkip: true,
              fallbackHeaderIdx: 0,
            });
          } else {
            const origHdrs = cols.map(c => _cleanExcelCell(c));
            const body2D = rows.map(r => cols.map(c => _cleanExcelCell(r[c])));
            formatted = _applyClientFormattingToTable(origHdrs, body2D, activeClient, res, {
              headerIncludedInRows: false,
              allowDeepHeaderSkip: true,
            });
          }
          const maxCols = Math.max(1, formatted.headerCols.length, ...formatted.bodyRows.map(r => r.length));
          const header = Array.from({ length: maxCols }, (_, ci) => q(formatted.headerCols[ci] ?? '')).join(",");
          const body   = formatted.bodyRows.map(r => Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")).join("\r\n");
          return `# ${caption}\r\n${header}${body ? '\r\n' + body : ''}`;
        }

        const md = (tbl.markdown || "").replace(/\r\n/g, "\n");
        const mdLines = md.split("\n").map(l => l.trim()).filter(l => l.startsWith("|"));
        if (hasClientHeading) {
          const parsed = parseMdTable(mdLines);
          if (parsed && parsed.headers.length) {
            const formatted = _applyClientFormattingToTable(parsed.headers, parsed.bodyRows, activeClient, res, {
              headerIncludedInRows: false,
              allowDeepHeaderSkip: true,
            });
            const maxCols = Math.max(1, formatted.headerCols.length, ...formatted.bodyRows.map(r => r.length));
            const hdrCsv = Array.from({ length: maxCols }, (_, ci) => q(formatted.headerCols[ci] ?? '')).join(",");
            const bodyCsv = formatted.bodyRows.map(r => Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")).join("\r\n");
            return `# ${caption}\r\n${hdrCsv}${bodyCsv ? '\r\n' + bodyCsv : ''}`;
          }
        }
        const dataLines = mdLines.filter(l =>
          !isSepRow(l) && l.replace(/[\s|]/g, "").length > 0
        );
        if (dataLines.length) {
          return `# ${caption}\r\n` + dataLines.map(mdRowToCsv).join("\r\n");
        }

        if (i === 0) {
          const recon = reconstructTableFromBbox(res.paddle?.lines);
          if (recon) {
            const rawRows2D = recon.rows.map(r => r.cells);
            const defHdrs = (recon.rows[recon.headerIdx]?.cells || []).map(c => String(c ?? ''));
            if (hasClientHeading) {
              const formatted = _applyClientFormattingToTable(defHdrs, rawRows2D, activeClient, res, {
                headerIncludedInRows: true,
                allowDeepHeaderSkip: true,
                fallbackHeaderIdx: recon.headerIdx,
              });
              const maxCols = Math.max(1, formatted.headerCols.length, ...formatted.bodyRows.map(r => r.length));
              const hdrCsv = Array.from({ length: maxCols }, (_, ci) => q(formatted.headerCols[ci] ?? '')).join(",");
              const bodyCsv = formatted.bodyRows.map(r => Array.from({ length: maxCols }, (_, ci) => q(r[ci] ?? '')).join(",")).join("\r\n");
              return `# ${caption || `Table ${i + 1}`} (layout reconstructed)\r\n${hdrCsv}${bodyCsv ? '\r\n' + bodyCsv : ''}`;
            }
            const csvRows = recon.rows.map(r =>
              Array.from({length: recon.maxCols}, (_, ci) => q(r.cells[ci] || "")).join(",")
            );
            return `# ${caption || `Table ${i + 1}`} (layout reconstructed)\r\n` + csvRows.join("\r\n");
          }
        }

        return `# ${caption}\r\n(no data)`;
      });
    }

    const parts = [textSection, ...tableSections];
    document.getElementById("csvOutput").textContent = parts.join("\r\n\r\n");
  })();
  document.getElementById("resultsCard").classList.remove("hidden");

  // --- 取引先 OCR tab: extract only the client's configured columns --------
  const _clientOcrTabBtn = document.querySelector('[data-tab="client-ocr"]');
  const _clientOcrPanel  = document.getElementById('tab-client-ocr');
  let _clientOcrActivate = false;

  if (_clientOcrTabBtn && _clientOcrPanel && activeClient && activeClient.heading_columns) {
    const _clientCols = _parseClientHeadingCols(activeClient);
    let _ocrCols = null, _ocrDataRows = null;

    // Priority 1: paddle_extracted_rows — bbox-based alignment (best for image/PDF)
    // 灰吹屋 / なのはな: prefer keys from the extracted rows.
    if (Array.isArray(res.paddle_extracted_rows) && res.paddle_extracted_rows.length > 0) {
      let allKeys;
      if (_isHaibukiyaClient(activeClient) || _isNanohanaClient(activeClient)) {
        // OCR keys only — do not merge client template week dates (duplicates).
        allKeys = [];
        res.paddle_extracted_rows.forEach(row => {
          Object.keys(row).forEach(k => { if (!allKeys.includes(k)) allKeys.push(k); });
        });
        if (_isNanohanaClient(activeClient)) {
          const prefer = ['注文No', '商品名', '規格容量', '納入価格', 'date', 'C / P', '総数'];
          allKeys = prefer.filter(k => allKeys.includes(k)).concat(allKeys.filter(k => !prefer.includes(k)));
          allKeys = allKeys.filter(k => k !== '特価' && k !== '入数');
        }
      } else if (_isJosoClient(activeClient)) {
        // 常総: 発注日 always first, then 納期, OCR No., product cols.
        allKeys = [];
        res.paddle_extracted_rows.forEach(row => {
          Object.keys(row).forEach(k => { if (!allKeys.includes(k)) allKeys.push(k); });
        });
        const prefer = ['発注日', '納期', 'OCR No.', '商品名', '規格', '納品数', '単価', '入数', '発注数'];
        // Normalize OCR No. variants into one key.
        const ocrKey = allKeys.find(k => k === 'OCR No.' || /^ocr\s*no\.?$/i.test(String(k).replace(/\s+/g, '')) || k === 'OCRno');
        if (ocrKey && ocrKey !== 'OCR No.') {
          allKeys = allKeys.map(k => (k === ocrKey ? 'OCR No.' : k));
          res.paddle_extracted_rows.forEach(row => {
            if (row && row[ocrKey] != null && row['OCR No.'] == null) {
              row['OCR No.'] = row[ocrKey];
            }
          });
        }
        allKeys = prefer.filter(k => allKeys.includes(k) || k === '発注日' || k === '納期' || k === 'OCR No.')
          .concat(allKeys.filter(k => !prefer.includes(k)));
        // Ensure leading trio even when older rows omit them.
        ['OCR No.', '納期', '発注日'].forEach(k => {
          if (!allKeys.includes(k)) allKeys.unshift(k);
        });
        allKeys = ['発注日', '納期', 'OCR No.', ...allKeys.filter(k => k !== '発注日' && k !== '納期' && k !== 'OCR No.')];
      } else {
        const fixed = _clientCols.filter(c => !_parseWeekdayHeadingToken(c) && !_isDateColumn(c));
        const templateDates = _clientCols.filter(c => _parseWeekdayHeadingToken(c) || _isDateColumn(c));
        allKeys = fixed.length ? [...fixed] : (_clientCols.length ? [..._clientCols] : []);
        res.paddle_extracted_rows.forEach(row => {
          Object.keys(row).forEach(k => { if (!allKeys.includes(k)) allKeys.push(k); });
        });
        // If OCR already contributed date keys, drop template week dates to avoid dupes.
        const hasOcrDates = allKeys.some(k => _isDateColumn(k) || _parseWeekdayHeadingToken(k));
        if (hasOcrDates && templateDates.length) {
          const drop = new Set(templateDates);
          allKeys = allKeys.filter(k => !drop.has(k));
        }
      }
      if (allKeys.length) {
        let dataRows = res.paddle_extracted_rows.map(row => allKeys.map(k => row[k] || ''));
        if (_isJosoClient(activeClient)) {
          const filled = _fillJosoMetaColumns(allKeys, dataRows, res);
          allKeys = filled.headers;
          dataRows = filled.body;
        }
        _ocrCols = allKeys;
        _ocrDataRows = dataRows;
      }
    }

    // Priority 2: client_extracted_rows from Docling tables
    if (!_ocrDataRows) {
      const exTbl = (res.tables || []).find(t => Array.isArray(t.client_extracted_rows) && t.client_extracted_rows.length > 0);
      if (exTbl) {
        _ocrCols = exTbl.client_headers || _clientCols;
        _ocrDataRows = exTbl.client_extracted_rows.map(row => _ocrCols.map(k => row[k] || ''));
      }
    }

    // Priority 3: build from custom_sheets (Excel files)
    if (!_ocrDataRows && Array.isArray(res.custom_sheets) && res.custom_sheets.some(s => s.name !== 'Full Text' && Array.isArray(s.rows) && s.rows.length > 1)) {
      const builtSheet = _buildClientExtractedSheet(_buildSheets(res), activeClient);
      if (builtSheet && builtSheet.rows.length > 1) {
        _ocrCols = builtSheet.rows[0];
        _ocrDataRows = builtSheet.rows.slice(1);
      }
    }

    if (_ocrCols && _ocrDataRows && _ocrDataRows.length > 0) {
      const _thead = `<thead><tr>${_ocrCols.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead>`;
      const _tbody = `<tbody>${_ocrDataRows.map((r, ri) =>
        `<tr class="${ri % 2 === 1 ? 'tbl-alt' : ''}">${r.map(v => `<td>${esc(v || '')}</td>`).join('')}</tr>`
      ).join('')}</tbody>`;
      _clientOcrPanel.innerHTML = `
        <div class="client-ocr-header">
          <span class="client-ocr-name">${esc(activeClient.name_ja || activeClient.code || '')}</span>
          <span class="client-ocr-count">${_ocrDataRows.length} 行抽出</span>
        </div>
        <div class="tbl-scroll"><table class="tbl-grid">${_thead}${_tbody}</table></div>
        <p class="client-ocr-note">設定された見出し列のみ表示しています。値が見つからない場合は空白で表示されます。</p>
      `;
      _clientOcrTabBtn.classList.remove('hidden');
      _clientOcrActivate = !preserveTab;
    } else {
      _clientOcrTabBtn.classList.add('hidden');
    }
  } else if (_clientOcrTabBtn) {
    _clientOcrTabBtn.classList.add('hidden');
  }

  if (!preserveTab) {
    // Always default to Tables tab after OCR completes.
    _activateResultTab("tables");
  }
  // Prefer upload job_id; fall back to result.job_id so Save stays enabled.
  if (res.job_id) currentJobId = res.job_id;
  if (currentJobId && res && !res.job_id) res.job_id = currentJobId;
  currentResult = res;
  const saveBtn = document.getElementById("saveDbBtn");
  if (saveBtn) {
    saveBtn.classList.remove("saved");
    saveBtn.textContent = "DBに保存";
  }
  _enableSaveDbButton();
  const dlToggle = document.getElementById("dlToggle");
  if (dlToggle) dlToggle.disabled = false;
  if (!preserveTab) {
    document.getElementById("resultsCard").scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

/** Fold open Excel-grid edits into the OCR result before DB save. */
function _applyOpenXlsEditsToResult(result) {
  if (!result || typeof result !== 'object') return result;
  if (!Array.isArray(_xlsSheets) || !_xlsSheets.length) return result;
  if (_xlsJobId && currentJobId && String(_xlsJobId) !== String(currentJobId)) return result;

  const cleanSheets = _xlsSheets.map(s => ({
    name: s.name,
    rows: s.rows,
    hasHeader: !!s.hasHeader,
    headerIdx: s.headerIdx != null ? s.headerIdx : -1,
    customHeaders: Array.isArray(s.customHeaders) ? s.customHeaders : [],
    clientHeaders: Array.isArray(s.clientHeaders) ? s.clientHeaders : [],
    clientHeadingId: s.clientHeadingId != null ? s.clientHeadingId : null,
    headingBaseDate: s.headingBaseDate || null,
  }));
  result.custom_sheets = cleanSheets;

  const fullTextSheet = cleanSheets.find(s => s.name === 'Full Text');
  if (fullTextSheet && Array.isArray(fullTextSheet.rows)) {
    result.fused_text = fullTextSheet.rows.map(r => (r || []).join('\t')).join('\n');
  }

  const tableSheets = cleanSheets.filter(s => s.name !== 'Full Text');
  if (tableSheets.length > 0) {
    const existingTables = Array.isArray(result.tables) ? result.tables : [];
    result.tables = tableSheets.map((s, idx) => {
      const existing = existingTables[idx] || {};
      const rows = s.rows || [];
      const cols = rows.length ? Math.max(...rows.map(r => (r || []).length), 0) : 0;
      return {
        ...existing,
        caption: existing.caption || s.name,
        data: rows,
        shape: [rows.length, cols],
      };
    });
  }

  const selClient = (typeof _getXlsSelectedClient === 'function') ? _getXlsSelectedClient() : null;
  if (selClient) {
    result.client = {
      id: selClient.id,
      code: selClient.code,
      name_ja: selClient.name_ja,
      name_en: selClient.name_en,
      header_row: selClient.header_row || 1,
      heading_columns: selClient.heading_columns || '',
    };
  }
  return result;
}

function _resolveSaveClientId(result) {
  if (result?.client?.id) return Number(result.client.id);
  const explicit = document.getElementById('resultsClientSelect')?.value
    || document.getElementById('uploadClientSelect')?.value
    || '';
  if (explicit) return Number(explicit);
  return null;
}

/** Soft-navigate to 発注一覧 and highlight the newly saved job (no page reload). */
async function _goToOrderListAfterSave(savedJobId) {
  document.querySelectorAll('.nav-item').forEach(b => b.classList.remove('active'));
  const navBtn = document.querySelector('.nav-item[data-view="order"]');
  if (navBtn) navBtn.classList.add('active');
  document.querySelectorAll('.view').forEach(v => v.classList.add('hidden'));
  document.getElementById('viewOrder')?.classList.remove('hidden');

  _orderLoaded = false;
  await initOrderView();
  if (typeof reloadOrderSheet === 'function') {
    _orderLoaded = false;
    await reloadOrderSheet();
    _orderLoaded = true;
  }

  if (!savedJobId) return;
  const row = document.querySelector(`#orderSheetBody tr[data-job-id="${CSS.escape(String(savedJobId))}"]`);
  if (row) {
    row.classList.add('order-row-just-saved');
    row.scrollIntoView({ behavior: 'smooth', block: 'center' });
    setTimeout(() => row.classList.remove('order-row-just-saved'), 4000);
  }
}

function _sanitizeResultForSave(result) {
  if (!result || typeof result !== "object") return {};
  let clean;
  try {
    clean = JSON.parse(JSON.stringify(result));
  } catch (_) {
    clean = { ...result };
  }
  delete clean._hai_pdf;
  delete clean.source_path;
  delete clean._wald_image;
  if (currentJobId && !clean.job_id) clean.job_id = currentJobId;
  return clean;
}

function _formatSaveErrorDetail(err) {
  if (!err) return "Save failed";
  if (typeof err === "string") return err;
  if (Array.isArray(err.detail)) {
    return err.detail.map(d => d.msg || JSON.stringify(d)).join("; ");
  }
  if (err.detail != null) {
    return typeof err.detail === "string" ? err.detail : JSON.stringify(err.detail);
  }
  return err.message || "Save failed";
}

function _enableSaveDbButton() {
  const btn = document.getElementById("saveDbBtn");
  if (!btn) return;
  btn.type = "button";
  // Use aria-disabled (not the disabled attribute) so clicks still fire and can show a toast.
  const canSave = !!(currentJobId && currentResult);
  btn.disabled = false;
  btn.setAttribute("aria-disabled", canSave ? "false" : "true");
  btn.classList.toggle("is-disabled", !canSave);
  if (canSave && btn.classList.contains("saved")) {
    // keep "saved" label after a successful save until next OCR
  } else if (!btn.classList.contains("saved")) {
    btn.textContent = "DBに保存";
  }
}

/**
 * Persist current OCR result to MySQL.
 * @param {{ navigate?: boolean, silent?: boolean }} opts
 * @returns {Promise<object|null>} saved payload or null
 */
async function saveCurrentResultToDb(opts = {}) {
  const { navigate = true, silent = false } = opts;
  const btn = document.getElementById("saveDbBtn");

  if (!currentResult || !currentJobId) {
    if (!silent) showToast("保存するOCR結果がありません。先に OCR を実行してください。", true);
    return null;
  }

  try {
    currentResult = _applyOpenXlsEditsToResult({ ...currentResult });
  } catch (e) {
    console.warn("apply xls edits before save failed", e);
  }

  const resolvedCid = _resolveSaveClientId(currentResult);
  if (!resolvedCid || !(resolvedCid > 0)) {
    if (!silent) {
      showToast("取引先 (Client) を選択してから DB に保存してください（必須）", true);
      document.getElementById("uploadClientSelect")?.focus();
    }
    return null;
  }

  if (btn) {
    btn.setAttribute("aria-disabled", "true");
    btn.classList.add("is-disabled");
    btn.textContent = "保存中…";
  }

  const filename = (selectedFile && selectedFile.name) || currentResult.filename || "unknown";
  if (!currentResult.client || Number(currentResult.client.id) !== Number(resolvedCid)) {
    const picked = (_xlsAllClients || []).find(c => String(c.id) === String(resolvedCid));
    if (picked) currentResult.client = { ...picked };
  }
  if (_isNanohanaClient(currentResult.client) && Array.isArray(currentResult.nanohana_extracted_rows)) {
    currentResult = {
      ...currentResult,
      nanohana_extracted_rows: currentResult.nanohana_extracted_rows.map(row => {
        const r = { ...row };
        delete r["特価"];
        delete r["入数"];
        return r;
      }),
    };
  }

  const payload = {
    filename,
    engine: selectedEngine,
    client_id: Number(resolvedCid),
    result: _sanitizeResultForSave(currentResult),
  };

  async function doSave(base) {
    return fetch(`${base}/api/ocr/save/${encodeURIComponent(currentJobId)}`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  try {
    let r = await doSave(API_BASE);

    if (r && r.status === 503) {
      if (btn) btn.textContent = "再接続中…";
      const reconResp = await fetch(`${API_BASE}/api/db/reconnect`, {
        method: "POST",
        credentials: "same-origin",
      }).catch(() => null);
      if (reconResp && reconResp.ok) {
        const recon = await reconResp.json().catch(() => null);
        if (recon?.connected) {
          if (btn) btn.textContent = "保存中…";
          r = await doSave(API_BASE);
        }
      }
      if (r && r.status === 503) {
        const altBase = window.location.origin.replace(/:808\d$/, ":8081");
        if (altBase !== window.location.origin && altBase !== API_BASE) {
          if (btn) btn.textContent = "別サーバー…";
          const r2 = await doSave(altBase).catch(() => null);
          if (r2) r = r2;
        }
      }
    }

    if (!r) throw new Error("サーバーに接続できません");
    if (!r.ok) {
      const err = await r.json().catch(() => ({ detail: r.statusText || String(r.status) }));
      throw new Error(_formatSaveErrorDetail(err));
    }

    const saved = await r.json();
    if (saved.client) currentResult.client = saved.client;
    if (saved.job_id) {
      currentJobId = saved.job_id;
      if (currentResult) currentResult.job_id = saved.job_id;
    }
    if (typeof _markXlsDirty === "function") _markXlsDirty(false);

    if (btn) {
      btn.classList.add("saved");
      btn.textContent = "保存済み ✓";
    }
    if (!silent) {
      const clientTxt = saved.client
        ? ` → ${saved.client.name_ja}${saved.client.name_en ? " / " + saved.client.name_en : ""}`
        : "";
      showToast(`「${saved.filename}」をDBに保存しました${clientTxt}`, false, 4500);
    }

    try {
      if (typeof window._onJobSaved === "function") window._onJobSaved(saved, currentResult);
    } catch (e) {
      console.warn("onJobSaved failed", e);
    }
    if (navigate) {
      try {
        await _goToOrderListAfterSave(saved.job_id);
      } catch (navErr) {
        console.warn("post-save navigation failed", navErr);
        if (!silent) showToast("DB保存は完了しました。発注一覧を手動で開いてください。", false, 5000);
      }
    }
    return saved;
  } catch (err) {
    console.error("saveCurrentResultToDb failed", err);
    if (btn) {
      btn.classList.remove("saved");
      btn.textContent = "DBに保存";
    }
    if (!silent) {
      showToast("保存に失敗しました: " + (err && err.message ? err.message : err), true, 7000);
    }
    return null;
  } finally {
    _enableSaveDbButton();
  }
}

// Event delegation — survives DOM refreshes / cached partial loads.
document.addEventListener("click", async (ev) => {
  const btn = ev.target && ev.target.closest && ev.target.closest("#saveDbBtn");
  if (!btn) return;
  ev.preventDefault();
  ev.stopPropagation();
  if (btn.getAttribute("aria-disabled") === "true" && !(currentJobId && currentResult)) {
    showToast("保存するOCR結果がありません。先に OCR を実行してください。", true);
    return;
  }
  await saveCurrentResultToDb({ navigate: true, silent: false });
});
const _saveDbBtnEl = document.getElementById("saveDbBtn");
if (_saveDbBtnEl) {
  _saveDbBtnEl.type = "button";
  _saveDbBtnEl.disabled = false;
  _enableSaveDbButton();
}

document.getElementById("copyBtn").addEventListener("click", () => {
  if (!currentResult) { showToast("No results yet."); return; }
  navigator.clipboard.writeText(currentResult.fused_text || "").then(
    () => showToast("Text copied to clipboard."),
    () => showToast("Clipboard blocked — please copy manually.", true)
  );
});

// ── Download dropdown ─────────────────────────────────────────
(function initDownloadDropdown() {
  const toggle = document.getElementById("dlToggle");
  const menu   = document.getElementById("dlMenu");
  if (!toggle || !menu) return;

  toggle.addEventListener("click", e => {
    e.stopPropagation();
    if (!currentResult) { showToast("No results yet."); return; }
    menu.classList.toggle("hidden");
  });

  document.addEventListener("click", () => menu.classList.add("hidden"));

  menu.querySelectorAll(".dl-item").forEach(btn => {
    btn.addEventListener("click", () => {
      menu.classList.add("hidden");
      if (!currentResult) return;
      const fmt      = btn.dataset.fmt;
      const baseName = (currentResult.filename || "ocr-result").replace(/\.[^.]+$/, "");
      let content, mime, ext;

      if (fmt === "txt") {
        content = currentResult.fused_text || currentResult.text || "";
        mime    = "text/plain";
        ext     = "txt";
      } else if (fmt === "md") {
        const md = currentResult.docling?.markdown
                || currentResult.deepseek?.markdown
                || currentResult.fused_text
                || "";
        content = md;
        mime    = "text/markdown";
        ext     = "md";
      } else if (fmt === "json") {
        content = JSON.stringify(currentResult, null, 2);
        mime    = "application/json";
        ext     = "json";
      } else if (fmt === "csv") {
        // Reuse the same CSV text already rendered in the tab
        const csvEl = document.getElementById("csvOutput");
        content = csvEl ? csvEl.textContent : (currentResult.fused_text || "");
        ext  = "csv";
        mime = "text/csv";
      }

      const blob = new Blob([content], { type: mime + ";charset=utf-8" });
      const url  = URL.createObjectURL(blob);
      const a    = Object.assign(document.createElement("a"), { href: url, download: `${baseName}.${ext}` });
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(url);
      showToast(`Downloaded as ${baseName}.${ext}`);
    });
  });
})();

// Toast
let toastTimer = null;
function showToast(msg, isErr = false, duration = 3500) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.toggle("toast-err", !!isErr);
  el.style.background = "";
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), duration);
}

function showConfirmToast(message, opts = {}) {
  const {
    confirmText = "削除する",
    cancelText = "キャンセル",
    danger = true,
  } = opts;
  return new Promise((resolve) => {
    let container = document.getElementById("confirmToastContainer");
    if (!container) {
      container = document.createElement("div");
      container.id = "confirmToastContainer";
      container.className = "confirm-toast-container";
      document.body.appendChild(container);
    }
    container.innerHTML = "";

    const card = document.createElement("div");
    card.className = "confirm-toast" + (danger ? "" : " primary");
    card.setAttribute("role", "alertdialog");

    const body = document.createElement("div");
    body.className = "confirm-toast-body";

    const icon = document.createElement("div");
    icon.className = "confirm-toast-icon";
    icon.textContent = danger ? "🗑" : "⚠";

    const msgEl = document.createElement("div");
    msgEl.className = "confirm-toast-msg";
    msgEl.textContent = message;

    body.appendChild(icon);
    body.appendChild(msgEl);

    const actions = document.createElement("div");
    actions.className = "confirm-toast-actions";

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "confirm-toast-btn cancel";
    cancelBtn.textContent = cancelText;

    const okBtn = document.createElement("button");
    okBtn.type = "button";
    okBtn.className = "confirm-toast-btn ok";
    okBtn.textContent = confirmText;

    actions.appendChild(cancelBtn);
    actions.appendChild(okBtn);
    card.appendChild(body);
    card.appendChild(actions);
    container.appendChild(card);

    let settled = false;
    function finish(result) {
      if (settled) return;
      settled = true;
      document.removeEventListener("keydown", onKey);
      card.remove();
      resolve(result);
    }
    function onKey(e) {
      if (e.key === "Escape") finish(false);
    }
    document.addEventListener("keydown", onKey);
    cancelBtn.addEventListener("click", () => finish(false));
    okBtn.addEventListener("click", () => finish(true));
    cancelBtn.focus();
  });
}

function esc(s) {
  if (s == null) return "";
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;")
    .replace(/`/g, "&#96;");
}


// ── DB fetch helper — tries primary server, falls back to :8081 if DB unavailable ──
function _altDbBase() {
  return window.location.origin.replace(/:808\d$/, ':8081');
}
async function dbFetch(path, opts) {
  let r = await fetch(`${API_BASE}${path}`, opts).catch(() => null);
  if (!r || !r.ok) {
    const r2 = await fetch(`${_altDbBase()}${path}`, opts).catch(() => null);
    if (r2 && r2.ok) return r2;
  }
  return r;
}

// ============================================================
// MySQL History panel
// ============================================================
(async function initHistory() {
  const statusEl     = document.getElementById('dbStatus');
  const bodyEl       = document.getElementById('historyBody');
  const refreshBtn   = document.getElementById('refreshHistoryBtn');
  const clientFilter = document.getElementById('historyClientFilter');

  async function checkDb() {
    try {
      let r = await fetch(`${API_BASE}/api/health`).catch(() => null);
      let j = r ? await r.json().catch(() => null) : null;
      if (!j || j.database !== 'connected') {
        const r2 = await fetch(`${_altDbBase()}/api/health`).catch(() => null);
        const j2 = r2 ? await r2.json().catch(() => null) : null;
        if (j2 && j2.database === 'connected') j = j2;
      }
      if (statusEl) {
        statusEl.textContent = (j && j.database === 'connected') ? '🟢 MySQL' : '🔴 No DB';
      }
    } catch { if (statusEl) statusEl.textContent = '🔴 No DB'; }
  }

  async function loadClients() {
    if (!clientFilter) return;
    const prev = clientFilter.value;
    try {
      const r = await dbFetch('/api/db/clients');
      if (!r || !r.ok) return;
      const clients = await r.json();
      clientFilter.innerHTML =
        '<option value="">All Clients</option>' +
        clients.map(c =>
          `<option value="${c.id}">${esc(c.name_ja)} / ${esc(c.name_en)} (${c.total_jobs || 0})</option>`
        ).join('');
      if (prev) clientFilter.value = prev;
    } catch { /* ignore when DB unavailable */ }
  }

  async function loadHistory() {
    if (!bodyEl) return;
    bodyEl.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--muted)">Loading…</td></tr>';
    try {
      const cid = clientFilter && clientFilter.value ? `&client_id=${encodeURIComponent(clientFilter.value)}` : '';
      const r = await dbFetch(`/api/db/jobs?limit=50${cid}`);
      if (!r || !r.ok) {
        bodyEl.innerHTML = '<tr><td colspan="7" style="text-align:center;color:#cb2431">Database not connected</td></tr>';
        return;
      }
      const rows = await r.json();
      if (!rows.length) {
        bodyEl.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--muted)">解析履歴はありません</td></tr>';
        return;
      }
      const histStatusLabels = { done: '完了', error: 'エラー', processing: '処理中', queued: '待機中' };
      bodyEl.innerHTML = rows.map(j => {
        const clientLabel = j.client_name_ja
          ? `${esc(j.client_name_ja)}${j.client_name_en ? ` (${esc(j.client_name_en)})` : ''}`
          : '—';
        const stLabel = histStatusLabels[j.status] || esc(j.status);
        return `
        <tr data-job-id="${esc(j.job_id)}">
          <td style="text-align:center"><input type="checkbox" class="job-chk" data-job-id="${esc(j.job_id)}"></td>
          <td title="${esc(j.filename)}">${esc(j.filename)}</td>
          <td title="${clientLabel}">${clientLabel}</td>
          <td>${esc(j.engine_requested)}</td>
          <td><span class="status-${esc(j.status)}">${stLabel}</span></td>
          <td>${(j.confidence_avg != null && j.confidence_avg > 0.001) ? (j.confidence_avg * 100).toFixed(1) + '%' : '—'}</td>
          <td>${j.processing_time_s != null ? j.processing_time_s : '—'}</td>
          <td>${j.created_at ? esc(j.created_at.replace('T',' ').slice(0,19)) : '—'}</td>
          <td><button class="del-job-btn" data-job-id="${esc(j.job_id)}" title="この履歴を削除">🗑</button></td>
        </tr>`;
      }).join('');

      // Select-all checkbox
      const selectAll = document.getElementById('selectAllJobs');
      if (selectAll) {
        selectAll.checked = false;
        selectAll.addEventListener('change', () => {
          bodyEl.querySelectorAll('.job-chk').forEach(chk => { chk.checked = selectAll.checked; });
          updateBulkBar();
        });
      }

      // Per-row checkboxes → update bulk bar
      bodyEl.querySelectorAll('.job-chk').forEach(chk => {
        chk.addEventListener('change', updateBulkBar);
      });

      // Wire single delete buttons
      bodyEl.querySelectorAll('.del-job-btn').forEach(btn => {
        btn.addEventListener('click', async () => {
          const jobId = btn.dataset.jobId;
          if (!(await showConfirmToast('この解析履歴を削除しますか？'))) return;
          btn.disabled = true;
          try {
            const r = await dbFetch(`/api/db/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' });
            if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
            const row = btn.closest('tr');
            if (row) row.remove();
            if (!bodyEl.querySelector('tr[data-job-id]')) {
              bodyEl.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--muted)">解析履歴はありません</td></tr>';
            }
            updateBulkBar();
            showToast('解析履歴を削除しました');
          } catch (e) {
            btn.disabled = false;
            showToast('削除に失敗しました: ' + e.message, true);
          }
        });
      });
    } catch (e) {
      bodyEl.innerHTML = `<tr><td colspan="7" style="text-align:center;color:#cb2431">エラー: ${esc(e.message)}</td></tr>`;
    }
  }

  await checkDb();
  await loadClients();
  await loadHistory();
  if (refreshBtn) refreshBtn.addEventListener('click', () => { loadClients(); loadHistory(); });
  if (clientFilter) clientFilter.addEventListener('change', loadHistory);

  // Bulk-delete bar helpers
  const bulkBar = document.getElementById('bulkBar');
  const bulkCount = document.getElementById('bulkCount');
  const bulkDeleteBtn = document.getElementById('bulkDeleteBtn');
  const bulkCancelBtn = document.getElementById('bulkCancelBtn');

  function getCheckedIds() {
    return Array.from(bodyEl.querySelectorAll('.job-chk:checked')).map(c => c.dataset.jobId);
  }

  function updateBulkBar() {
    const ids = getCheckedIds();
    if (!bulkBar) return;
    if (ids.length > 0) {
      bulkBar.classList.remove('hidden');
      if (bulkCount) bulkCount.textContent = ids.length + ' 件選択中';
    } else {
      bulkBar.classList.add('hidden');
    }
    const allChks = bodyEl.querySelectorAll('.job-chk');
    const selectAll = document.getElementById('selectAllJobs');
    if (selectAll && allChks.length > 0) {
      selectAll.checked = ids.length === allChks.length;
      selectAll.indeterminate = ids.length > 0 && ids.length < allChks.length;
    }
  }

  if (bulkCancelBtn) {
    bulkCancelBtn.addEventListener('click', () => {
      bodyEl.querySelectorAll('.job-chk').forEach(c => { c.checked = false; });
      const selectAll = document.getElementById('selectAllJobs');
      if (selectAll) { selectAll.checked = false; selectAll.indeterminate = false; }
      updateBulkBar();
    });
  }

  if (bulkDeleteBtn) {
    bulkDeleteBtn.addEventListener('click', async () => {
      const ids = getCheckedIds();
      if (!ids.length) return;
      if (!(await showConfirmToast(`${ids.length} 件の解析履歴を削除しますか？\nこの操作は元に戻せません。`))) return;
      bulkDeleteBtn.disabled = true;
      try {
        const r = await dbFetch('/api/db/jobs/bulk-delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ job_ids: ids }),
        });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
        const { deleted } = await r.json();
        ids.forEach(id => {
          const row = bodyEl.querySelector(`tr[data-job-id="${id}"]`);
          if (row) row.remove();
        });
        if (!bodyEl.querySelector('tr[data-job-id]')) {
          bodyEl.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--muted)">No jobs yet</td></tr>';
        }
        updateBulkBar();
        showToast(`${deleted} job(s) deleted.`);
      } catch (e) {
        showToast('Bulk delete failed: ' + e.message, true);
      }
      bulkDeleteBtn.disabled = false;
    });
  }

  // Auto-refresh history when a job is saved to MySQL.
  // Navigation to 発注一覧 is handled by the Save button (no forced today-order jump / reload).
  const origSavedHandler = window._onJobSaved;
  window._onJobSaved = function(saved, ocrResult) {
    if (origSavedHandler) origSavedHandler(saved, ocrResult);
    setTimeout(() => { loadClients(); loadHistory(); }, 250);
  };
})();

/* ═══════════════════════════════════════════════════════════
   Authentication Guard, User Badge, Change Password & Logout
═══════════════════════════════════════════════════════════ */
(function initAuthModule() {
  // Redirect to /login on any 401 response from API endpoints
  const nativeFetch = window.fetch.bind(window);
  let _redirectingToLogin = false;
  window.fetch = async function(input, init) {
    const url = typeof input === "string" ? input : (input && input.url) || "";
    const res = await nativeFetch(input, init);
    if (res.status === 401 && !url.includes("/api/auth/login") && !_redirectingToLogin) {
      _redirectingToLogin = true;
      window.location.replace("/login");
    }
    return res;
  };

  async function loadCurrentUser() {
    try {
      const res = await nativeFetch("/api/auth/me", { credentials: "same-origin" });
      if (res.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!res.ok) return;
      const data = await res.json();
      const user = data && data.user;
      if (!user) return;
      const nameEl = document.getElementById("sidebarUserName");
      const roleEl = document.getElementById("sidebarUserRole");
      const avatarEl = document.getElementById("sidebarUserAvatar");
      const display = user.display_name || user.username || "User";
      if (nameEl) nameEl.textContent = display;
      if (roleEl) roleEl.textContent = user.role || "user";
      if (avatarEl) avatarEl.textContent = display.trim().charAt(0).toUpperCase() || "U";
      const settingsBtn = document.getElementById("openSettingsBtn");
      if (settingsBtn && user.role === "admin") {
        settingsBtn.style.display = "";
      }
    } catch (_) {
      // Ignore transient network errors on initial user badge load
    }
  }

  function setupAuthControls() {
    const logoutBtn = document.getElementById("logoutBtn");
    if (logoutBtn) {
      logoutBtn.addEventListener("click", async () => {
        logoutBtn.disabled = true;
        try {
          await nativeFetch("/api/auth/logout", {
            method: "POST",
            credentials: "same-origin",
          });
        } catch (_) {
          // Proceed to login even if logout request fails
        }
        window.location.replace("/login");
      });
    }

    const backdrop = document.getElementById("changePwModalBackdrop");
    const openBtn = document.getElementById("openChangePwBtn");
    const cancelBtn = document.getElementById("cpCancelBtn");
    const saveBtn = document.getElementById("cpSaveBtn");
    const curInput = document.getElementById("cpCurrentPw");
    const newInput = document.getElementById("cpNewPw");
    const confirmInput = document.getElementById("cpConfirmPw");
    const errBox = document.getElementById("cpError");

    function showErr(msg) {
      if (!errBox) return;
      if (!msg) {
        errBox.style.display = "none";
        errBox.textContent = "";
      } else {
        errBox.textContent = msg;
        errBox.style.display = "block";
      }
    }

    function openModal() {
      if (!backdrop) return;
      if (curInput) curInput.value = "";
      if (newInput) newInput.value = "";
      if (confirmInput) confirmInput.value = "";
      showErr("");
      backdrop.classList.remove("hidden");
      if (curInput) curInput.focus();
    }

    function closeModal() {
      if (!backdrop) return;
      backdrop.classList.add("hidden");
      showErr("");
    }

    if (openBtn) openBtn.addEventListener("click", openModal);
    if (cancelBtn) cancelBtn.addEventListener("click", closeModal);
    if (backdrop) {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) closeModal();
      });
    }

    if (saveBtn) {
      saveBtn.addEventListener("click", async () => {
        const curPw = curInput ? curInput.value : "";
        const newPw = newInput ? newInput.value : "";
        const confirmPw = confirmInput ? confirmInput.value : "";

        if (!curPw || !newPw || !confirmPw) {
          showErr("All password fields are required.");
          return;
        }
        if (newPw.length < 8) {
          showErr("New password must be at least 8 characters.");
          return;
        }
        if (newPw !== confirmPw) {
          showErr("New passwords do not match.");
          return;
        }

        saveBtn.disabled = true;
        showErr("");
        try {
          const res = await nativeFetch("/api/auth/change-password", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ current_password: curPw, new_password: newPw }),
          });
          const body = await res.json().catch(() => ({}));
          if (!res.ok) {
            showErr(body.detail || "Failed to update password.");
            saveBtn.disabled = false;
            return;
          }
          closeModal();
          window.location.replace("/login");
        } catch (_) {
          showErr("Network error while updating password.");
        } finally {
          saveBtn.disabled = false;
        }
      });
    }

    // Admin System Settings Modal (tabs: general + order share API)
    const sBackdrop = document.getElementById("settingsModalBackdrop");
    const sOpenBtn = document.getElementById("openSettingsBtn");
    const sCancelBtn = document.getElementById("settingsCancelBtn");
    const sCloseBtn = document.getElementById("settingsCloseBtn");
    const sSaveBtn = document.getElementById("settingsSaveBtn");
    const sList = document.getElementById("settingsList");
    const sErr = document.getElementById("settingsError");
    const SHARE_KEYS = new Set([
      "order_share_enabled",
      "order_share_api_key",
      "order_share_clients",
      "order_share_cors_origins",
      "order_share_allow_read",
      "order_share_allow_create",
      "order_share_allow_update",
      "order_share_allow_delete",
    ]);
    const SETTING_LABELS = {
      session_ttl_seconds: "セッション有効期限",
      login_max_attempts: "ログイン失敗上限",
      login_lockout_minutes: "ロックアウト時間",
      login_rate_limit_per_min: "ログイン試行レート",
      max_file_size_mb: "最大アップロードサイズ",
      max_queued_jobs: "OCRキュー上限",
      ocr_api_key: "OCR / 管理 API Key",
      cors_origins: "アプリ CORS オリジン",
    };
    const CAT_LABELS = {
      security: "セキュリティ",
      ocr: "OCR",
      network: "ネットワーク",
      share: "データ共有",
      general: "一般",
    };
    let _settingsCache = [];
    let _shareClientsList = [];

    function showSettingsErr(msg) {
      if (!sErr) return;
      if (!msg) {
        sErr.style.display = "none";
        sErr.textContent = "";
      } else {
        sErr.textContent = msg;
        sErr.style.display = "block";
      }
    }

    function setSettingsTab(tab) {
      document.querySelectorAll(".settings-tab").forEach((btn) => {
        const on = btn.dataset.settingsTab === tab;
        btn.classList.toggle("active", on);
        btn.setAttribute("aria-selected", on ? "true" : "false");
      });
      document.querySelectorAll(".settings-panel").forEach((panel) => {
        panel.classList.toggle("hidden", panel.dataset.panel !== tab);
      });
    }

    function _settingByKey(key) {
      return (_settingsCache || []).find((s) => s.setting_key === key) || null;
    }

    function _fillSharePanel() {
      const enabledEl = document.getElementById("orderShareEnabled");
      const enabledLabel = document.getElementById("orderShareEnabledLabel");
      const keyEl = document.getElementById("orderShareApiKey");
      const clientsEl = document.getElementById("orderShareClients");
      const corsEl = document.getElementById("orderShareCors");
      const en = _settingByKey("order_share_enabled");
      const key = _settingByKey("order_share_api_key");
      const clients = _settingByKey("order_share_clients");
      const cors = _settingByKey("order_share_cors_origins");
      const on = String(en?.setting_value || "0").trim() === "1";
      if (enabledEl) enabledEl.checked = on;
      if (enabledLabel) {
        enabledLabel.textContent = on ? "ON" : "OFF";
        enabledLabel.style.color = on ? "#2563eb" : "#64748b";
      }
      if (keyEl) {
        keyEl.type = "password";
        keyEl.value = key?.has_value ? "••••••••" : "";
        keyEl.placeholder = key?.has_value
          ? "設定済み — 変更する場合のみ入力"
          : "未設定 — 「キーを生成」で作成";
      }
      if (clientsEl) clientsEl.value = clients?.setting_value || "*";
      if (corsEl) corsEl.value = cors?.setting_value || "*";
      const flagMap = [
        ["orderShareAllowRead", "order_share_allow_read", "1"],
        ["orderShareAllowCreate", "order_share_allow_create", "0"],
        ["orderShareAllowUpdate", "order_share_allow_update", "0"],
        ["orderShareAllowDelete", "order_share_allow_delete", "0"],
      ];
      flagMap.forEach(([elId, keyName, def]) => {
        const el = document.getElementById(elId);
        const row = _settingByKey(keyName);
        const raw = String(row?.setting_value ?? def).trim();
        if (el) el.checked = raw === "1" || raw.toLowerCase() === "true";
      });
      _renderShareClientChips();
      _updateShareCurl();
      const fresh = document.getElementById("orderShareFreshKeyWrap");
      if (fresh) fresh.classList.add("hidden");
    }

    function _renderShareClientChips() {
      const wrap = document.getElementById("orderShareClientChips");
      const clientsEl = document.getElementById("orderShareClients");
      if (!wrap) return;
      wrap.innerHTML = "";
      const current = String(clientsEl?.value || "*").trim();
      const selected = current === "*"
        ? new Set(["*"])
        : new Set(current.split(",").map((s) => s.trim()).filter(Boolean));
      const allBtn = document.createElement("button");
      allBtn.type = "button";
      allBtn.className = "share-chip" + (selected.has("*") ? " active" : "");
      allBtn.textContent = "すべて (*)";
      allBtn.addEventListener("click", () => {
        if (clientsEl) clientsEl.value = "*";
        _renderShareClientChips();
        _updateShareCurl();
      });
      wrap.appendChild(allBtn);
      (_shareClientsList || []).forEach((c) => {
        const code = c.code || "";
        if (!code) return;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "share-chip" + (!selected.has("*") && selected.has(code) ? " active" : "");
        btn.textContent = code;
        btn.title = c.name_ja || code;
        btn.addEventListener("click", () => {
          if (!clientsEl) return;
          let set = new Set(
            String(clientsEl.value || "")
              .split(",")
              .map((s) => s.trim())
              .filter((s) => s && s !== "*")
          );
          if (set.has(code)) set.delete(code);
          else set.add(code);
          clientsEl.value = set.size ? Array.from(set).join(",") : "*";
          _renderShareClientChips();
          _updateShareCurl();
        });
        wrap.appendChild(btn);
      });
    }

    function _updateShareCurl() {
      const sample = document.getElementById("shareCurlSample");
      if (!sample) return;
      const origin = window.location.origin;
      const clientsEl = document.getElementById("orderShareClients");
      const raw = String(clientsEl?.value || "*").trim();
      const code = raw === "*" || !raw
        ? ((_shareClientsList[0] && _shareClientsList[0].code) || "haibukiya")
        : raw.split(",")[0].trim();
      sample.textContent =
        `# all clients\n` +
        `curl -s "${origin}/api/share/v1/order-items?status=all&limit_per_client=500" \\\n` +
        `  -H "X-API-Key: YOUR_SHARE_API_KEY"\n\n` +
        `# one client\n` +
        `curl -s "${origin}/api/share/v1/order-items/${code}?status=all&limit=100" \\\n` +
        `  -H "X-API-Key: YOUR_SHARE_API_KEY"`;
    }

    function _renderGeneralSettings(items) {
      if (!sList) return;
      sList.innerHTML = "";
      const groups = {};
      items.forEach((item) => {
        if (SHARE_KEYS.has(item.setting_key)) return;
        const cat = item.category || "general";
        if (!groups[cat]) groups[cat] = [];
        groups[cat].push(item);
      });
      Object.keys(groups).sort().forEach((cat) => {
        const group = document.createElement("div");
        group.className = "settings-group";
        const title = document.createElement("div");
        title.className = "settings-group-title";
        title.innerHTML = `<span>${CAT_LABELS[cat] || cat}</span>`;
        const catSpan = document.createElement("span");
        catSpan.className = `settings-item-cat cat-${cat}`;
        catSpan.textContent = cat;
        title.appendChild(catSpan);
        group.appendChild(title);

        groups[cat].forEach((item) => {
          const wrap = document.createElement("div");
          wrap.className = "settings-item";
          const head = document.createElement("div");
          head.className = "settings-item-head";
          const label = document.createElement("span");
          label.className = "settings-item-label";
          label.textContent = SETTING_LABELS[item.setting_key] || item.setting_key;
          const keySpan = document.createElement("span");
          keySpan.className = "settings-item-key";
          keySpan.textContent = item.setting_key;
          head.appendChild(label);
          head.appendChild(keySpan);

          const desc = document.createElement("div");
          desc.className = "settings-item-desc";
          desc.textContent = item.description || "";

          const input = document.createElement("input");
          input.className = "modal-input settings-input";
          input.dataset.settingKey = item.setting_key;
          input.type = item.value_type === "int" ? "number" : (item.is_secret ? "password" : "text");
          input.value = item.setting_value || "";
          if (item.is_secret) {
            input.placeholder = "未設定 (変更する場合のみ入力)";
          }

          wrap.appendChild(head);
          wrap.appendChild(desc);
          wrap.appendChild(input);
          group.appendChild(wrap);
        });
        sList.appendChild(group);
      });
    }

    async function openSettingsModal() {
      if (!sBackdrop || !sList) return;
      showSettingsErr("");
      setSettingsTab("general");
      sList.innerHTML = '<div style="color:#64748b;font-size:13px;">読み込み中...</div>';
      sBackdrop.classList.remove("hidden");
      try {
        const [res, clientsRes] = await Promise.all([
          nativeFetch("/api/settings", { credentials: "same-origin" }),
          nativeFetch("/api/db/clients", { credentials: "same-origin" }).catch(() => null),
        ]);
        if (res.status === 401) {
          window.location.replace("/login");
          return;
        }
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showSettingsErr(data.detail || "設定の取得に失敗しました。");
          sList.innerHTML = "";
          return;
        }
        _settingsCache = data.settings || [];
        if (clientsRes && clientsRes.ok) {
          _shareClientsList = await clientsRes.json().catch(() => []);
          if (!Array.isArray(_shareClientsList)) _shareClientsList = [];
        } else {
          _shareClientsList = [];
        }
        _renderGeneralSettings(_settingsCache);
        _fillSharePanel();
      } catch (_) {
        showSettingsErr("設定の読み込み中に通信エラーが発生しました。");
        sList.innerHTML = "";
      }
    }

    function closeSettingsModal() {
      if (!sBackdrop) return;
      sBackdrop.classList.add("hidden");
      showSettingsErr("");
    }

    function collectSettingsPayload() {
      const payload = {};
      document.querySelectorAll("#settingsModalBackdrop .settings-input").forEach((inp) => {
        if (inp.dataset.settingKey) payload[inp.dataset.settingKey] = inp.value;
      });
      const enabledEl = document.getElementById("orderShareEnabled");
      if (enabledEl) payload.order_share_enabled = enabledEl.checked ? "1" : "0";
      const clientsEl = document.getElementById("orderShareClients");
      if (clientsEl) payload.order_share_clients = clientsEl.value;
      const corsEl = document.getElementById("orderShareCors");
      if (corsEl) payload.order_share_cors_origins = corsEl.value;
      const crudFlags = [
        ["orderShareAllowRead", "order_share_allow_read"],
        ["orderShareAllowCreate", "order_share_allow_create"],
        ["orderShareAllowUpdate", "order_share_allow_update"],
        ["orderShareAllowDelete", "order_share_allow_delete"],
      ];
      crudFlags.forEach(([elId, keyName]) => {
        const el = document.getElementById(elId);
        if (el) payload[keyName] = el.checked ? "1" : "0";
      });
      // Don't overwrite secret with mask placeholder
      if (payload.order_share_api_key === "••••••••") {
        delete payload.order_share_api_key;
      }
      return payload;
    }

    document.querySelectorAll(".settings-tab").forEach((btn) => {
      btn.addEventListener("click", () => setSettingsTab(btn.dataset.settingsTab));
    });

    const enabledEl = document.getElementById("orderShareEnabled");
    if (enabledEl) {
      enabledEl.addEventListener("change", () => {
        const label = document.getElementById("orderShareEnabledLabel");
        if (label) {
          label.textContent = enabledEl.checked ? "ON" : "OFF";
          label.style.color = enabledEl.checked ? "#2563eb" : "#64748b";
        }
      });
    }

    document.getElementById("orderShareRevealBtn")?.addEventListener("click", () => {
      const keyEl = document.getElementById("orderShareApiKey");
      if (!keyEl) return;
      keyEl.type = keyEl.type === "password" ? "text" : "password";
    });

    async function copyText(text) {
      try {
        await navigator.clipboard.writeText(text);
        showToast("コピーしました");
      } catch (_) {
        showToast("コピーに失敗しました", true);
      }
    }

    document.getElementById("orderShareCopyBtn")?.addEventListener("click", () => {
      const keyEl = document.getElementById("orderShareApiKey");
      const val = keyEl?.value || "";
      if (!val || val === "••••••••") {
        showToast("表示中のキーがないか、マスク状態です。生成キーをコピーしてください。", true);
        return;
      }
      copyText(val);
    });

    document.getElementById("orderShareFreshCopyBtn")?.addEventListener("click", () => {
      const el = document.getElementById("orderShareFreshKey");
      if (el?.textContent) copyText(el.textContent);
    });

    document.querySelectorAll(".share-copy-ep").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-copy-target");
        const el = id ? document.getElementById(id) : null;
        if (el) copyText(window.location.origin + el.textContent.trim());
      });
    });

    document.getElementById("orderShareGenerateBtn")?.addEventListener("click", async () => {
      if (!(await showConfirmToast("新しい共有 API キーを生成しますか？\n既存キーは無効になります。", {
        confirmText: "生成する",
        cancelText: "キャンセル",
        danger: false,
      }))) return;
      showSettingsErr("");
      try {
        const res = await nativeFetch("/api/settings/order-share/generate-key", {
          method: "POST",
          credentials: "same-origin",
        });
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          showSettingsErr(body.detail || "キー生成に失敗しました。");
          return;
        }
        const key = body.api_key || "";
        const keyEl = document.getElementById("orderShareApiKey");
        const enabled = document.getElementById("orderShareEnabled");
        const enabledLabel = document.getElementById("orderShareEnabledLabel");
        const wrap = document.getElementById("orderShareFreshKeyWrap");
        const fresh = document.getElementById("orderShareFreshKey");
        if (keyEl) {
          keyEl.type = "text";
          keyEl.value = key;
        }
        if (enabled) enabled.checked = true;
        if (enabledLabel) {
          enabledLabel.textContent = "ON";
          enabledLabel.style.color = "#2563eb";
        }
        if (wrap && fresh) {
          fresh.textContent = key;
          wrap.classList.remove("hidden");
        }
        showToast("共有 API キーを生成しました");
        _updateShareCurl();
      } catch (_) {
        showSettingsErr("キー生成中に通信エラーが発生しました。");
      }
    });

    document.getElementById("orderShareClients")?.addEventListener("input", () => {
      _renderShareClientChips();
      _updateShareCurl();
    });

    if (sOpenBtn) sOpenBtn.addEventListener("click", openSettingsModal);
    if (sCancelBtn) sCancelBtn.addEventListener("click", closeSettingsModal);
    if (sCloseBtn) sCloseBtn.addEventListener("click", closeSettingsModal);
    if (sBackdrop) {
      sBackdrop.addEventListener("click", (e) => {
        if (e.target === sBackdrop) closeSettingsModal();
      });
    }
    if (sSaveBtn) {
      sSaveBtn.addEventListener("click", async () => {
        const payload = collectSettingsPayload();
        sSaveBtn.disabled = true;
        showSettingsErr("");
        try {
          const res = await nativeFetch("/api/settings", {
            method: "PUT",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ settings: payload }),
          });
          const body = await res.json().catch(() => ({}));
          if (!res.ok) {
            showSettingsErr(body.detail || "設定の保存に失敗しました。");
            sSaveBtn.disabled = false;
            return;
          }
          showToast("設定を保存しました");
          closeSettingsModal();
        } catch (_) {
          showSettingsErr("設定の保存中に通信エラーが発生しました。");
        } finally {
          sSaveBtn.disabled = false;
        }
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      loadCurrentUser();
      setupAuthControls();
    });
  } else {
    loadCurrentUser();
    setupAuthControls();
  }
})();

