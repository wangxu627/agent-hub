(() => {
  'use strict';

  const STORAGE_KEY = 'wx_amoe_team_todo_v1';
  const OPERATOR_KEY = 'wx_amoe_current_operator';
  const COLLAPSED_KEY = 'wx_amoe_todo_collapsed_v1';

  const ACTION_META = {
    add: { label: '新建任务', color: 'tag-status-unclaimed' },
    claim: { label: '认领任务', color: 'tag-status-wx' },
    progress: { label: '执行进度', color: 'tag-status-agent' },
    comment: { label: '补充评论', color: 'tag-module' },
    edit: { label: '修改内容', color: 'tag-prio-medium' },
    complete: { label: '标注完成', color: 'tag-status-done' },
    transfer: { label: '转交任务', color: 'tag-module' },
    release: { label: '退回总表', color: 'tag-status-unclaimed' },
    reopen: { label: '重新打开', color: 'tag-prio-high' },
    delete: { label: '删除任务', color: 'tag-prio-high' },
    import: { label: '导入备份', color: 'tag-module' },
  };

  function resolveApiUrl(path) {
    return String(path || '').replace(/^\/+/, '');
  }

  function isAgentClaimedTask(t) {
    return Boolean(t && t.assignee && (t.assigneeType === 'agent' || (t.assignee !== 'WX' && t.assignee !== 'Amoe')));
  }

  const PRIORITY_LABELS = {
    high: '高优先级',
    medium: '中优先级',
    low: '低优先级',
  };

  const TASK_TYPE_LABELS = {
    task: '普通任务',
    bug: 'Bug',
  };

  const state = {
    mode: window.location.protocol === 'http:' || window.location.protocol === 'https:' ? 'server' : 'local',
    operator: localStorage.getItem(OPERATOR_KEY) === 'Amoe' ? 'Amoe' : 'WX',
    data: { version: 1, tasks: [], logs: [] },
    filters: {
      WX: 'active',
      Amoe: 'active',
      CENTER: 'all',
      CENTER_TYPE: 'all',
      centerSearch: '',
      logSearch: '',
      logActor: 'all',
      logAction: 'all',
    },
    sse: null,
    bc: typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('wx_amoe_todo_sync') : null,
    draftImages: [],
    draftAttachments: [],
    collapsedCards: loadCollapsedCards(),
    mobileCol: 'center',
  };

  function loadCollapsedCards() {
    try {
      const raw = localStorage.getItem(COLLAPSED_KEY);
      if (!raw) return new Set();
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? new Set(parsed.filter((item) => typeof item === 'string')) : new Set();
    } catch {
      return new Set();
    }
  }

  function saveCollapsedCards() {
    try {
      if (Array.isArray(state.data.tasks) && state.data.tasks.length > 0) {
        const validIds = new Set(state.data.tasks.map((t) => t.id));
        for (const key of state.collapsedCards) {
          const sep = key.indexOf(':');
          const tid = sep >= 0 ? key.slice(sep + 1) : key;
          if (!validIds.has(tid)) {
            state.collapsedCards.delete(key);
          }
        }
      }
      localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...state.collapsedCards]));
    } catch {
      // ignore storage errors
    }
  }

  function cardCollapseKey(colKey, taskId) {
    return `${colKey}:${taskId}`;
  }

  function isCardCollapsed(colKey, taskId) {
    return state.collapsedCards.has(cardCollapseKey(colKey, taskId));
  }

  function getColumnListEl(colKey) {
    if (colKey === 'CENTER') return el.listCenter;
    if (colKey === 'WX') return el.listWx;
    if (colKey === 'Amoe') return el.listAmoe;
    return null;
  }

  function updateColumnCollapseButton(colKey) {
    const btn = document.querySelector(`button[data-collapse-col="${colKey}"]`);
    const listEl = getColumnListEl(colKey);
    if (!btn || !listEl) return;
    const cards = Array.from(listEl.querySelectorAll('.task-card[data-id]'));
    if (cards.length === 0) {
      btn.disabled = true;
      btn.textContent = '▾ 全部折叠';
      btn.title = '折叠或展开本列全部卡片';
      return;
    }
    btn.disabled = false;
    const allCollapsed = cards.every((card) => card.classList.contains('is-collapsed'));
    btn.textContent = allCollapsed ? '▸ 全部展开' : '▾ 全部折叠';
    btn.title = allCollapsed ? '展开本列全部卡片' : '折叠本列全部卡片';
  }

  function toggleCardCollapse(colKey, taskId, cardEl) {
    const key = cardCollapseKey(colKey, taskId);
    const nextCollapsed = !state.collapsedCards.has(key);
    if (nextCollapsed) {
      state.collapsedCards.add(key);
    } else {
      state.collapsedCards.delete(key);
    }
    saveCollapsedCards();

    if (cardEl) {
      cardEl.classList.toggle('is-collapsed', nextCollapsed);
      const toggleBtn = cardEl.querySelector('button[data-action="toggle-collapse"]');
      if (toggleBtn) {
        toggleBtn.setAttribute('aria-expanded', String(!nextCollapsed));
        toggleBtn.title = nextCollapsed ? '展开卡片详情' : '折叠卡片详情';
        toggleBtn.textContent = nextCollapsed ? '▸ 展开' : '▾ 收起';
      }
    }
    updateColumnCollapseButton(colKey);
  }

  function toggleColumnCollapse(colKey) {
    const listEl = getColumnListEl(colKey);
    if (!listEl) return;
    const cards = Array.from(listEl.querySelectorAll('.task-card[data-id]'));
    if (cards.length === 0) return;

    const allCollapsed = cards.every((card) => card.classList.contains('is-collapsed'));
    const nextCollapsed = !allCollapsed;

    for (const card of cards) {
      const taskId = card.dataset.id;
      const key = cardCollapseKey(colKey, taskId);
      if (nextCollapsed) {
        state.collapsedCards.add(key);
      } else {
        state.collapsedCards.delete(key);
      }
      card.classList.toggle('is-collapsed', nextCollapsed);
      const toggleBtn = card.querySelector('button[data-action="toggle-collapse"]');
      if (toggleBtn) {
        toggleBtn.setAttribute('aria-expanded', String(!nextCollapsed));
        toggleBtn.title = nextCollapsed ? '展开卡片详情' : '折叠卡片详情';
        toggleBtn.textContent = nextCollapsed ? '▸ 展开' : '▾ 收起';
      }
    }
    saveCollapsedCards();
    updateColumnCollapseButton(colKey);
  }

  function buildCollapseToggleButton(colKey, taskId, collapsed) {
    return `<button type="button" class="collapse-toggle-btn" data-action="toggle-collapse" data-col="${escapeHtml(
      colKey
    )}" data-id="${escapeHtml(taskId)}" aria-expanded="${!collapsed}" title="${
      collapsed ? '展开卡片详情' : '折叠卡片详情'
    }">${collapsed ? '▸ 展开' : '▾ 收起'}</button>`;
  }

  function buildCollapsedHintsHtml(t) {
    const hints = [];
    const imgCount = Array.isArray(t.images) && t.images.length > 0 ? t.images.length : Number(t.imageCount || 0);
    const attCount =
      Array.isArray(t.attachments) && t.attachments.length > 0
        ? t.attachments.length
        : Number(t.attachmentCount || 0);
    const commentCount = Array.isArray(t.comments) ? t.comments.length : 0;
    const run = t.agentRun || {};
    const latestNeedInput = Array.isArray(t.comments)
      ? [...t.comments].reverse().find((c) => c && c.needsInput)
      : null;

    if (t.type === 'bug') {
      hints.push(`<span class="tag tag-type-bug" title="Bug 缺陷">🐞 Bug</span>`);
    }
    if (t.description) {
      hints.push(`<span class="tag tag-collapsed-hint" title="包含任务描述">📄 详情</span>`);
    }
    if (imgCount > 0) {
      hints.push(`<span class="tag tag-collapsed-hint" title="包含 ${imgCount} 张图片">🖼 ${imgCount}</span>`);
    }
    if (attCount > 0) {
      hints.push(`<span class="tag tag-collapsed-hint" title="包含 ${attCount} 个文件附件">📎 ${attCount}</span>`);
    }
    if (commentCount > 0) {
      hints.push(`<span class="tag tag-collapsed-hint" title="包含 ${commentCount} 条评论">💬 ${commentCount}</span>`);
    }
    if (t.status === 'claimed' && isAgentClaimedTask(t) && typeof run.progressPct === 'number') {
      const pct = Math.max(0, Math.min(100, run.progressPct));
      hints.push(`<span class="tag tag-collapsed-hint" title="Agent 执行进度">⚡ ${pct}%</span>`);
    }
    if (latestNeedInput && t.status !== 'completed') {
      hints.push(`<span class="tag tag-collapsed-warn" title="Agent 提问待回复">💬 需确认</span>`);
    }
    if (t.completionNote) {
      hints.push(`<span class="tag tag-collapsed-hint" title="有修改说明">📝 说明</span>`);
    }
    if (hints.length === 0) return '';
    return `<div class="task-collapsed-hints" title="点击展开查看详情">${hints.join('')}</div>`;
  }

  // DOM Elements
  const el = {
    syncBadge: document.getElementById('sync-badge'),
    syncText: document.getElementById('sync-text'),
    opBtns: document.querySelectorAll('.op-btn'),
    statTotal: document.getElementById('stat-total'),
    statUnclaimed: document.getElementById('stat-unclaimed'),
    statClaimed: document.getElementById('stat-claimed'),
    statDone: document.getElementById('stat-done'),
    logCountBadge: document.getElementById('log-count-badge'),
    tickerContent: document.getElementById('ticker-content'),
    btnTickerMore: document.getElementById('btn-ticker-more'),
    btnOpenLog: document.getElementById('btn-open-log'),
    btnAgentGuide: document.getElementById('btn-agent-guide'),
    btnBackHub: document.getElementById('btn-back-hub'),
    btnCloseLog: document.getElementById('btn-close-log'),
    logDrawer: document.getElementById('log-drawer'),
    logBackdrop: document.getElementById('log-backdrop'),
    logTimeline: document.getElementById('log-timeline'),
    logSearch: document.getElementById('log-search'),
    logFilterActor: document.getElementById('log-filter-actor'),
    logFilterAction: document.getElementById('log-filter-action'),
    btnDrawerExportMd: document.getElementById('btn-drawer-export-md'),

    btnDataMenu: document.getElementById('btn-data-menu'),
    dataMenu: document.getElementById('data-menu'),
    btnExportMd: document.getElementById('btn-export-md'),
    btnExportJson: document.getElementById('btn-export-json'),
    btnImportJson: document.getElementById('btn-import-json'),
    importFileInput: document.getElementById('import-file-input'),

    addForm: document.getElementById('add-task-form'),
    composerToggle: document.getElementById('composer-toggle'),
    inputContent: document.getElementById('input-content'),
    inputNote: document.getElementById('input-note'),
    inputType: document.getElementById('input-type'),
    inputPriority: document.getElementById('input-priority'),
    inputAgentReady: document.getElementById('input-agent-ready'),
    inputTargetAgent: document.getElementById('input-target-agent'),
    composerImages: document.getElementById('composer-images'),
    composerAttachments: document.getElementById('composer-attachments'),
    btnPasteClipboard: document.getElementById('btn-paste-clipboard'),
    btnPickImage: document.getElementById('btn-pick-image'),
    imageFileInput: document.getElementById('image-file-input'),
    btnPickFile: document.getElementById('btn-pick-file'),
    attachmentFileInput: document.getElementById('attachment-file-input'),
    overlapWarning: document.getElementById('overlap-warning'),
    centerSearch: document.getElementById('center-search'),

    listWx: document.getElementById('list-wx'),
    listCenter: document.getElementById('list-center'),
    listAmoe: document.getElementById('list-amoe'),

    wxActiveCount: document.getElementById('wx-active-count'),
    wxDoneCount: document.getElementById('wx-done-count'),
    amoeActiveCount: document.getElementById('amoe-active-count'),
    amoeDoneCount: document.getElementById('amoe-done-count'),
    centerUnclaimedCount: document.getElementById('center-unclaimed-count'),

    boardGrid: document.getElementById('board-grid'),
    mobileTabs: document.querySelectorAll('.mobile-col-tab'),
    mobileCountCenter: document.getElementById('mobile-count-center'),
    mobileCountWx: document.getElementById('mobile-count-wx'),
    mobileCountAmoe: document.getElementById('mobile-count-amoe'),

    modalBackdrop: document.getElementById('modal-backdrop'),
    modalBox: document.querySelector('#modal-backdrop .modal'),
    modalTitle: document.getElementById('modal-title'),
    modalBody: document.getElementById('modal-body'),
    btnModalClose: document.getElementById('btn-modal-close'),

    lightboxBackdrop: document.getElementById('lightbox-backdrop'),
    lightboxStage: document.getElementById('lightbox-stage'),
    lightboxImg: document.getElementById('lightbox-img'),
    lightboxCounter: document.getElementById('lightbox-counter'),
    lbPrev: document.getElementById('lb-prev'),
    lbNext: document.getElementById('lb-next'),
    lbZoomIn: document.getElementById('lb-zoom-in'),
    lbZoomOut: document.getElementById('lb-zoom-out'),
    lbZoomLabel: document.getElementById('lb-zoom-label'),
    lbFit: document.getElementById('lb-fit'),
    lbActual: document.getElementById('lb-actual'),
    lbClose: document.getElementById('lb-close'),

    toastContainer: document.getElementById('toast-container'),
  };

  function escapeHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  // Minimal, dependency-free Markdown renderer for comments and log notes.
  // All input is escaped before any tag is produced, so raw HTML can never execute.
  function renderInlineMarkdown(text) {
    const codeSpans = [];
    let out = escapeHtml(text);
    out = out.replace(/`([^`\n]+)`/g, (_m, code) => {
      codeSpans.push(code);
      return `\u0001${codeSpans.length - 1}\u0002`;
    });
    out = out.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (_m, label, href) => {
      const safeHref = /^(?:https?:\/\/|mailto:|\/|#)/i.test(href) ? href : '';
      return safeHref ? `<a href="${safeHref}" target="_blank" rel="noopener noreferrer">${label}</a>` : label;
    });
    out = out.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    out = out.replace(/__([^_\n]+)__/g, '<strong>$1</strong>');
    out = out.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    out = out.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
    out = out.replace(/\u0001(\d+)\u0002/g, (_m, idx) => `<code>${codeSpans[Number(idx)]}</code>`);
    return out;
  }

  function splitTableRow(line) {
    return line
      .trim()
      .replace(/^\|/, '')
      .replace(/\|$/, '')
      .split('|')
      .map((cell) => cell.trim());
  }

  function renderMarkdownBlocks(lines) {
    const html = [];
    let paragraph = [];
    const flushParagraph = () => {
      if (!paragraph.length) return;
      html.push(`<p>${paragraph.map(renderInlineMarkdown).join('<br>')}</p>`);
      paragraph = [];
    };

    const parseList = (start, indent) => {
      const first = lines[start].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
      if (!first || first[1].length !== indent) return null;
      const ordered = /^\d+\./.test(first[2]);
      const items = [];
      let i = start;
      while (i < lines.length) {
        const m = lines[i].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        if (!m || m[1].length < indent) break;
        if (m[1].length > indent) {
          const sub = parseList(i, m[1].length);
          if (!sub) break;
          if (items.length) items[items.length - 1] += sub.html;
          else items.push(sub.html);
          i = sub.next;
          continue;
        }
        items.push(renderInlineMarkdown(m[3]));
        i++;
      }
      const tag = ordered ? 'ol' : 'ul';
      return { html: `<${tag} class="md-list">${items.map((item) => `<li>${item}</li>`).join('')}</${tag}>`, next: i };
    };

    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) {
        flushParagraph();
        i++;
        continue;
      }

      const fence = line.match(/^\s*```([\w+-]*)\s*$/);
      if (fence) {
        flushParagraph();
        const lang = fence[1] || '';
        const code = [];
        i++;
        while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) code.push(lines[i++]);
        i++;
        html.push(
          `<pre class="md-pre"><code${lang ? ` class="lang-${escapeHtml(lang)}"` : ''}>${escapeHtml(code.join('\n'))}</code></pre>`
        );
        continue;
      }

      if (/^\s*(?:-{3,}|_{3,}|\*{3,})\s*$/.test(line)) {
        flushParagraph();
        html.push('<hr>');
        i++;
        continue;
      }

      const heading = line.match(/^(#{1,6})\s+(.+)$/);
      if (heading) {
        flushParagraph();
        html.push(`<div class="md-h md-h${heading[1].length}">${renderInlineMarkdown(heading[2])}</div>`);
        i++;
        continue;
      }

      const quote = line.match(/^\s*>\s?(.*)$/);
      if (quote) {
        flushParagraph();
        const quoted = [];
        while (i < lines.length) {
          const q = lines[i].match(/^\s*>\s?(.*)$/);
          if (!q) break;
          quoted.push(q[1]);
          i++;
        }
        html.push(`<blockquote class="md-quote">${renderMarkdownBlocks(quoted)}</blockquote>`);
        continue;
      }

      if (
        line.includes('|') &&
        lines[i + 1] &&
        /^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])
      ) {
        flushParagraph();
        const header = splitTableRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
          rows.push(splitTableRow(lines[i++]));
        }
        html.push(
          `<table class="md-table"><thead><tr>${header
            .map((cell) => `<th>${renderInlineMarkdown(cell)}</th>`)
            .join('')}</tr></thead><tbody>${rows
            .map((row) => `<tr>${header.map((_h, ci) => `<td>${renderInlineMarkdown(row[ci] || '')}</td>`).join('')}</tr>`)
            .join('')}</tbody></table>`
        );
        continue;
      }

      const listMatch = line.match(/^(\s*)([-*+]|\d+\.)\s+/);
      if (listMatch) {
        flushParagraph();
        const list = parseList(i, listMatch[1].length);
        if (list) {
          html.push(list.html);
          i = list.next;
          continue;
        }
      }

      paragraph.push(line);
      i++;
    }
    flushParagraph();
    return html.join('');
  }

  function renderMarkdown(text) {
    const source = String(text ?? '').replace(/\r\n?/g, '\n');
    if (!source.trim()) return '';
    return `<div class="md-body">${renderMarkdownBlocks(source.split('\n'))}</div>`;
  }

  function uuid() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    return 'id-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 9);
  }

  function formatTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function formatShortTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function showLoginRequiredBanner() {
    let banner = document.getElementById('todo-login-required');
    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'todo-login-required';
      banner.setAttribute('role', 'status');
      banner.textContent = '请先登录 AgentHub 后刷新访问看板';
      banner.style.cssText =
        'background:#7f1d1d;color:#fff;padding:10px 16px;text-align:center;font-weight:600;';
      const shell = document.querySelector('.app-shell');
      if (shell) shell.insertBefore(banner, shell.firstChild);
      else document.body.insertBefore(banner, document.body.firstChild);
    }
  }

  function lockOperatorLabel(name) {
    const label = String(name || '').trim();
    if (!label) return;
    state.operator = label;
    const sw = document.querySelector('.operator-switch');
    if (!sw) return;
    sw.innerHTML =
      `<span class="operator-label">当前操作人：</span>` +
      `<span class="op-btn active">${escapeHtml(label)}</span>`;
  }

  async function syncOperatorFromSession() {
    try {
      const res = await fetch('/api/auth/me', { credentials: 'same-origin', cache: 'no-store' });
      if (!res.ok) return false;
      const data = await res.json();
      const name = data && data.user && (data.user.display_name || data.user.handle);
      if (!name) return false;
      lockOperatorLabel(name);
      return true;
    } catch {
      return false;
    }
  }

  function showToast(msg, type = 'info') {
    const div = document.createElement('div');
    div.className = `toast toast-${type}`;
    div.textContent = msg;
    el.toastContainer.appendChild(div);
    setTimeout(() => {
      div.remove();
    }, 3400);
  }

  function updateSyncBadge(isLive, label) {
    el.syncBadge.classList.toggle('sync-live', isLive);
    el.syncBadge.classList.toggle('sync-local', !isLive);
    el.syncText.textContent = label;
  }

  // Local Storage Backend (Fallback when opened directly without server)
  function readLocalData() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return { version: 1, tasks: [], logs: [] };
      const parsed = JSON.parse(raw);
      return {
        version: typeof parsed.version === 'number' ? parsed.version : 1,
        tasks: Array.isArray(parsed.tasks) ? parsed.tasks : [],
        logs: Array.isArray(parsed.logs) ? parsed.logs : [],
      };
    } catch {
      return { version: 1, tasks: [], logs: [] };
    }
  }

  function writeLocalData(nextData) {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(nextData));
    if (state.bc) {
      state.bc.postMessage({ type: 'sync', data: nextData });
    }
  }

  function makeLocalLog({ actor, action, task, details }) {
    return {
      id: uuid(),
      timestamp: new Date().toISOString(),
      actor: actor || state.operator,
      action,
      taskId: task ? task.id : null,
      taskTitle: task ? task.title : '',
      moduleTag: task ? task.moduleTag || '' : '',
      details: details || '',
    };
  }

  // API / Data Abstraction
  async function apiRequest(method, path, body) {
    if (state.mode === 'server') {
      try {
        const res = await fetch(resolveApiUrl(path), {
          method,
          headers: { 'Content-Type': 'application/json' },
          body: body ? JSON.stringify(body) : undefined,
        });
        const payload = await res.json().catch(() => ({}));
        if (res.status === 401) {
          showLoginRequiredBanner();
          const synced = await syncOperatorFromSession();
          if (!synced) lockOperatorLabel('未登录');
          throw new Error(payload.error || '请先登录 AgentHub 后刷新访问看板');
        }
        if (!res.ok) {
          if (payload.state) {
            state.data = payload.state;
            renderAll();
          }
          throw new Error(payload.error || `请求失败 (${res.status})`);
        }
        if (payload.state) {
          state.data = payload.state;
          renderAll();
        }
        return payload;
      } catch (err) {
        // Fallback check if network failed on initial GET
        if (method === 'GET') {
          throw err;
        }
        throw err;
      }
    } else {
      return handleLocalMutation(method, path, body);
    }
  }

  function handleLocalMutation(method, path, body = {}) {
    const data = readLocalData();
    const actor = body.actor === 'Amoe' ? 'Amoe' : body.actor === 'WX' ? 'WX' : state.operator;

    if (method === 'POST' && path === '/api/tasks') {
      const rawTitle = String(body.title || '').trim();
      const rawDesc = String(body.description || '').trim();
      const rawNote = String(body.note || body.moduleTag || '').trim();
      const images = Array.isArray(body.images)
        ? body.images.filter((s) => typeof s === 'string' && /^data:image\//.test(s)).slice(0, 6)
        : [];
      const attachments = Array.isArray(body.attachments) ? body.attachments.slice(0, 10) : [];
      let title = rawTitle;
      if (!title) {
        if (rawNote) title = rawNote;
        else if (images.length > 0) title = `截图待办 (${images.length}张)`;
        else if (attachments.length > 0) {
          title =
            attachments.length === 1
              ? `附件待办：${attachments[0].name || '文件'}`
              : `附件待办 (${attachments.length}个文件)`;
        } else throw new Error('请输入文字、备注、图片或上传附件');
      }
      const now = new Date().toISOString();
      const task = {
        id: uuid(),
        title,
        description: rawDesc,
        moduleTag: rawNote,
        type: body.type === 'bug' ? 'bug' : 'task',
        priority: ['high', 'medium', 'low'].includes(body.priority) ? body.priority : 'medium',
        images,
        attachments,
        status: 'unclaimed',
        assignee: null,
        createdBy: actor,
        createdAt: now,
        updatedAt: now,
        claimedAt: null,
        completedAt: null,
        completedBy: null,
        completionNote: '',
      };
      data.tasks.unshift(task);
      const notePart = task.moduleTag ? ` [备注: ${task.moduleTag}]` : '';
      const imgPart = images.length > 0 ? ` [附 ${images.length} 张图片]` : '';
      const attPart = attachments.length > 0 ? ` [附 ${attachments.length} 个文件]` : '';
      data.logs.unshift(makeLocalLog({ actor, action: 'add', task, details: `新建任务${notePart}${imgPart}${attPart}` }));
      data.version += 1;
      writeLocalData(data);
      state.data = data;
      renderAll();
      return { task, state: data };
    }

    const claimMatch = path.match(/^\/api\/tasks\/([^/]+)\/claim$/);
    if (method === 'POST' && claimMatch) {
      const task = data.tasks.find((t) => t.id === claimMatch[1]);
      if (!task) throw new Error('任务不存在');
      if (task.status === 'claimed') throw new Error(`认领冲突：该任务已被 ${task.assignee} 认领处理中！`);
      if (task.status === 'completed') throw new Error('该任务已完成，请先重新打开');
      const assignee = body.assignee === 'Amoe' ? 'Amoe' : 'WX';
      const now = new Date().toISOString();
      task.status = 'claimed';
      task.assignee = assignee;
      task.claimedAt = now;
      task.updatedAt = now;
      data.logs.unshift(
        makeLocalLog({
          actor,
          action: 'claim',
          task,
          details: actor === assignee ? `${assignee} 认领了该任务` : `${actor} 将任务分配给 ${assignee}`,
        })
      );
      data.version += 1;
      writeLocalData(data);
      state.data = data;
      renderAll();
      return { task, state: data };
    }

    const completeMatch = path.match(/^\/api\/tasks\/([^/]+)\/complete$/);
    if (method === 'POST' && completeMatch) {
      const task = data.tasks.find((t) => t.id === completeMatch[1]);
      if (!task) throw new Error('任务不存在');
      if (task.status === 'completed') throw new Error('该任务已经标注完成');
      const who = body.actor || task.assignee || actor;
      const note = String(body.note || '').trim();
      const now = new Date().toISOString();
      task.status = 'completed';
      if (!task.assignee) {
        task.assignee = who;
        task.claimedAt = now;
      }
      task.completedAt = now;
      task.completedBy = who;
      task.completionNote = note;
      task.updatedAt = now;
      data.logs.unshift(
        makeLocalLog({
          actor: who,
          action: 'complete',
          task,
          details: note ? `标注完成 · 修改说明：${note}` : '标注完成',
        })
      );
      data.version += 1;
      writeLocalData(data);
      state.data = data;
      renderAll();
      return { task, state: data };
    }

    const releaseMatch = path.match(/^\/api\/tasks\/([^/]+)\/release$/);
    if (method === 'POST' && releaseMatch) {
      const task = data.tasks.find((t) => t.id === releaseMatch[1]);
      if (!task) throw new Error('任务不存在');
      if (task.status !== 'claimed') throw new Error('只能退回进行中的任务');
      const prev = task.assignee;
      const reason = String(body.reason || '').trim();
      task.status = 'unclaimed';
      task.assignee = null;
      task.claimedAt = null;
      task.updatedAt = new Date().toISOString();
      data.logs.unshift(
        makeLocalLog({
          actor,
          action: 'release',
          task,
          details: reason ? `从 ${prev} 退回总任务池 · 原因：${reason}` : `从 ${prev} 退回总任务池`,
        })
      );
      data.version += 1;
      writeLocalData(data);
      state.data = data;
      renderAll();
      return { task, state: data };
    }

    const transferMatch = path.match(/^\/api\/tasks\/([^/]+)\/transfer$/);
    if (method === 'POST' && transferMatch) {
      const task = data.tasks.find((t) => t.id === transferMatch[1]);
      if (!task) throw new Error('任务不存在');
      if (task.status !== 'claimed') throw new Error('只能转交进行中的任务');
      const target = body.target === 'Amoe' ? 'Amoe' : 'WX';
      const prev = task.assignee;
      const note = String(body.note || '').trim();
      const now = new Date().toISOString();
      task.assignee = target;
      task.claimedAt = now;
      task.updatedAt = now;
      data.logs.unshift(
        makeLocalLog({
          actor,
          action: 'transfer',
          task,
          details: note ? `从 ${prev} 转交给 ${target} · 备注：${note}` : `从 ${prev} 转交给 ${target}`,
        })
      );
      data.version += 1;
      writeLocalData(data);
      state.data = data;
      renderAll();
      return { task, state: data };
    }

    const reopenMatch = path.match(/^\/api\/tasks\/([^/]+)\/reopen$/);
    if (method === 'POST' && reopenMatch) {
      const task = data.tasks.find((t) => t.id === reopenMatch[1]);
      if (!task) throw new Error('任务不存在');
      if (task.status !== 'completed') throw new Error('只能重新打开已完成的任务');
      const toPool = Boolean(body.toPool);
      const reason = String(body.reason || '').trim();
      if (toPool || !task.assignee) {
        task.status = 'unclaimed';
        task.assignee = null;
        task.claimedAt = null;
      } else {
        task.status = 'claimed';
      }
      task.completedAt = null;
      task.completedBy = null;
      task.updatedAt = new Date().toISOString();
      const targetDesc = task.status === 'unclaimed' ? '放回总任务池' : `恢复至 ${task.assignee} 进行中`;
      data.logs.unshift(
        makeLocalLog({
          actor,
          action: 'reopen',
          task,
          details: reason ? `重新打开任务（${targetDesc}）· 原因：${reason}` : `重新打开任务（${targetDesc}）`,
        })
      );
      data.version += 1;
      writeLocalData(data);
      state.data = data;
      renderAll();
      return { task, state: data };
    }

    const patchMatch = path.match(/^\/api\/tasks\/([^/]+)$/);
    if (method === 'PATCH' && patchMatch) {
      const task = data.tasks.find((t) => t.id === patchMatch[1]);
      if (!task) throw new Error('任务不存在');
      const changes = [];
      if (body.title !== undefined) {
        const nextTitle = String(body.title).trim();
        if (!nextTitle) throw new Error('任务标题不能为空');
        if (nextTitle !== task.title) {
          changes.push(`标题「${task.title}」→「${nextTitle}」`);
          task.title = nextTitle;
        }
      }
      if (body.description !== undefined) {
        const nextDesc = String(body.description).trim();
        if (nextDesc !== task.description) {
          changes.push('更新了任务描述');
          task.description = nextDesc;
        }
      }
      if (body.moduleTag !== undefined) {
        const nextTag = String(body.moduleTag).trim();
        if (nextTag !== task.moduleTag) {
          changes.push(`模块「${task.moduleTag || '无'}」→「${nextTag || '无'}」`);
          task.moduleTag = nextTag;
        }
      }
      if (body.priority !== undefined && ['high', 'medium', 'low'].includes(body.priority)) {
        if (body.priority !== task.priority) {
          const map = { high: '高', medium: '中', low: '低' };
          changes.push(`优先级「${map[task.priority]}」→「${map[body.priority]}」`);
          task.priority = body.priority;
        }
      }
      if (body.type !== undefined && ['task', 'bug'].includes(body.type) && body.type !== (task.type || 'task')) {
        changes.push(`类型「${TASK_TYPE_LABELS[task.type || 'task']}」→「${TASK_TYPE_LABELS[body.type]}」`);
        task.type = body.type;
      }
      if (body.completionNote !== undefined) {
        const nextNote = String(body.completionNote).trim();
        if (nextNote !== task.completionNote) {
          changes.push(`修改说明更新为：${nextNote || '无'}`);
          task.completionNote = nextNote;
        }
      }
      if (Array.isArray(body.attachments)) {
        const prevAtts = Array.isArray(task.attachments) ? task.attachments : [];
        const nextAtts = body.attachments.slice(0, 10);
        if (nextAtts.length !== prevAtts.length || JSON.stringify(nextAtts.map((a) => a.id)) !== JSON.stringify(prevAtts.map((a) => a.id))) {
          changes.push(`更新了文件附件（${prevAtts.length} → ${nextAtts.length} 个）`);
          task.attachments = nextAtts;
        }
      }
      const editNote = String(body.editNote || '').trim();
      if (editNote) changes.push(`修改记录：${editNote}`);
      if (changes.length > 0) {
        task.updatedAt = new Date().toISOString();
        data.logs.unshift(makeLocalLog({ actor, action: 'edit', task, details: changes.join('；') }));
        data.version += 1;
        writeLocalData(data);
        state.data = data;
        renderAll();
      }
      return { task, state: data };
    }

    const delMatch = path.match(/^\/api\/tasks\/([^/]+)$/);
    if (method === 'DELETE' && delMatch) {
      const idx = data.tasks.findIndex((t) => t.id === delMatch[1]);
      if (idx === -1) throw new Error('任务不存在');
      const [removed] = data.tasks.splice(idx, 1);
      data.logs.unshift(
        makeLocalLog({
          actor,
          action: 'delete',
          task: removed,
          details: `删除任务（原状态：${
            removed.status === 'unclaimed'
              ? '待认领'
              : removed.status === 'claimed'
              ? `${removed.assignee} 处理中`
              : '已完成'
          }）`,
        })
      );
      data.version += 1;
      writeLocalData(data);
      state.data = data;
      renderAll();
      return { state: data };
    }

    if (method === 'POST' && path === '/api/import') {
      const incoming = body.data || body;
      if (!Array.isArray(incoming.tasks) || !Array.isArray(incoming.logs)) {
        throw new Error('导入文件格式不正确');
      }
      const next = {
        version: data.version + 1,
        tasks: incoming.tasks,
        logs: [
          makeLocalLog({
            actor,
            action: 'import',
            task: null,
            details: `导入备份数据（${incoming.tasks.length} 条任务，${incoming.logs.length} 条历史记录）`,
          }),
          ...incoming.logs,
        ],
      };
      writeLocalData(next);
      state.data = next;
      renderAll();
      return { state: next };
    }

    throw new Error('未知操作');
  }

  // Initialization & Real-Time Sync
  async function initSync() {
    if (el.btnBackHub && window.self === window.top && window.location.pathname.startsWith('/todo')) {
      el.btnBackHub.classList.remove('hidden');
    }
    if (state.mode === 'server') {
      try {
        const res = await fetch(resolveApiUrl('/api/state'), {
          cache: 'no-store',
          credentials: 'same-origin',
        });
        if (res.status === 401) {
          showLoginRequiredBanner();
          const synced = await syncOperatorFromSession();
          if (!synced) lockOperatorLabel('未登录');
          updateSyncBadge(false, '未登录');
          return;
        }
        if (!res.ok) throw new Error('Server unavailable');
        state.data = await res.json();
        await syncOperatorFromSession();
        updateSyncBadge(true, '已持久化 · 实时同步');
        connectSSE();
        renderAll();
        return;
      } catch {
        state.mode = 'local';
      }
    }

    state.data = readLocalData();
    updateSyncBadge(false, '已保存到浏览器 localStorage');
    if (state.bc) {
      state.bc.onmessage = (ev) => {
        if (ev.data && ev.data.type === 'sync') {
          state.data = ev.data.data;
          renderAll();
        }
      };
    }
    window.addEventListener('storage', (ev) => {
      if (ev.key === STORAGE_KEY) {
        state.data = readLocalData();
        renderAll();
      }
    });
    renderAll();
  }

  function connectSSE() {
    if (state.sse) {
      state.sse.close();
    }
    const es = new EventSource(resolveApiUrl('/api/events'));
    state.sse = es;
    es.addEventListener('sync', (ev) => {
      try {
        const next = JSON.parse(ev.data);
        state.data = next;
        updateSyncBadge(true, '已持久化 · 实时同步');
        renderAll();
      } catch {
        // ignore malformed frame
      }
    });
    es.onerror = () => {
      updateSyncBadge(false, '同步重连中...');
    };
  }

  // Overlap / Duplicate Detector
  function checkOverlapWarning() {
    const content = el.inputContent.value.trim().toLowerCase();
    const note = el.inputNote.value.trim().toLowerCase();
    if (!content && !note) {
      el.overlapWarning.classList.add('hidden');
      el.overlapWarning.textContent = '';
      return;
    }

    const activeTasks = state.data.tasks.filter((t) => t.status !== 'completed');
    const matches = activeTasks.filter((t) => {
      const tTitle = t.title.toLowerCase();
      const tMod = (t.moduleTag || '').toLowerCase();
      const noteMatch = note && tMod && (tMod === note || tMod.includes(note) || note.includes(tMod));
      const titleMatch =
        content.length >= 2 && (tTitle.includes(content) || content.includes(tTitle));
      return noteMatch || titleMatch;
    });

    if (matches.length === 0) {
      el.overlapWarning.classList.add('hidden');
      el.overlapWarning.textContent = '';
      return;
    }

    const sample = matches[0];
    const ownerDesc = sample.status === 'claimed' ? `正由 ${sample.assignee} 处理中` : '已在总表待认领中';
    el.overlapWarning.innerHTML = `⚠️ <strong>防重叠提醒：</strong>发现 ${matches.length} 条相似或同备注活跃任务，例如「${escapeHtml(
      sample.title
    )}」（${ownerDesc}），请确认避免重复修改。`;
    el.overlapWarning.classList.remove('hidden');
  }

  // Render Functions
  function applyMobileCol(col) {
    const allowed = ['center', 'WX', 'Amoe'];
    const next = allowed.includes(col) ? col : 'center';
    state.mobileCol = next;
    if (el.boardGrid) el.boardGrid.setAttribute('data-mobile-col', next);
    el.mobileTabs.forEach((btn) => {
      const isActive = btn.dataset.mobileCol === next;
      btn.classList.toggle('is-active', isActive);
      btn.setAttribute('aria-selected', String(isActive));
    });
  }

  function isMobileViewport() {
    return typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 767px)').matches;
  }

  function renderStats() {
    const tasks = state.data.tasks;
    const unclaimed = tasks.filter((t) => t.status === 'unclaimed').length;
    const claimed = tasks.filter((t) => t.status === 'claimed').length;
    const done = tasks.filter((t) => t.status === 'completed').length;

    el.statTotal.textContent = tasks.length;
    el.statUnclaimed.textContent = unclaimed;
    el.statClaimed.textContent = claimed;
    el.statDone.textContent = done;
    el.logCountBadge.textContent = state.data.logs.length;

    const wxActive = tasks.filter((t) => t.assignee === 'WX' && t.status === 'claimed').length;
    const wxDone = tasks.filter((t) => t.assignee === 'WX' && t.status === 'completed').length;
    el.wxActiveCount.textContent = `${wxActive} 进行中`;
    el.wxDoneCount.textContent = `${wxDone} 完成`;

    const amoeActive = tasks.filter((t) => t.assignee === 'Amoe' && t.status === 'claimed').length;
    const amoeDone = tasks.filter((t) => t.assignee === 'Amoe' && t.status === 'completed').length;
    el.amoeActiveCount.textContent = `${amoeActive} 进行中`;
    el.amoeDoneCount.textContent = `${amoeDone} 完成`;

    el.centerUnclaimedCount.textContent = `${unclaimed} 待认领`;

    if (el.mobileCountCenter) el.mobileCountCenter.textContent = unclaimed;
    if (el.mobileCountWx) el.mobileCountWx.textContent = wxActive;
    if (el.mobileCountAmoe) el.mobileCountAmoe.textContent = amoeActive;
  }

  function renderTicker() {
    const latest = state.data.logs[0];
    if (!latest) {
      el.tickerContent.textContent = '暂无修改记录，添加或认领任务后将自动记录在此。';
      return;
    }
    const meta = ACTION_META[latest.action] || { label: latest.action };
    const taskPart = latest.taskTitle ? `「${latest.taskTitle}」` : '';
    el.tickerContent.innerHTML = `<strong>${escapeHtml(latest.actor)}</strong> ${escapeHtml(
      meta.label
    )} ${escapeHtml(taskPart)} — ${escapeHtml(latest.details)} <span style="color:#94a3b8">(${formatShortTime(
      latest.timestamp
    )})</span>`;
  }

  function taskSortScore(task) {
    const statusOrder = { unclaimed: 0, claimed: 1, completed: 2 };
    const prioOrder = { high: 0, medium: 1, low: 2 };
    const sDiff = (statusOrder[task.status] ?? 9) - (statusOrder[task.status] ?? 9);
    if (sDiff !== 0) return sDiff;
    return (prioOrder[task.priority] ?? 1) - (prioOrder[task.priority] ?? 1);
  }

  function sortTasks(list) {
    return [...list].sort((a, b) => {
      const statusOrder = { unclaimed: 0, claimed: 1, completed: 2 };
      const sDiff = (statusOrder[a.status] ?? 9) - (statusOrder[b.status] ?? 9);
      if (sDiff !== 0) return sDiff;
      const prioOrder = { high: 0, medium: 1, low: 2 };
      const pDiff = (prioOrder[a.priority] ?? 1) - (prioOrder[b.priority] ?? 1);
      if (pDiff !== 0 && a.status !== 'completed') return pDiff;
      return new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime();
    });
  }

  function renderCenterColumn() {
    const filter = state.filters.CENTER;
    const kw = state.filters.centerSearch.trim().toLowerCase();

    const typeFilter = state.filters.CENTER_TYPE;
    let tasks = state.data.tasks.filter((t) => {
      if (filter === 'agent') {
        if (!isAgentClaimedTask(t) && !t.targetAgent) return false;
      } else if (filter !== 'all' && t.status !== filter) {
        return false;
      }
      if (typeFilter !== 'all' && (t.type || 'task') !== typeFilter) return false;
      if (kw) {
        const attNames = Array.isArray(t.attachments) ? t.attachments.map((a) => a.name || '').join(' ') : '';
        const typeText = t.type === 'bug' ? 'bug 缺陷' : 'task 任务';
        const hay = `${t.title} ${t.description} ${t.moduleTag} ${t.assignee || ''} ${t.targetAgent || ''} ${t.completionNote || ''} ${typeText} ${attNames}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });

    tasks = sortTasks(tasks);

    if (tasks.length === 0) {
      el.listCenter.innerHTML = `<div class="empty-state">当前筛选条件下暂无任务。<br/>可在上方输入框添加新项目或待办任务。</div>`;
      updateColumnCollapseButton('CENTER');
      return;
    }

    el.listCenter.innerHTML = tasks.map((t) => buildCenterCard(t)).join('');
    updateColumnCollapseButton('CENTER');
  }

  function buildCenterCard(t) {
    const isAgent = isAgentClaimedTask(t);
    const cardClass =
      t.status === 'unclaimed'
        ? 'is-unclaimed'
        : t.status === 'completed'
        ? 'is-completed center-locked'
        : isAgent
        ? 'is-claimed-agent center-locked'
        : t.assignee === 'WX'
        ? 'is-claimed-wx center-locked'
        : 'is-claimed-amoe center-locked';

    let statusBadge = `<span class="tag tag-status-unclaimed">待认领</span>`;
    if (t.status === 'claimed') {
      const cls = isAgent ? 'tag-status-agent' : t.assignee === 'WX' ? 'tag-status-wx' : 'tag-status-amoe';
      const icon = isAgent ? '🤖' : '🔒';
      statusBadge = `<span class="tag ${cls}">${icon} ${escapeHtml(t.assignee)} 处理中</span>`;
    } else if (t.status === 'completed') {
      statusBadge = `<span class="tag tag-status-done">✓ ${escapeHtml(t.completedBy || t.assignee)} 已完成</span>`;
    }

    const typeBadge = t.type === 'bug' ? `<span class="tag tag-type-bug" title="Bug 缺陷">🐞 Bug</span>` : '';
    const modBadge = t.moduleTag ? `<span class="tag tag-module">备注: ${escapeHtml(t.moduleTag)}</span>` : '';
    const prioBadge =
      t.priority && t.priority !== 'medium'
        ? `<span class="tag tag-prio-${t.priority}">${PRIORITY_LABELS[t.priority]}</span>`
        : '';
    const agentBadge =
      t.status === 'unclaimed'
        ? t.agentReady === false
          ? `<span class="tag tag-agent-paused">仅人工</span>`
          : t.targetAgent
          ? `<span class="tag tag-agent-ready">🤖 指定: ${escapeHtml(t.targetAgent)}</span>`
          : `<span class="tag tag-agent-ready">🤖 可接单</span>`
        : '';
    const imgsHtml = renderTaskImagesHtml(t);
    const attsHtml = renderTaskAttachmentsHtml(t);

    let lockBanner = '';
    if (t.status === 'claimed') {
      const lockCls = isAgent ? 'lock-agent' : t.assignee === 'WX' ? 'lock-wx' : 'lock-amoe';
      const lockDesc = isAgent
        ? `🤖 已由 Agent ${escapeHtml(t.assignee)} 认领执行中`
        : `🔒 已由 ${escapeHtml(t.assignee)} 认领（已锁定，避免两人重复修改）`;
      lockBanner = `<div class="lock-banner ${lockCls}"><span>${lockDesc}</span><span>${formatShortTime(t.claimedAt)}</span></div>`;
    }

    const run = t.agentRun || {};
    let agentProgressHtml = '';
    if (t.status === 'claimed' && isAgent && (run.progressMessage || typeof run.progressPct === 'number')) {
      const pct = typeof run.progressPct === 'number' ? Math.max(0, Math.min(100, run.progressPct)) : null;
      agentProgressHtml = `
        <div class="agent-progress-box">
          <div class="agent-progress-head">
            <span>⚡ ${escapeHtml(run.progressMessage || 'Agent 执行中...')}</span>
            ${pct !== null ? `<span>${pct}%</span>` : ''}
          </div>
          ${pct !== null ? `<div class="agent-progress-bar"><div class="agent-progress-fill" style="width:${pct}%"></div></div>` : ''}
        </div>
      `;
    }

    const latestNeedInput = Array.isArray(t.comments)
      ? [...t.comments].reverse().find((c) => c && c.needsInput)
      : null;
    const needsInputHtml =
      latestNeedInput && t.status !== 'completed'
        ? `<div class="agent-needs-input">💬 <strong>${escapeHtml(latestNeedInput.actor)} 提问：</strong>${escapeHtml(latestNeedInput.body)}</div>`
        : '';

    const artifactsHtml =
      Array.isArray(t.artifacts) && t.artifacts.length > 0
        ? `<div class="agent-artifacts"><strong>📦 交付产物：</strong>${t.artifacts
            .map((a) => `<span>• <code>${escapeHtml(a.value || a.label)}</code></span>`)
            .join('')}</div>`
        : '';

    const commentCount = Array.isArray(t.comments) ? t.comments.length : 0;
    const historyLabel = commentCount > 0 ? `记录/评论 (${commentCount})` : '记录';

    let actionButtons = '';
    if (t.status === 'unclaimed') {
      actionButtons = `
        <button type="button" class="act-btn claim-wx" data-action="claim" data-id="${t.id}" data-assignee="WX">WX 认领</button>
        <button type="button" class="act-btn claim-amoe" data-action="claim" data-id="${t.id}" data-assignee="Amoe">Amoe 认领</button>
        <button type="button" class="act-btn agent-btn" data-action="copy-agent-prompt" data-id="${t.id}" title="复制让 AI Agent 接单的提示词">🤖 派单指令</button>
        <button type="button" class="act-btn" data-action="edit" data-id="${t.id}">编辑</button>
        <button type="button" class="act-btn" data-action="history" data-id="${t.id}">${historyLabel}</button>
        <button type="button" class="act-btn danger-btn" data-action="delete" data-id="${t.id}">删除</button>
      `;
    } else if (t.status === 'claimed') {
      actionButtons = `
        <button type="button" class="act-btn" data-action="edit" data-id="${t.id}">编辑/备注</button>
        <button type="button" class="act-btn" data-action="history" data-id="${t.id}">${historyLabel}</button>
        <button type="button" class="act-btn" data-action="release" data-id="${t.id}">退回总表</button>
      `;
    } else {
      actionButtons = `
        <button type="button" class="act-btn" data-action="reopen" data-id="${t.id}">重新打开</button>
        <button type="button" class="act-btn" data-action="history" data-id="${t.id}">${historyLabel}</button>
        <button type="button" class="act-btn danger-btn" data-action="delete" data-id="${t.id}">删除</button>
      `;
    }

    const collapsed = isCardCollapsed('CENTER', t.id);
    const collapseBtn = buildCollapseToggleButton('CENTER', t.id, collapsed);
    const collapsedHintsHtml = buildCollapsedHintsHtml(t);

    return `
      <article class="task-card ${cardClass}${collapsed ? ' is-collapsed' : ''}" data-id="${t.id}">
        <div class="task-top">
          <div class="task-badges">
            ${statusBadge}
            ${typeBadge}
            ${prioBadge}
            ${agentBadge}
            ${modBadge}
          </div>
          ${collapseBtn}
        </div>
        <h3 class="task-title" title="${escapeHtml(t.title)}">${escapeHtml(t.title)}</h3>
        ${collapsedHintsHtml}
        <div class="task-card-body">
          ${t.description ? `<p class="task-desc">${escapeHtml(t.description)}</p>` : ''}
          ${imgsHtml}
          ${attsHtml}
          ${lockBanner}
          ${agentProgressHtml}
          ${needsInputHtml}
          ${artifactsHtml}
          ${
            t.completionNote
              ? `<div class="task-note"><strong>修改说明：</strong>${escapeHtml(t.completionNote)}</div>`
              : ''
          }
          <div class="task-meta">
            <span>由 ${escapeHtml(t.createdBy)} 添加 · ${formatShortTime(t.createdAt)}</span>
            ${t.completedAt ? `<span>完成于 ${formatShortTime(t.completedAt)}</span>` : ''}
          </div>
          <div class="task-actions">${actionButtons}</div>
        </div>
      </article>
    `;
  }

  function renderPersonColumn(person, containerEl) {
    const filter = state.filters[person];
    let tasks = state.data.tasks.filter((t) => t.assignee === person);
    if (filter === 'active') {
      tasks = tasks.filter((t) => t.status === 'claimed');
    } else if (filter === 'completed') {
      tasks = tasks.filter((t) => t.status === 'completed');
    }
    tasks = sortTasks(tasks);

    if (tasks.length === 0) {
      const emptyText =
        filter === 'active'
          ? `${person} 暂无进行中的任务。<br/>请从中间「总 Todo List」认领任务。`
          : filter === 'completed'
          ? `${person} 暂无已完成的任务。`
          : `${person} 尚未认领任何任务。`;
      containerEl.innerHTML = `<div class="empty-state">${emptyText}</div>`;
      updateColumnCollapseButton(person);
      return;
    }

    containerEl.innerHTML = tasks.map((t) => buildPersonCard(t, person)).join('');
    updateColumnCollapseButton(person);
  }

  function buildPersonCard(t, person) {
    const other = person === 'WX' ? 'Amoe' : 'WX';
    const cardClass =
      t.status === 'completed'
        ? 'is-completed'
        : person === 'WX'
        ? 'is-claimed-wx'
        : 'is-claimed-amoe';

    const typeBadge = t.type === 'bug' ? `<span class="tag tag-type-bug" title="Bug 缺陷">🐞 Bug</span>` : '';
    const modBadge = t.moduleTag ? `<span class="tag tag-module">备注: ${escapeHtml(t.moduleTag)}</span>` : '';
    const prioBadge =
      t.priority && t.priority !== 'medium'
        ? `<span class="tag tag-prio-${t.priority}">${PRIORITY_LABELS[t.priority]}</span>`
        : '';
    const imgsHtml = renderTaskImagesHtml(t);
    const attsHtml = renderTaskAttachmentsHtml(t);
    const statusBadge =
      t.status === 'completed'
        ? `<span class="tag tag-status-done">✓ 已完成</span>`
        : `<span class="tag ${person === 'WX' ? 'tag-status-wx' : 'tag-status-amoe'}">处理中</span>`;

    const actions =
      t.status === 'claimed'
        ? `
          <button type="button" class="act-btn complete-btn" data-action="complete" data-id="${t.id}">✓ 标注完成</button>
          <button type="button" class="act-btn" data-action="edit" data-id="${t.id}">修改/备注</button>
          <button type="button" class="act-btn" data-action="transfer" data-id="${t.id}" data-target="${other}">转交 ${other}</button>
          <button type="button" class="act-btn" data-action="release" data-id="${t.id}">退回总表</button>
          <button type="button" class="act-btn" data-action="history" data-id="${t.id}">记录</button>
        `
        : `
          <button type="button" class="act-btn" data-action="reopen" data-id="${t.id}">重新打开</button>
          <button type="button" class="act-btn" data-action="edit" data-id="${t.id}">补充说明</button>
          <button type="button" class="act-btn" data-action="history" data-id="${t.id}">记录</button>
        `;

    const collapsed = isCardCollapsed(person, t.id);
    const collapseBtn = buildCollapseToggleButton(person, t.id, collapsed);
    const collapsedHintsHtml = buildCollapsedHintsHtml(t);

    return `
      <article class="task-card ${cardClass}${collapsed ? ' is-collapsed' : ''}" data-id="${t.id}">
        <div class="task-top">
          <div class="task-badges">
            ${statusBadge}
            ${typeBadge}
            ${prioBadge}
            ${modBadge}
          </div>
          ${collapseBtn}
        </div>
        <h3 class="task-title" title="${escapeHtml(t.title)}">${escapeHtml(t.title)}</h3>
        ${collapsedHintsHtml}
        <div class="task-card-body">
          ${t.description ? `<p class="task-desc">${escapeHtml(t.description)}</p>` : ''}
          ${imgsHtml}
          ${attsHtml}
          ${
            t.completionNote
              ? `<div class="task-note"><strong>修改说明：</strong>${escapeHtml(t.completionNote)}</div>`
              : ''
          }
          <div class="task-meta">
            <span>认领于 ${formatShortTime(t.claimedAt)}</span>
            ${t.completedAt ? `<span>完成于 ${formatShortTime(t.completedAt)}</span>` : ''}
          </div>
          <div class="task-actions">${actions}</div>
        </div>
      </article>
    `;
  }

  function renderLogDrawer() {
    const kw = state.filters.logSearch.trim().toLowerCase();
    const actorFilter = state.filters.logActor;
    const actionFilter = state.filters.logAction;

    const logs = state.data.logs.filter((l) => {
      if (actorFilter === '__agent__') {
        if (l.actorType !== 'agent' && (l.actor === 'WX' || l.actor === 'Amoe')) return false;
      } else if (actorFilter !== 'all' && l.actor !== actorFilter) {
        return false;
      }
      if (actionFilter !== 'all' && l.action !== actionFilter) return false;
      if (kw) {
        const hay = `${l.taskTitle} ${l.moduleTag} ${l.details} ${l.actor}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });

    if (logs.length === 0) {
      el.logTimeline.innerHTML = `<div class="empty-state">暂无符合条件的修改记录。</div>`;
      return;
    }

    el.logTimeline.innerHTML = logs
      .map((l) => {
        const meta = ACTION_META[l.action] || { label: l.action, color: 'tag-prio-medium' };
        const actorBadge =
          l.actor === 'WX'
            ? `<span class="tag tag-status-wx">WX</span>`
            : l.actor === 'Amoe'
            ? `<span class="tag tag-status-amoe">Amoe</span>`
            : `<span class="tag tag-status-agent">🤖 ${escapeHtml(l.actor)}</span>`;
        const modBadge = l.moduleTag ? `<span class="tag tag-module"># ${escapeHtml(l.moduleTag)}</span>` : '';
        return `
          <div class="log-item">
            <div class="log-item-head">
              <div class="log-actor-wrap">
                ${actorBadge}
                <span class="tag ${meta.color}">${escapeHtml(meta.label)}</span>
                ${modBadge}
              </div>
              <span class="log-time">${formatTime(l.timestamp)}</span>
            </div>
            ${l.taskTitle ? `<div class="log-task-name">${escapeHtml(l.taskTitle)}</div>` : ''}
            <div class="log-details">${renderMarkdown(l.details)}</div>
          </div>
        `;
      })
      .join('');
  }

  function renderAll() {
    renderStats();
    renderTicker();
    renderCenterColumn();
    renderPersonColumn('WX', el.listWx);
    renderPersonColumn('Amoe', el.listAmoe);
    if (!el.logDrawer.classList.contains('hidden')) {
      renderLogDrawer();
    }
    checkOverlapWarning();
  }

  // Modal Helpers
  function openModal(title, htmlContent, opts = {}) {
    el.modalTitle.textContent = title;
    el.modalBody.innerHTML = htmlContent;
    if (el.modalBox) {
      el.modalBox.classList.toggle('modal-wide', Boolean(opts.wide));
      el.modalBox.classList.toggle('modal-history', Boolean(opts.history));
    }
    el.modalBackdrop.classList.remove('hidden');
  }

  function closeModal() {
    el.modalBackdrop.classList.add('hidden');
    if (el.modalBox) {
      el.modalBox.classList.remove('modal-wide');
      el.modalBox.classList.remove('modal-history');
    }
    el.modalBody.innerHTML = '';
  }

  function openCompleteModal(task) {
    const defaultActor = task.assignee || state.operator;
    openModal(
      '标注任务完成',
      `
        <form id="modal-complete-form">
          <div class="form-field">
            <label>任务名称</label>
            <input type="text" value="${escapeHtml(task.title)}" disabled />
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>完成人</label>
            <select id="mc-actor">
              <option value="WX" ${defaultActor === 'WX' ? 'selected' : ''}>WX</option>
              <option value="Amoe" ${defaultActor === 'Amoe' ? 'selected' : ''}>Amoe</option>
            </select>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>修改说明 / 完成备注（将写入总修改记录）</label>
            <textarea id="mc-note" rows="3" placeholder="例如：已修改登录接口校验逻辑并验证通过（可选）">${escapeHtml(
              task.completionNote || ''
            )}</textarea>
          </div>
          <div class="modal-footer" style="margin-top:14px;">
            <button type="button" class="btn btn-secondary" id="mc-cancel">取消</button>
            <button type="submit" class="btn btn-primary" style="background:#16a34a;">确认标注完成</button>
          </div>
        </form>
      `
    );

    document.getElementById('mc-cancel').addEventListener('click', closeModal);
    document.getElementById('modal-complete-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const actor = document.getElementById('mc-actor').value;
      const note = document.getElementById('mc-note').value;
      try {
        await apiRequest('POST', `/api/tasks/${task.id}/complete`, { actor, note });
        closeModal();
        showToast(`「${task.title}」已标注完成`, 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
  }

  function openEditModal(task) {
    const existingAtts = Array.isArray(task.attachments) ? task.attachments.map((a) => ({ ...a })) : [];
    const pendingFiles = [];

    openModal(
      '编辑任务 / 添加修改记录',
      `
        <form id="modal-edit-form">
          <div class="form-field">
            <label>任务标题</label>
            <input type="text" id="me-title" value="${escapeHtml(task.title)}" required />
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>备注</label>
            <input type="text" id="me-module" value="${escapeHtml(task.moduleTag || '')}" placeholder="如：前端登录页、优先处理" />
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>类型</label>
            <select id="me-type">
              <option value="task" ${(task.type || 'task') === 'task' ? 'selected' : ''}>普通任务</option>
              <option value="bug" ${task.type === 'bug' ? 'selected' : ''}>🐞 Bug</option>
            </select>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>优先级</label>
            <select id="me-priority">
              <option value="high" ${task.priority === 'high' ? 'selected' : ''}>高优先级</option>
              <option value="medium" ${task.priority === 'medium' ? 'selected' : ''}>中优先级</option>
              <option value="low" ${task.priority === 'low' ? 'selected' : ''}>低优先级</option>
            </select>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>任务详情描述</label>
            <textarea id="me-desc" rows="2">${escapeHtml(task.description || '')}</textarea>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>文件附件（支持拖放或选择任意文件）</label>
            <div id="me-att-dropzone" class="edit-att-dropzone">
              <div class="edit-att-head">
                <span>拖拽文件到此处，或点击右侧选择</span>
                <button type="button" id="me-att-pick" class="btn-attach">📎 添加文件</button>
                <input type="file" id="me-att-input" multiple hidden />
              </div>
              <div id="me-att-list" class="composer-attachments"></div>
            </div>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>修改说明 / 进度备注</label>
            <textarea id="me-note" rows="2" placeholder="记录本次具体改了什么，方便同步给另一位同学">${escapeHtml(
              task.completionNote || ''
            )}</textarea>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;">
              <input type="checkbox" id="me-agent-ready" ${task.agentReady !== false ? 'checked' : ''} style="width:auto;" />
              <span>🤖 允许 AI Agent 自动认领此任务</span>
            </label>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>指定 Agent（可选）</label>
            <input type="text" id="me-target-agent" value="${escapeHtml(task.targetAgent || '')}" placeholder="留空表示任意 Agent，或填写如 claude / architect" />
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>关联仓库 / 验收标准（可选，便于 Agent 理解上下文）</label>
            <input type="text" id="me-repo" value="${escapeHtml(task.repo || '')}" placeholder="例如：C:\\gamefolder\\agent-hub" />
          </div>
          <div class="modal-footer" style="margin-top:14px;">
            <button type="button" class="btn btn-secondary" id="me-cancel">取消</button>
            <button type="submit" class="btn btn-primary">保存修改</button>
          </div>
        </form>
      `
    );

    const attListEl = document.getElementById('me-att-list');
    const attDropEl = document.getElementById('me-att-dropzone');
    const attInputEl = document.getElementById('me-att-input');
    let editDragDepth = 0;

    function renderEditAttachments() {
      const total = existingAtts.length + pendingFiles.length;
      if (total === 0) {
        attListEl.classList.add('hidden');
        attListEl.innerHTML = '';
        return;
      }
      attListEl.classList.remove('hidden');
      const oldChips = existingAtts
        .map(
          (att, idx) => `
            <span class="composer-file-chip" title="${escapeHtml(att.name)}">
              <span>${getFileIcon(att.name, att.mimeType)}</span>
              <span class="composer-file-name">${escapeHtml(att.name)}</span>
              <span class="composer-file-size">${formatFileSize(att.size)}</span>
              <button type="button" class="composer-file-del" data-edit-del-existing="${idx}" title="移除附件">✕</button>
            </span>
          `
        )
        .join('');
      const newChips = pendingFiles
        .map(
          (file, idx) => `
            <span class="composer-file-chip" title="${escapeHtml(file.name)}">
              <span>${getFileIcon(file.name, file.type)}</span>
              <span class="composer-file-name">${escapeHtml(file.name)}</span>
              <span class="composer-file-size">${formatFileSize(file.size)} · 待保存</span>
              <button type="button" class="composer-file-del" data-edit-del-pending="${idx}" title="移除附件">✕</button>
            </span>
          `
        )
        .join('');
      attListEl.innerHTML = oldChips + newChips;
    }

    function addEditFiles(fileList) {
      for (const f of Array.from(fileList || [])) {
        if (existingAtts.length + pendingFiles.length >= 10) {
          showToast('单条任务最多附加 10 个文件附件', 'warn');
          break;
        }
        if (f.size > 20 * 1024 * 1024) {
          showToast(`文件「${f.name}」超过 20MB 上限`, 'error');
          continue;
        }
        pendingFiles.push(f);
      }
      renderEditAttachments();
    }

    renderEditAttachments();

    document.getElementById('me-att-pick').addEventListener('click', () => attInputEl.click());
    attInputEl.addEventListener('change', (ev) => {
      addEditFiles(ev.target.files);
      ev.target.value = '';
    });
    attDropEl.addEventListener('dragenter', (ev) => {
      ev.preventDefault();
      editDragDepth += 1;
      attDropEl.classList.add('drag-over');
    });
    attDropEl.addEventListener('dragover', (ev) => {
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'copy';
      attDropEl.classList.add('drag-over');
    });
    attDropEl.addEventListener('dragleave', () => {
      editDragDepth = Math.max(0, editDragDepth - 1);
      if (editDragDepth === 0) attDropEl.classList.remove('drag-over');
    });
    attDropEl.addEventListener('drop', (ev) => {
      ev.preventDefault();
      editDragDepth = 0;
      attDropEl.classList.remove('drag-over');
      if (ev.dataTransfer && ev.dataTransfer.files) {
        addEditFiles(ev.dataTransfer.files);
      }
    });
    attListEl.addEventListener('click', (ev) => {
      const oldBtn = ev.target.closest('button[data-edit-del-existing]');
      if (oldBtn) {
        existingAtts.splice(Number(oldBtn.dataset.editDelExisting), 1);
        renderEditAttachments();
        return;
      }
      const newBtn = ev.target.closest('button[data-edit-del-pending]');
      if (newBtn) {
        pendingFiles.splice(Number(newBtn.dataset.editDelPending), 1);
        renderEditAttachments();
      }
    });

    document.getElementById('me-cancel').addEventListener('click', closeModal);
    document.getElementById('modal-edit-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      try {
        let nextAttachments = [...existingAtts];
        if (pendingFiles.length > 0) {
          const uploaded =
            state.mode === 'server'
              ? await uploadAttachmentFiles(pendingFiles)
              : await prepareLocalAttachments(pendingFiles);
          nextAttachments = [...nextAttachments, ...uploaded];
        }
        await apiRequest('PATCH', `/api/tasks/${task.id}`, {
          actor: state.operator,
          title: document.getElementById('me-title').value,
          moduleTag: document.getElementById('me-module').value,
          type: document.getElementById('me-type').value,
          priority: document.getElementById('me-priority').value,
          description: document.getElementById('me-desc').value,
          completionNote: document.getElementById('me-note').value,
          agentReady: document.getElementById('me-agent-ready').checked,
          targetAgent: document.getElementById('me-target-agent').value,
          repo: document.getElementById('me-repo').value,
          attachments: nextAttachments,
        });
        closeModal();
        showToast('任务已更新并写入修改记录', 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
  }

  function openReopenModal(task) {
    openModal(
      '重新打开任务',
      `
        <form id="modal-reopen-form">
          <div class="form-field">
            <label>任务名称</label>
            <input type="text" value="${escapeHtml(task.title)}" disabled />
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>恢复方式</label>
            <select id="mr-mode">
              ${
                task.assignee
                  ? `<option value="keep">恢复到 ${escapeHtml(task.assignee)} 的进行中列表</option>`
                  : ''
              }
              <option value="pool">放回中间「总 Todo List」重新待认领</option>
            </select>
          </div>
          <div class="form-field" style="margin-top:10px;">
            <label>重开原因（可选，写入修改记录）</label>
            <input type="text" id="mr-reason" placeholder="例如：测试发现边界条件仍需调整" />
          </div>
          <div class="modal-footer" style="margin-top:14px;">
            <button type="button" class="btn btn-secondary" id="mr-cancel">取消</button>
            <button type="submit" class="btn btn-primary">确认重新打开</button>
          </div>
        </form>
      `
    );

    document.getElementById('mr-cancel').addEventListener('click', closeModal);
    document.getElementById('modal-reopen-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const mode = document.getElementById('mr-mode').value;
      const reason = document.getElementById('mr-reason').value;
      try {
        await apiRequest('POST', `/api/tasks/${task.id}/reopen`, {
          actor: state.operator,
          toPool: mode === 'pool',
          reason,
        });
        closeModal();
        showToast('任务已重新打开', 'info');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
  }

  function formatFileSize(bytes) {
    const n = Number(bytes || 0);
    if (!Number.isFinite(n) || n <= 0) return '0 B';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function getFileIcon(name, mime) {
    const ext = (String(name || '').match(/\.([^.]+)$/)?.[1] || '').toLowerCase();
    const m = String(mime || '').toLowerCase();
    if (ext === 'html' || ext === 'htm' || m === 'text/html') return '🌐';
    if (ext === 'md' || ext === 'markdown' || ext === 'txt' || ext === 'log' || m.startsWith('text/')) return '📄';
    if (ext === 'json' || ext === 'yaml' || ext === 'yml' || ext === 'xml' || ext === 'toml') return '🗂';
    if (ext === 'csv' || ext === 'tsv' || ext === 'xls' || ext === 'xlsx') return '📊';
    if (ext === 'pdf' || m === 'application/pdf') return '📕';
    if (['zip', 'rar', '7z', 'tar', 'gz'].includes(ext)) return '📦';
    if (['py', 'js', 'ts', 'tsx', 'jsx', 'css', 'sql', 'sh', 'ps1', 'go', 'rs', 'java', 'c', 'cpp'].includes(ext)) return '💻';
    if (m.startsWith('audio/')) return '🎵';
    if (m.startsWith('video/')) return '🎬';
    return '📎';
  }

  function isTextPreviewableAttachment(att) {
    if (!att) return false;
    if (att.isText) return true;
    const ext = (String(att.ext || att.name || '').match(/(\.[^.]+)$/)?.[1] || '').toLowerCase();
    const m = String(att.mimeType || '').toLowerCase();
    return (
      m.startsWith('text/') ||
      ['.txt', '.md', '.markdown', '.html', '.htm', '.json', '.csv', '.tsv', '.xml', '.yaml', '.yml', '.log', '.py', '.js', '.ts', '.tsx', '.jsx', '.css', '.sql', '.sh', '.ps1', '.ini', '.toml', '.conf'].includes(ext)
    );
  }

  function isHtmlAttachment(att) {
    const ext = (String(att?.ext || att?.name || '').match(/(\.[^.]+)$/)?.[1] || '').toLowerCase();
    return ext === '.html' || ext === '.htm' || String(att?.mimeType || '').toLowerCase() === 'text/html';
  }

  function renderTaskAttachmentsHtml(t) {
    if (!Array.isArray(t.attachments) || t.attachments.length === 0) return '';
    return `<div class="task-attachments">${t.attachments
      .map((att) => {
        const icon = getFileIcon(att.name, att.mimeType);
        const dlHref = att.downloadUrl ? resolveApiUrl(att.downloadUrl) : att.dataUrl || '#';
        const hasLocalData = Boolean(att.dataUrl);
        return `
          <div class="task-att-chip" title="${escapeHtml(att.name)} (${formatFileSize(att.size)})">
            <button
              type="button"
              class="task-att-open"
              data-action="preview-att"
              data-id="${t.id}"
              data-att-id="${escapeHtml(att.id)}"
            >
              <span>${icon}</span>
              <span class="task-att-name">${escapeHtml(att.name)}</span>
              <span class="task-att-size">${formatFileSize(att.size)}</span>
            </button>
            <a
              class="task-att-dl"
              href="${escapeHtml(dlHref)}"
              download="${escapeHtml(att.name)}"
              ${hasLocalData ? '' : 'target="_blank" rel="noopener"'}
              title="下载 ${escapeHtml(att.name)}"
            >⬇</a>
          </div>
        `;
      })
      .join('')}</div>`;
  }

  function readFileAsDataUrl(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error(`读取文件「${file.name}」失败`));
      reader.onload = () => resolve(String(reader.result || ''));
      reader.readAsDataURL(file);
    });
  }

  async function prepareLocalAttachments(files) {
    const out = [];
    for (const file of Array.from(files || [])) {
      const dataUrl = await readFileAsDataUrl(file);
      const extMatch = String(file.name || '').match(/(\.[^.]+)$/);
      const ext = extMatch ? extMatch[1].toLowerCase() : '';
      const mimeType = file.type || 'application/octet-stream';
      const isText = isTextPreviewableAttachment({ ext, mimeType, name: file.name });
      let textPreview = '';
      if (isText && file.size <= 512 * 1024) {
        try {
          textPreview = await file.text();
        } catch {
          textPreview = '';
        }
      }
      out.push({
        id: uuid(),
        name: file.name || 'attachment',
        mimeType,
        size: file.size || 0,
        ext,
        isText,
        dataUrl,
        content: textPreview,
        uploadedAt: new Date().toISOString(),
      });
    }
    return out;
  }

  async function uploadAttachmentFiles(files) {
    const list = Array.from(files || []);
    if (list.length === 0) return [];
    const formData = new FormData();
    for (const file of list) {
      formData.append('files', file, file.name || 'attachment');
    }
    const res = await fetch(resolveApiUrl('/api/attachments'), {
      method: 'POST',
      body: formData,
    });
    if (res.status === 404 || res.status === 405) {
      return prepareLocalAttachments(list);
    }
    const payload = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(payload.error || `上传附件失败 (${res.status})`);
    }
    return Array.isArray(payload.attachments) ? payload.attachments : [];
  }

  function renderDraftAttachments() {
    if (!el.composerAttachments) return;
    if (state.draftAttachments.length === 0) {
      el.composerAttachments.classList.add('hidden');
      el.composerAttachments.innerHTML = '';
      return;
    }
    el.composerAttachments.classList.remove('hidden');
    el.composerAttachments.innerHTML = state.draftAttachments
      .map(
        (file, idx) => `
          <span class="composer-file-chip" title="${escapeHtml(file.name)}">
            <span>${getFileIcon(file.name, file.type)}</span>
            <span class="composer-file-name">${escapeHtml(file.name)}</span>
            <span class="composer-file-size">${formatFileSize(file.size)}</span>
            <button type="button" class="composer-file-del" data-draft-att-del="${idx}" title="移除附件">✕</button>
          </span>
        `
      )
      .join('');
  }

  function appendDraftAttachmentFiles(files) {
    const list = Array.from(files || []);
    if (list.length === 0) return 0;
    let added = 0;
    for (const file of list) {
      if (state.draftAttachments.length >= 10) {
        showToast('单条任务最多附加 10 个文件附件', 'warn');
        break;
      }
      if (file.size > 20 * 1024 * 1024) {
        showToast(`文件「${file.name}」超过 20MB 大小上限`, 'error');
        continue;
      }
      const dup = state.draftAttachments.some(
        (f) => f.name === file.name && f.size === file.size && f.lastModified === file.lastModified
      );
      if (dup) continue;
      state.draftAttachments.push(file);
      added += 1;
    }
    renderDraftAttachments();
    return added;
  }

  async function appendDraftMixedFiles(files, announce = true) {
    const all = Array.from(files || []);
    if (all.length === 0) return { imgAdded: 0, fileAdded: 0 };
    const imgFiles = [];
    const otherFiles = [];
    for (const f of all) {
      if (isLikelyImageFile(f) && state.draftImages.length + imgFiles.length < 6) {
        imgFiles.push(f);
      } else {
        otherFiles.push(f);
      }
    }
    const imgAdded = imgFiles.length > 0 ? await appendDraftImageFiles(imgFiles) : 0;
    const fileAdded = otherFiles.length > 0 ? appendDraftAttachmentFiles(otherFiles) : 0;
    if (announce && (imgAdded > 0 || fileAdded > 0)) {
      const parts = [];
      if (imgAdded > 0) parts.push(`${imgAdded} 张图片`);
      if (fileAdded > 0) parts.push(`${fileAdded} 个文件附件`);
      showToast(`已添加 ${parts.join('、')}`, 'info');
    }
    return { imgAdded, fileAdded };
  }

  async function openAttachmentPreviewModal(task, att) {
    const openUrl = att.url ? resolveApiUrl(att.url) : att.dataUrl || '#';
    const dlUrl = att.downloadUrl ? resolveApiUrl(att.downloadUrl) : att.dataUrl || '#';
    const isText = isTextPreviewableAttachment(att);
    const isHtml = isHtmlAttachment(att);

    openModal(
      `${getFileIcon(att.name, att.mimeType)} 附件预览：${att.name}`,
      `
        <div class="att-preview-toolbar">
          <div class="att-preview-meta">
            <span>类型：${escapeHtml(att.mimeType || '未知')}</span> ·
            <span>大小：${formatFileSize(att.size)}</span>
          </div>
          <div class="att-preview-actions">
            ${
              isHtml
                ? '<button type="button" id="att-toggle-html" class="btn btn-secondary btn-sm">切换到渲染预览</button>'
                : ''
            }
            ${
              att.url
                ? `<a href="${escapeHtml(openUrl)}" target="_blank" rel="noopener" class="btn btn-secondary btn-sm">新标签页打开 ↗</a>`
                : ''
            }
            <a href="${escapeHtml(dlUrl)}" download="${escapeHtml(att.name)}" class="btn btn-primary btn-sm">⬇ 下载附件</a>
          </div>
        </div>
        <div id="att-preview-body" style="margin-top:8px;">
          ${isText ? '<div class="empty-state" style="padding:20px;">正在加载文件内容...</div>' : '<div class="empty-state" style="padding:24px;">该文件格式为二进制或非纯文本类型，请点击右上角「⬇ 下载附件」或「新标签页打开 ↗」查看。</div>'}
        </div>
      `,
      { wide: isText }
    );

    if (!isText) return;
    const bodyEl = document.getElementById('att-preview-body');
    if (!bodyEl) return;
    let textContent = '';
    try {
      if (typeof att.content === 'string' && att.content.length > 0) {
        textContent = att.content;
      } else if (att.url) {
        const res = await fetch(openUrl);
        if (!res.ok) throw new Error(`加载失败 (${res.status})`);
        textContent = await res.text();
      } else if (att.dataUrl) {
        const res = await fetch(att.dataUrl);
        textContent = await res.text();
      }
      const truncated = textContent.length > 200000;
      const shown = truncated ? textContent.slice(0, 200000) + '\n\n...（内容过长，仅展示前 200,000 字符，请下载查看完整文件）' : textContent;
      bodyEl.innerHTML = `<pre class="att-preview-pre">${escapeHtml(shown)}</pre>`;

      const toggleBtn = document.getElementById('att-toggle-html');
      if (toggleBtn) {
        let renderedMode = false;
        toggleBtn.addEventListener('click', () => {
          renderedMode = !renderedMode;
          if (renderedMode) {
            toggleBtn.textContent = '切换到源码视图';
            const iframe = document.createElement('iframe');
            iframe.className = 'att-preview-iframe';
            iframe.setAttribute('sandbox', '');
            iframe.srcdoc = textContent;
            bodyEl.innerHTML = '';
            bodyEl.appendChild(iframe);
          } else {
            toggleBtn.textContent = '切换到渲染预览';
            bodyEl.innerHTML = `<pre class="att-preview-pre">${escapeHtml(shown)}</pre>`;
          }
        });
      }
    } catch (err) {
      bodyEl.innerHTML = `<div class="empty-state">无法预览文件：${escapeHtml(err.message)}</div>`;
    }
  }

  function renderTaskImagesHtml(t) {
    if (!Array.isArray(t.images) || t.images.length === 0) return '';
    return `<div class="task-images">${t.images
      .map(
        (src, idx) =>
          `<img class="task-img-thumb" src="${escapeHtml(src)}" alt="附件图片 ${idx + 1}" data-action="preview-img" data-task-id="${t.id}" data-img-idx="${idx}" data-src="${escapeHtml(
            src
          )}" />`
      )
      .join('')}</div>`;
  }

  const lightboxState = {
    images: [],
    index: 0,
    scale: 1,
    fitScale: 1,
    tx: 0,
    ty: 0,
    dragging: false,
    startX: 0,
    startY: 0,
    startTx: 0,
    startTy: 0,
  };

  function applyLightboxTransform() {
    el.lightboxImg.style.transform = `translate(${lightboxState.tx}px, ${lightboxState.ty}px) scale(${lightboxState.scale})`;
    el.lbZoomLabel.textContent = `${Math.round(lightboxState.scale * 100)}%`;
  }

  function computeFitScale() {
    const natW = el.lightboxImg.naturalWidth || 800;
    const natH = el.lightboxImg.naturalHeight || 600;
    const stageRect = el.lightboxStage.getBoundingClientRect();
    const availW = Math.max(200, stageRect.width - 48);
    const availH = Math.max(200, stageRect.height - 48);
    const rawFit = Math.min(availW / natW, availH / natH);
    // Allow smaller images to scale up comfortably (up to 1.8x), while large screenshots fit cleanly in viewport
    return Math.max(0.2, Math.min(1.8, rawFit));
  }

  function showLightboxImage(idx) {
    if (!lightboxState.images.length) return;
    lightboxState.index = (idx + lightboxState.images.length) % lightboxState.images.length;
    const src = lightboxState.images[lightboxState.index];
    el.lightboxCounter.textContent = `${lightboxState.index + 1} / ${lightboxState.images.length}`;
    const multi = lightboxState.images.length > 1;
    el.lbPrev.classList.toggle('hidden', !multi);
    el.lbNext.classList.toggle('hidden', !multi);

    lightboxState.tx = 0;
    lightboxState.ty = 0;
    el.lightboxImg.onload = () => {
      lightboxState.fitScale = computeFitScale();
      lightboxState.scale = lightboxState.fitScale;
      applyLightboxTransform();
    };
    el.lightboxImg.src = src;
    if (el.lightboxImg.complete && el.lightboxImg.naturalWidth) {
      lightboxState.fitScale = computeFitScale();
      lightboxState.scale = lightboxState.fitScale;
      applyLightboxTransform();
    }
  }

  function openImageLightbox(images, startIndex = 0) {
    lightboxState.images = Array.isArray(images) ? images : [images];
    el.lightboxBackdrop.classList.remove('hidden');
    showLightboxImage(startIndex);
  }

  function closeLightbox() {
    el.lightboxBackdrop.classList.add('hidden');
    el.lightboxImg.src = '';
    lightboxState.dragging = false;
  }

  function setLightboxZoom(nextScale) {
    lightboxState.scale = Math.max(0.2, Math.min(5, nextScale));
    applyLightboxTransform();
  }

  function isLikelyImageFile(file) {
    if (!file) return false;
    if (file.type && file.type.startsWith('image/')) return true;
    if (file.name && /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(file.name)) return true;
    return false;
  }

  function readFileAsCompressedDataUrl(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error('读取图片失败'));
      reader.onload = () => {
        const rawUrl = String(reader.result || '');
        const needsNormalize = !rawUrl.startsWith('data:image/');
        if (!needsNormalize && file.size <= 700 * 1024) {
          resolve(rawUrl);
          return;
        }
        const img = new Image();
        img.onerror = () => {
          if (rawUrl.startsWith('data:image/')) {
            resolve(rawUrl);
          } else {
            reject(new Error('剪贴板中的图片格式不受浏览器支持'));
          }
        };
        img.onload = () => {
          const maxDim = 1600;
          let { width, height } = img;
          if (width > maxDim || height > maxDim) {
            const ratio = Math.min(maxDim / width, maxDim / height);
            width = Math.round(width * ratio);
            height = Math.round(height * ratio);
          }
          const canvas = document.createElement('canvas');
          canvas.width = width;
          canvas.height = height;
          const ctx = canvas.getContext('2d');
          ctx.drawImage(img, 0, 0, width, height);
          const outMime = needsNormalize ? 'image/png' : 'image/webp';
          const outUrl = canvas.toDataURL(outMime, 0.88);
          if (!needsNormalize && outUrl.length >= rawUrl.length) {
            resolve(rawUrl);
          } else {
            resolve(outUrl);
          }
        };
        img.src = rawUrl;
      };
      reader.readAsDataURL(file);
    });
  }

  function renderDraftImages() {
    if (state.draftImages.length === 0) {
      el.composerImages.classList.add('hidden');
      el.composerImages.innerHTML = '';
      return;
    }
    el.composerImages.classList.remove('hidden');
    el.composerImages.innerHTML = state.draftImages
      .map(
        (src, idx) => `
          <div class="composer-thumb-wrap">
            <img src="${escapeHtml(src)}" alt="待发送图片 ${idx + 1}" />
            <button type="button" class="composer-thumb-del" data-draft-del="${idx}" title="移除图片">✕</button>
          </div>
        `
      )
      .join('');
  }

  async function appendDraftImageFiles(files) {
    const imgFiles = Array.from(files || []).filter(isLikelyImageFile);
    if (imgFiles.length === 0) return 0;
    let added = 0;
    for (const file of imgFiles) {
      if (state.draftImages.length >= 6) {
        showToast('单条任务最多附加 6 张图片', 'warn');
        break;
      }
      try {
        const dataUrl = await readFileAsCompressedDataUrl(file);
        if (dataUrl && dataUrl.startsWith('data:image/')) {
          state.draftImages.push(dataUrl);
          added += 1;
        }
      } catch (err) {
        showToast(err.message, 'error');
      }
    }
    renderDraftImages();
    return added;
  }

  function extractClipboardFilesAndUrls(cd) {
    const imageFiles = [];
    const otherFiles = [];
    if (!cd) return { imageFiles, otherFiles, dataUrls: [] };

    if (cd.files && cd.files.length > 0) {
      for (const f of Array.from(cd.files)) {
        if (isLikelyImageFile(f)) imageFiles.push(f);
        else otherFiles.push(f);
      }
    }

    if (imageFiles.length === 0 && otherFiles.length === 0 && cd.items && cd.items.length > 0) {
      for (const it of Array.from(cd.items)) {
        if (it.kind === 'file') {
          const f = it.getAsFile();
          if (f) {
            if (isLikelyImageFile(f) || (it.type && it.type.startsWith('image/'))) {
              imageFiles.push(f);
            } else {
              otherFiles.push(f);
            }
          }
        }
      }
    }

    const dataUrls = [];
    if (imageFiles.length === 0 && typeof cd.getData === 'function') {
      const html = cd.getData('text/html') || '';
      if (html) {
        const regex = /<img[^>]+src=["'](data:image\/[^"']+)["']/gi;
        let match;
        while ((match = regex.exec(html)) !== null) {
          dataUrls.push(match[1]);
        }
      }
    }

    return { imageFiles, otherFiles, dataUrls };
  }

  async function readImagesFromNavigatorClipboard(silentOnEmpty = false) {
    if (!navigator.clipboard || typeof navigator.clipboard.read !== 'function') {
      if (!silentOnEmpty) {
        showToast('当前环境不支持直接读取系统剪贴板，请用 Ctrl+V 粘贴或点击「选图」', 'warn');
      }
      return 0;
    }
    try {
      const clipItems = await navigator.clipboard.read();
      const files = [];
      for (const item of clipItems) {
        const imgType = item.types.find((t) => t.startsWith('image/'));
        if (imgType) {
          const blob = await item.getType(imgType);
          const ext = imgType.split('/')[1] || 'png';
          files.push(new File([blob], `clipboard.${ext}`, { type: imgType }));
        }
      }
      if (files.length === 0) {
        if (!silentOnEmpty) showToast('系统剪贴板中没有检测到图片', 'warn');
        return 0;
      }
      const added = await appendDraftImageFiles(files);
      if (added > 0) {
        showToast(`已从剪贴板粘贴 ${added} 张图片`, 'info');
      }
      return added;
    } catch {
      if (!silentOnEmpty) {
        showToast('无法访问剪贴板权限，请直接在输入框按 Ctrl+V 或点击「选图」', 'warn');
      }
      return 0;
    }
  }

  function openTaskHistoryModal(task) {
    const taskLogs = state.data.logs.filter((l) => l.taskId === task.id);
    const comments = Array.isArray(task.comments) ? task.comments : [];
    const commentsHtml =
      comments.length === 0
        ? '<div class="empty-state">暂无评论，可在下方补充上下文或回复 Agent。</div>'
        : `
          <div class="comment-list">
            ${comments
              .map(
                (c) => `
                  <div class="comment-item ${c.needsInput ? 'needs-input' : ''}">
                    <div class="comment-head">
                      <strong class="comment-actor">${c.actorType === 'agent' ? '🤖 ' : ''}${escapeHtml(c.actor)}</strong>
                      ${c.needsInput ? '<span class="tag tag-needs-input">需确认</span>' : ''}
                      <span class="log-time">${formatTime(c.timestamp)}</span>
                    </div>
                    ${renderMarkdown(c.body)}
                  </div>
                `
              )
              .join('')}
          </div>
        `;

    const commentFormHtml =
      state.mode === 'server'
        ? `
          <form id="modal-comment-form" class="history-form">
            <div class="form-field">
              <label>补充说明 / 回复 Agent（支持 Markdown：粗体、列表、代码块、表格、链接）</label>
              <textarea id="mcf-body" rows="3" placeholder="输入补充上下文或回复 Agent 提问..."></textarea>
            </div>
            <div class="modal-footer" style="margin-top:8px;">
              <button type="submit" class="btn btn-primary btn-sm">发表评论</button>
            </div>
          </form>
        `
        : '';

    const itemsHtml =
      taskLogs.length === 0
        ? '<div class="empty-state">暂无该任务的修改记录</div>'
        : taskLogs
            .map((l) => {
              const meta = ACTION_META[l.action] || { label: l.action, color: 'tag-prio-medium' };
              const actorCls =
                l.actor === 'WX' ? 'tag-status-wx' : l.actor === 'Amoe' ? 'tag-status-amoe' : 'tag-status-agent';
              return `
                <div class="log-item">
                  <div class="log-item-head">
                    <div class="log-actor-wrap">
                      <span class="tag ${actorCls}">${escapeHtml(l.actor)}</span>
                      <span class="tag ${meta.color}">${escapeHtml(meta.label)}</span>
                    </div>
                    <span class="log-time">${formatTime(l.timestamp)}</span>
                  </div>
                  <div class="log-details">${renderMarkdown(l.details)}</div>
                </div>
              `;
            })
            .join('');

    openModal(
      `任务记录与协作：${task.title}`,
      `
        <div class="history-section">
          <div class="history-section-head">
            💬 协作评论 / Agent 回复
            <span class="history-count">${comments.length}</span>
          </div>
          ${commentsHtml}
        </div>
        ${commentFormHtml}
        <div class="history-section">
          <div class="history-section-head">
            📜 修改记录
            <span class="history-count">${taskLogs.length}</span>
          </div>
          ${itemsHtml}
        </div>
      `,
      { history: true }
    );

    const form = document.getElementById('modal-comment-form');
    if (form) {
      form.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const text = document.getElementById('mcf-body').value.trim();
        if (!text) return;
        try {
          await apiRequest('POST', `/api/tasks/${task.id}/comment`, {
            actor: state.operator,
            actorType: 'human',
            body: text,
          });
          showToast('评论已添加', 'success');
          const updatedTask = state.data.tasks.find((x) => x.id === task.id) || task;
          openTaskHistoryModal(updatedTask);
        } catch (err) {
          showToast(err.message, 'error');
        }
      });
    }
  }

  async function openAgentGuideModal() {
    const baseUrl = window.location.origin;
    const basePath = window.location.pathname.startsWith('/todo') ? '/todo' : '';
    const todoUrl = `${baseUrl}${basePath}`;
    const apiBase = `${todoUrl}/api`;
    const guideUrl = `${apiBase}/agent/guide`;
    const skillUrl = `${todoUrl}/SKILL.md`;
    const cliUrl = `${todoUrl}/todo_cli.py`;

    const buildFallbackGuide = () => [
      '# Team Todo — Agent 整体接入与接单指南',
      '',
      '> 无需接入 AgentHub 群聊或连接 WebSocket：任何项目目录中的 AI Agent 均可直接通过 HTTP API 或单文件 CLI 认领并交付任务。',
      '',
      '## 1. 接入入口',
      `- 看板地址：${todoUrl}/`,
      `- API 基址：${apiBase}`,
      `- 完整文档：${guideUrl} （或 ${skillUrl} / ${todoUrl}/llms.txt）`,
      `- 单文件 CLI：${cliUrl}`,
      '',
      '## 2. 纯 HTTP API 接单流程（无需下载任何文件）',
      `1) 原子认领下一条任务：POST ${apiBase}/agent/claim-next  Body: {"agent":"claude-coder","leaseSeconds":1800,"includeAttachments":true}`,
      `2) 按需读取截图：GET ${apiBase}/tasks/{id}/images/{index}`,
      `3) 读取文件附件：GET ${apiBase}/tasks/{id}/attachments?include_content=1 或 GET ${apiBase}/tasks/{id}/attachments/{attRef}?as=json`,
      `4) 上报进度续租：POST ${apiBase}/tasks/{id}/progress  Body: {"actor":"claude-coder","progressPct":50,"message":"..."}`,
      `5) 向人类提问：POST ${apiBase}/tasks/{id}/comment  Body: {"actor":"claude-coder","actorType":"agent","needsInput":true,"body":"..."}`,
      `6) 交付完成：POST ${apiBase}/tasks/{id}/complete  Body: {"actor":"claude-coder","note":"...","artifacts":["..."]}`,
      `7) 遇阻退回池子：POST ${apiBase}/tasks/{id}/release  Body: {"actor":"claude-coder","reason":"..."}`,
      '',
      '## 3. 单文件 CLI（任意目录可用）',
      `curl -fsSL "${cliUrl}" -o todo_cli.py`,
      `python todo_cli.py --url "${todoUrl}" claim-next --agent claude-coder --include-attachments --save-images .tmp/todo_imgs --save-attachments .tmp/todo_files`,
      `python todo_cli.py --url "${todoUrl}" read-attachment <TASK_ID>`,
    ].join('\n');

    let fullGuideDoc = buildFallbackGuide();

    const promptText = [
      '请接入 AgentHub Team Todo 看板并开始认领处理任务（无需加入 AgentHub 群聊或注册 Bot）：',
      `- 在线完整文档（推荐先拉取阅读）：${guideUrl}`,
      `- Agent Skill 文档：${skillUrl}`,
      `- 看板 API 基址：${apiBase}`,
      '',
      '执行规则与快捷方式：',
      `1) 原子认领下一条高优任务：POST ${apiBase}/agent/claim-next （请求体 {"agent":"<你的名字>","leaseSeconds":1800,"includeAttachments":true}），防止与人类或其他 Agent 重复修改。`,
      `2) 若任务含截图（imageCount > 0），通过 GET ${apiBase}/tasks/{id}/images/{index} 拉取；若含文件附件（attachmentCount > 0），直接读取内联 content 或请求 GET ${apiBase}/tasks/{id}/attachments/{attRef}?as=json。`,
      `3) 如你在终端环境且支持 Python，也可直接运行：\n   curl -fsSL "${cliUrl}" -o todo_cli.py && python todo_cli.py --url "${todoUrl}" claim-next --agent claude-coder --include-attachments --save-images .tmp/todo_imgs --save-attachments .tmp/todo_files`,
      '   （若当前工作区就在 agent-hub 仓库内，可直接用 uv run python -m server.todo_cli ...）',
      `4) 执行中通过 POST ${apiBase}/tasks/{id}/progress 上报进度，需求不明用 POST ${apiBase}/tasks/{id}/comment (needsInput=true) 提问，完成后调 POST ${apiBase}/tasks/{id}/complete 附带 note 与 artifacts，遇阻调 release 退回。`,
    ].join('\n');

    const crossRepoCli = `curl -fsSL "${cliUrl}" -o todo_cli.py && python todo_cli.py --url "${todoUrl}" list --status unclaimed`;

    openModal(
      '🤖 Agent 一键接入中心（无需入群即可接单）',
      `
        <div class="agent-guide-banner">
          <strong>✅ 未接入 AgentHub 群聊也能直接用：</strong>任何项目目录、任意本地或局域网 AI Agent（Claude Code / Codex / Antigravity <code>agy</code> / OMP / CodeBuddy / Cursor 等）均无需注册群聊 Bot 或连接 WebSocket，直接通过 <strong>HTTP API</strong> 或 <strong>单文件零依赖 CLI</strong> 即可原子抢单、读截图/读文件并交付。
        </div>

        <div class="agent-guide-actions">
          <button type="button" class="btn btn-primary btn-sm" id="ag-copy-full-doc">📄 一键复制整体接入文档 (Markdown)</button>
          <button type="button" class="btn btn-agent btn-sm" id="ag-copy-prompt">📋 复制一键派单 Prompt</button>
          <a class="btn btn-secondary btn-sm" href="${escapeHtml(skillUrl)}" download="SKILL.md" target="_blank" rel="noopener">⬇ 下载 SKILL.md</a>
          <a class="btn btn-secondary btn-sm" href="${escapeHtml(cliUrl)}" download="todo_cli.py" target="_blank" rel="noopener">⬇ 下载单文件 todo_cli.py</a>
        </div>

        <div class="form-field">
          <label>1. 跨项目零依赖接入（任意目录下载单文件 CLI 即用）</label>
          <div class="agent-guide-code" id="ag-cross-cli">${escapeHtml(crossRepoCli)}</div>
        </div>

        <div class="form-field" style="margin-top:10px;">
          <label>2. 发给任意 Agent 的一键接单 Prompt</label>
          <div class="agent-guide-code" id="ag-prompt">${escapeHtml(promptText)}</div>
        </div>

        <div class="form-field" style="margin-top:10px;">
          <label>3. 整体接入文档在线预览（实时同步 <code>${escapeHtml(guideUrl)}</code>）</label>
          <pre class="agent-guide-code agent-guide-doc" id="ag-doc-preview">${escapeHtml(fullGuideDoc)}</pre>
        </div>

        <div class="form-field" style="margin-top:10px;">
          <label>4. 发现端点（Machine-Readable）</label>
          <div class="agent-guide-code">Guide Markdown: ${escapeHtml(guideUrl)}
SKILL.md:       ${escapeHtml(skillUrl)}
llms.txt:       ${escapeHtml(todoUrl)}/llms.txt
Manifest JSON:  ${escapeHtml(apiBase)}/agent/manifest
Single CLI:     ${escapeHtml(cliUrl)}</div>
        </div>
      `,
      { wide: true }
    );

    const copyTextWithFeedback = async (text, toastMsg, fallbackTitle) => {
      try {
        await navigator.clipboard.writeText(text);
        showToast(toastMsg, 'success');
      } catch {
        window.prompt(fallbackTitle, text);
      }
    };

    document.getElementById('ag-copy-prompt')?.addEventListener('click', () => {
      copyTextWithFeedback(promptText, '已复制一键接单 Prompt，可直接发给任意 Agent', '复制以下 Prompt 发送给 Agent：');
    });

    document.getElementById('ag-copy-full-doc')?.addEventListener('click', () => {
      copyTextWithFeedback(fullGuideDoc, '已复制完整 Agent 接入文档 (Markdown)', '复制以下完整接入文档：');
    });

    if (state.mode === 'server') {
      try {
        const res = await fetch(`${apiBase}/agent/guide`, { cache: 'no-store' });
        if (res.ok) {
          const md = await res.text();
          if (md && md.trim()) {
            fullGuideDoc = md;
            const previewEl = document.getElementById('ag-doc-preview');
            if (previewEl) {
              previewEl.textContent = md;
            }
          }
        }
      } catch {
        // Keep local fallback guide
      }
    }
  }

  // Card Action Delegation
  async function handleCardAction(e) {
    const imgThumb = e.target.closest('img[data-action="preview-img"]');
    if (imgThumb) {
      const taskId = imgThumb.dataset.taskId;
      const idx = Number(imgThumb.dataset.imgIdx || 0);
      const taskObj = state.data.tasks.find((t) => t.id === taskId);
      const imgs = taskObj && Array.isArray(taskObj.images) && taskObj.images.length > 0
        ? taskObj.images
        : [imgThumb.dataset.src];
      openImageLightbox(imgs, idx);
      return;
    }
    const hintsEl = e.target.closest('.task-collapsed-hints');
    if (hintsEl) {
      const cardEl = hintsEl.closest('.task-card');
      const toggleBtn = cardEl && cardEl.querySelector('button[data-action="toggle-collapse"]');
      if (cardEl && cardEl.classList.contains('is-collapsed') && toggleBtn) {
        toggleCardCollapse(toggleBtn.dataset.col || 'CENTER', cardEl.dataset.id, cardEl);
      }
      return;
    }
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;
    const id = btn.dataset.id;
    if (action === 'toggle-collapse') {
      const colKey = btn.dataset.col || 'CENTER';
      const cardEl = btn.closest('.task-card');
      toggleCardCollapse(colKey, id, cardEl);
      return;
    }
    const task = state.data.tasks.find((t) => t.id === id);
    if (!task) return;

    try {
      if (action === 'claim') {
        const assignee = btn.dataset.assignee;
        await apiRequest('POST', `/api/tasks/${id}/claim`, {
          actor: state.operator,
          assignee,
        });
        showToast(`${assignee} 已认领「${task.title}」`, 'success');
        if (isMobileViewport() && (assignee === 'WX' || assignee === 'Amoe')) {
          applyMobileCol(assignee);
        }
      } else if (action === 'complete') {
        openCompleteModal(task);
      } else if (action === 'edit') {
        openEditModal(task);
      } else if (action === 'release') {
        await apiRequest('POST', `/api/tasks/${id}/release`, { actor: state.operator });
        showToast(`「${task.title}」已退回总表`, 'info');
      } else if (action === 'transfer') {
        const target = btn.dataset.target;
        await apiRequest('POST', `/api/tasks/${id}/transfer`, {
          actor: state.operator,
          target,
        });
        showToast(`「${task.title}」已转交给 ${target}`, 'info');
      } else if (action === 'reopen') {
        openReopenModal(task);
      } else if (action === 'preview-att') {
        const attId = btn.dataset.attId;
        const att = (task.attachments || []).find((a) => a.id === attId);
        if (att) openAttachmentPreviewModal(task, att);
      } else if (action === 'history') {
        openTaskHistoryModal(task);
      } else if (action === 'copy-agent-prompt') {
        const baseUrl = window.location.origin;
        const basePath = window.location.pathname.startsWith('/todo') ? '/todo' : '';
        const apiBase = `${baseUrl}${basePath}/api`;
        const atts = Array.isArray(task.attachments) ? task.attachments : [];
        const attLines = atts.length > 0
          ? `\n   附件列表（可用 \`uv run python -m server.todo_cli read-attachment ${task.id}\` 直读或 GET ?as=json）：\n${atts.map((a) => `   - ${a.name} (${formatBytes(a.size)}): ${baseUrl}${a.url}`).join('\n')}`
          : '';
        const prompt = `请处理 Team Todo 任务 [${task.id}]「${task.title}」。\n1) 查看任务、截图与文件附件: uv run python -m server.todo_cli show ${task.id} --include-attachments --save-images data/todo_images --save-attachments data/todo_files (或 GET ${apiBase}/tasks/${task.id}?include_attachments=1)${attLines}\n2) 认领任务: uv run python -m server.todo_cli claim ${task.id} --agent claude-coder\n3) 完成后上报: uv run python -m server.todo_cli complete ${task.id} --agent claude-coder --note "修改说明"`;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(prompt);
          showToast('已复制 Agent 派单指令，可直接粘贴给 Agent 执行', 'success');
        } else {
          window.prompt('复制以下指令给 Agent：', prompt);
        }
      } else if (action === 'delete') {
        if (!window.confirm(`确定删除任务「${task.title}」吗？删除操作也会记入总修改记录。`)) {
          return;
        }
        await apiRequest('DELETE', `/api/tasks/${id}`, { actor: state.operator });
        showToast('任务已删除', 'warn');
      }
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  // Export & Import
  function downloadFile(filename, content, mimeType) {
    const blob = new Blob([content], { type: mimeType });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  function exportMarkdownReport() {
    const now = formatTime(new Date().toISOString());
    const tasks = state.data.tasks;
    const logs = state.data.logs;

    const lines = [];
    lines.push(`# WX & Amoe 协作 Todo 与修改记录报告`);
    lines.push(`导出时间：${now}`);
    lines.push('');
    lines.push(`## 概览`);
    lines.push(`- 总任务数：${tasks.length}`);
    lines.push(`- 待认领：${tasks.filter((t) => t.status === 'unclaimed').length}`);
    lines.push(`- WX 进行中：${tasks.filter((t) => t.assignee === 'WX' && t.status === 'claimed').length}`);
    lines.push(`- Amoe 进行中：${tasks.filter((t) => t.assignee === 'Amoe' && t.status === 'claimed').length}`);
    lines.push(`- 已完成：${tasks.filter((t) => t.status === 'completed').length}`);
    lines.push('');
    lines.push(`## 任务清单`);
    for (const t of tasks) {
      const statusText =
        t.status === 'unclaimed'
          ? '待认领'
          : t.status === 'claimed'
          ? `${t.assignee} 进行中`
          : `已完成（${t.completedBy || t.assignee}）`;
      const mod = t.moduleTag ? ` [#${t.moduleTag}]` : '';
      const typeMark = t.type === 'bug' ? ' [🐞 Bug]' : '';
      const note = t.completionNote ? ` — 修改说明：${t.completionNote}` : '';
      lines.push(`- [${t.status === 'completed' ? 'x' : ' '}] **${t.title}**${typeMark}${mod} | 状态：${statusText}${note}`);
    }
    lines.push('');
    lines.push(`## 总修改记录（共 ${logs.length} 条）`);
    for (const l of logs) {
      const meta = ACTION_META[l.action] || { label: l.action };
      const title = l.taskTitle ? `「${l.taskTitle}」` : '';
      lines.push(`- \`${formatTime(l.timestamp)}\` **${l.actor}** [${meta.label}] ${title}：${l.details}`);
    }

    const stamp = new Date().toISOString().slice(0, 10);
    downloadFile(`WX-Amoe-Todo-Report-${stamp}.md`, lines.join('\n'), 'text/markdown;charset=utf-8');
    showToast('已导出 Markdown 报告', 'success');
  }

  function exportJsonBackup() {
    const stamp = new Date().toISOString().slice(0, 10);
    downloadFile(
      `WX-Amoe-Todo-Backup-${stamp}.json`,
      JSON.stringify(state.data, null, 2),
      'application/json;charset=utf-8'
    );
    showToast('已导出 JSON 备份', 'success');
  }

  // Event Listeners
  function bindEvents() {
    // Mobile-only column switcher
    applyMobileCol(state.mobileCol);
    el.mobileTabs.forEach((btn) => {
      btn.addEventListener('click', () => {
        applyMobileCol(btn.dataset.mobileCol);
      });
    });

    // Operator switch
    el.opBtns.forEach((btn) => {
      const op = btn.dataset.operator;
      btn.classList.toggle('active', op === state.operator);
      btn.addEventListener('click', () => {
        state.operator = op;
        localStorage.setItem(OPERATOR_KEY, op);
        el.opBtns.forEach((b) => b.classList.toggle('active', b.dataset.operator === op));
        showToast(`已切换当前操作人为：${op}`, 'info');
      });
    });

    // Filter tabs across columns
    document.querySelectorAll('.filter-tabs').forEach((group) => {
      const col = group.dataset.col;
      group.addEventListener('click', (e) => {
        const btn = e.target.closest('.tab-btn');
        if (!btn) return;
        group.querySelectorAll('.tab-btn').forEach((b) => b.classList.remove('active'));
        btn.classList.add('active');
        state.filters[col] = btn.dataset.filter;
        if (col === 'CENTER' || col === 'CENTER_TYPE') renderCenterColumn();
        if (col === 'WX') renderPersonColumn('WX', el.listWx);
        if (col === 'Amoe') renderPersonColumn('Amoe', el.listAmoe);
      });
    });

    // Column collapse/expand all buttons
    document.querySelectorAll('button[data-collapse-col]').forEach((btn) => {
      btn.addEventListener('click', () => {
        toggleColumnCollapse(btn.dataset.collapseCol);
      });
    });

    // Chat-like Quick Composer
    const COMPOSER_COLLAPSED_KEY = 'teamTodoComposerCollapsed';

    function autoResizeTextarea() {
      el.inputContent.style.height = 'auto';
      el.inputContent.style.height = `${Math.min(el.inputContent.scrollHeight, 140)}px`;
    }

    function setComposerCollapsed(collapsed, persist = true) {
      el.addForm.classList.toggle('is-collapsed', collapsed);
      if (el.composerToggle) {
        el.composerToggle.textContent = collapsed ? '＋ 新建任务 ▾' : '收起 ▴';
        el.composerToggle.title = collapsed
          ? '展开新建任务区域'
          : '收起新建任务区域，给下方列表腾出空间';
        el.composerToggle.setAttribute('aria-expanded', String(!collapsed));
      }
      if (!collapsed) autoResizeTextarea();
      if (persist) {
        try {
          window.localStorage.setItem(COMPOSER_COLLAPSED_KEY, collapsed ? '1' : '0');
        } catch {
          /* localStorage unavailable (private mode) — collapse still works for this session */
        }
      }
    }

    if (el.composerToggle) {
      el.composerToggle.addEventListener('click', () => {
        const nextCollapsed = !el.addForm.classList.contains('is-collapsed');
        setComposerCollapsed(nextCollapsed);
        if (!nextCollapsed) el.inputContent.focus();
      });
    }

    try {
      setComposerCollapsed(window.localStorage.getItem(COMPOSER_COLLAPSED_KEY) === '1', false);
    } catch {
      setComposerCollapsed(false, false);
    }

    async function submitComposer() {
      const rawText = el.inputContent.value.trim();
      const note = el.inputNote.value.trim();
      const images = [...state.draftImages];
      const pendingAttFiles = [...state.draftAttachments];

      if (!rawText && !note && images.length === 0 && pendingAttFiles.length === 0) {
        showToast('请输入文字、备注、图片或上传附件', 'warn');
        el.inputContent.focus();
        return;
      }

      const lines = rawText ? rawText.split(/\r?\n/) : [];
      const firstLine = (lines[0] || '').trim();
      const restDesc = lines.slice(1).join('\n').trim();

      let title = firstLine;
      let description = restDesc;
      if (firstLine.length > 60) {
        title = `${firstLine.slice(0, 60)}...`;
        description = rawText;
      }

      try {
        let attachments = [];
        if (pendingAttFiles.length > 0) {
          attachments =
            state.mode === 'server'
              ? await uploadAttachmentFiles(pendingAttFiles)
              : await prepareLocalAttachments(pendingAttFiles);
        }
        await apiRequest('POST', '/api/tasks', {
          actor: state.operator,
          title,
          description,
          note,
          type: el.inputType ? el.inputType.value : 'task',
          priority: el.inputPriority ? el.inputPriority.value : 'medium',
          agentReady: el.inputAgentReady ? el.inputAgentReady.checked : true,
          targetAgent: el.inputTargetAgent ? el.inputTargetAgent.value.trim() : '',
          images,
          attachments,
        });
        el.inputContent.value = '';
        el.inputNote.value = '';
        if (el.inputTargetAgent) el.inputTargetAgent.value = '';
        state.draftImages = [];
        state.draftAttachments = [];
        renderDraftImages();
        renderDraftAttachments();
        autoResizeTextarea();
        el.overlapWarning.classList.add('hidden');
        showToast('已添加到总 Todo List', 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    }

    el.inputContent.addEventListener('input', () => {
      autoResizeTextarea();
      checkOverlapWarning();
    });
    el.inputNote.addEventListener('input', checkOverlapWarning);

    el.inputContent.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        submitComposer();
      }
    });

    document.addEventListener('paste', async (e) => {
      if (!el.modalBackdrop.classList.contains('hidden')) return;
      const active = document.activeElement;
      const inOtherInput =
        active &&
        (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA') &&
        !el.addForm.contains(active);
      if (inOtherInput) return;

      const { imageFiles, otherFiles, dataUrls } = extractClipboardFilesAndUrls(e.clipboardData);
      if (imageFiles.length > 0 || otherFiles.length > 0) {
        e.preventDefault();
        setComposerCollapsed(false);
        const imgAdded = imageFiles.length > 0 ? await appendDraftImageFiles(imageFiles) : 0;
        const fileAdded = otherFiles.length > 0 ? appendDraftAttachmentFiles(otherFiles) : 0;
        const parts = [];
        if (imgAdded > 0) parts.push(`${imgAdded} 张图片`);
        if (fileAdded > 0) parts.push(`${fileAdded} 个文件附件`);
        if (parts.length > 0) showToast(`已粘贴 ${parts.join('、')}`, 'info');
        return;
      }
      if (dataUrls.length > 0) {
        e.preventDefault();
        let added = 0;
        for (const url of dataUrls) {
          if (state.draftImages.length >= 6) break;
          state.draftImages.push(url);
          added += 1;
        }
        renderDraftImages();
        if (added > 0) showToast(`已粘贴 ${added} 张图片`, 'info');
        return;
      }

      // If user pasted into empty composer or non-text focus without file items, try async clipboard API
      const plainText = e.clipboardData ? e.clipboardData.getData('text/plain') : '';
      if (!plainText && navigator.clipboard && typeof navigator.clipboard.read === 'function') {
        await readImagesFromNavigatorClipboard(true);
      }
    });

    el.btnPasteClipboard.addEventListener('click', () => {
      readImagesFromNavigatorClipboard(false);
    });

    let composerDragDepth = 0;
    el.addForm.addEventListener('dragenter', (e) => {
      e.preventDefault();
      if (el.addForm.classList.contains('is-collapsed')) setComposerCollapsed(false);
      composerDragDepth += 1;
      el.addForm.classList.add('drag-over');
    });
    el.addForm.addEventListener('dragover', (e) => {
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
      el.addForm.classList.add('drag-over');
    });
    el.addForm.addEventListener('dragleave', () => {
      composerDragDepth = Math.max(0, composerDragDepth - 1);
      if (composerDragDepth === 0) {
        el.addForm.classList.remove('drag-over');
      }
    });
    el.addForm.addEventListener('drop', async (e) => {
      e.preventDefault();
      composerDragDepth = 0;
      el.addForm.classList.remove('drag-over');
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
        await appendDraftMixedFiles(e.dataTransfer.files, true);
      }
    });

    el.btnPickImage.addEventListener('click', () => {
      el.imageFileInput.click();
    });
    el.imageFileInput.addEventListener('change', async (e) => {
      await appendDraftImageFiles(e.target.files);
      e.target.value = '';
    });

    if (el.btnPickFile && el.attachmentFileInput) {
      el.btnPickFile.addEventListener('click', () => {
        el.attachmentFileInput.click();
      });
      el.attachmentFileInput.addEventListener('change', async (e) => {
        await appendDraftMixedFiles(e.target.files, true);
        e.target.value = '';
      });
    }

    el.composerImages.addEventListener('click', (e) => {
      const delBtn = e.target.closest('button[data-draft-del]');
      if (!delBtn) return;
      const idx = Number(delBtn.dataset.draftDel);
      state.draftImages.splice(idx, 1);
      renderDraftImages();
    });

    if (el.composerAttachments) {
      el.composerAttachments.addEventListener('click', (e) => {
        const delBtn = e.target.closest('button[data-draft-att-del]');
        if (!delBtn) return;
        const idx = Number(delBtn.dataset.draftAttDel);
        state.draftAttachments.splice(idx, 1);
        renderDraftAttachments();
      });
    }

    el.addForm.addEventListener('submit', (e) => {
      e.preventDefault();
      submitComposer();
    });

    // Center search
    el.centerSearch.addEventListener('input', () => {
      state.filters.centerSearch = el.centerSearch.value;
      renderCenterColumn();
    });

    // Card action delegation
    el.listCenter.addEventListener('click', handleCardAction);
    el.listWx.addEventListener('click', handleCardAction);
    el.listAmoe.addEventListener('click', handleCardAction);

    // Log drawer
    const openLogDrawer = () => {
      el.logBackdrop.classList.remove('hidden');
      el.logDrawer.classList.remove('hidden');
      renderLogDrawer();
    };
    const closeLogDrawer = () => {
      el.logBackdrop.classList.add('hidden');
      el.logDrawer.classList.add('hidden');
    };

    el.btnOpenLog.addEventListener('click', openLogDrawer);
    if (el.btnAgentGuide) {
      el.btnAgentGuide.addEventListener('click', openAgentGuideModal);
    }
    el.btnTickerMore.addEventListener('click', openLogDrawer);
    el.btnCloseLog.addEventListener('click', closeLogDrawer);
    el.logBackdrop.addEventListener('click', closeLogDrawer);

    el.logSearch.addEventListener('input', () => {
      state.filters.logSearch = el.logSearch.value;
      renderLogDrawer();
    });
    el.logFilterActor.addEventListener('change', () => {
      state.filters.logActor = el.logFilterActor.value;
      renderLogDrawer();
    });
    el.logFilterAction.addEventListener('change', () => {
      state.filters.logAction = el.logFilterAction.value;
      renderLogDrawer();
    });
    el.btnDrawerExportMd.addEventListener('click', exportMarkdownReport);

    // Data menu
    el.btnDataMenu.addEventListener('click', (e) => {
      e.stopPropagation();
      el.dataMenu.classList.toggle('hidden');
    });
    document.addEventListener('click', () => {
      el.dataMenu.classList.add('hidden');
    });
    el.btnExportMd.addEventListener('click', exportMarkdownReport);
    el.btnExportJson.addEventListener('click', exportJsonBackup);
    el.btnImportJson.addEventListener('click', () => {
      el.importFileInput.click();
    });
    el.importFileInput.addEventListener('change', async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        await apiRequest('POST', '/api/import', {
          actor: state.operator,
          data: parsed,
        });
        showToast('备份导入成功', 'success');
      } catch (err) {
        showToast(`导入失败：${err.message}`, 'error');
      } finally {
        e.target.value = '';
      }
    });

    // Lightbox events
    el.lbClose.addEventListener('click', closeLightbox);
    el.lbPrev.addEventListener('click', () => showLightboxImage(lightboxState.index - 1));
    el.lbNext.addEventListener('click', () => showLightboxImage(lightboxState.index + 1));
    el.lbZoomIn.addEventListener('click', () => setLightboxZoom(lightboxState.scale * 1.25));
    el.lbZoomOut.addEventListener('click', () => setLightboxZoom(lightboxState.scale / 1.25));
    el.lbFit.addEventListener('click', () => {
      lightboxState.tx = 0;
      lightboxState.ty = 0;
      lightboxState.fitScale = computeFitScale();
      setLightboxZoom(lightboxState.fitScale);
    });
    el.lbActual.addEventListener('click', () => {
      lightboxState.tx = 0;
      lightboxState.ty = 0;
      setLightboxZoom(1);
    });

    el.lightboxStage.addEventListener(
      'wheel',
      (e) => {
        if (el.lightboxBackdrop.classList.contains('hidden')) return;
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
        setLightboxZoom(lightboxState.scale * factor);
      },
      { passive: false }
    );

    el.lightboxImg.addEventListener('dblclick', (e) => {
      e.stopPropagation();
      lightboxState.tx = 0;
      lightboxState.ty = 0;
      const nearFit = Math.abs(lightboxState.scale - lightboxState.fitScale) < 0.08;
      setLightboxZoom(nearFit ? Math.max(1.5, lightboxState.fitScale * 1.8) : lightboxState.fitScale);
    });

    el.lightboxStage.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      if (e.target === el.lightboxStage) {
        // Click outside image closes lightbox if not dragged
        lightboxState.clickedBackdrop = true;
      } else {
        lightboxState.clickedBackdrop = false;
      }
      lightboxState.dragging = true;
      lightboxState.moved = false;
      lightboxState.startX = e.clientX;
      lightboxState.startY = e.clientY;
      lightboxState.startTx = lightboxState.tx;
      lightboxState.startTy = lightboxState.ty;
      el.lightboxStage.classList.add('dragging');
    });

    window.addEventListener('mousemove', (e) => {
      if (!lightboxState.dragging) return;
      const dx = e.clientX - lightboxState.startX;
      const dy = e.clientY - lightboxState.startY;
      if (Math.abs(dx) > 4 || Math.abs(dy) > 4) {
        lightboxState.moved = true;
      }
      lightboxState.tx = lightboxState.startTx + dx;
      lightboxState.ty = lightboxState.startTy + dy;
      applyLightboxTransform();
    });

    window.addEventListener('mouseup', () => {
      if (!lightboxState.dragging) return;
      const shouldClose = lightboxState.clickedBackdrop && !lightboxState.moved;
      lightboxState.dragging = false;
      el.lightboxStage.classList.remove('dragging');
      if (shouldClose) closeLightbox();
    });

    // Modal close
    el.btnModalClose.addEventListener('click', closeModal);
    el.modalBackdrop.addEventListener('click', (e) => {
      if (e.target === el.modalBackdrop) closeModal();
    });
    document.addEventListener('keydown', (e) => {
      if (!el.lightboxBackdrop.classList.contains('hidden')) {
        if (e.key === 'Escape') {
          closeLightbox();
          return;
        }
        if (e.key === 'ArrowLeft' && lightboxState.images.length > 1) {
          showLightboxImage(lightboxState.index - 1);
          return;
        }
        if (e.key === 'ArrowRight' && lightboxState.images.length > 1) {
          showLightboxImage(lightboxState.index + 1);
          return;
        }
        if (e.key === '+' || e.key === '=') {
          setLightboxZoom(lightboxState.scale * 1.25);
          return;
        }
        if (e.key === '-') {
          setLightboxZoom(lightboxState.scale / 1.25);
          return;
        }
      }
      if (e.key === 'Escape') {
        closeModal();
        closeLogDrawer();
      }
    });
  }

  bindEvents();
  initSync();
})();
