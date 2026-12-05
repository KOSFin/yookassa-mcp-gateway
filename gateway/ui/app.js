(() => {
  'use strict';

  const VIEWS = ['home', 'connect', 'approvals', 'scenarios', 'tools', 'access', 'sandbox', 'webhooks', 'logs', 'about'];
  const VIEW_TO_GROUP = {
    home: 'operations',
    approvals: 'operations',
    logs: 'operations',
    connect: 'integration',
    tools: 'integration',
    scenarios: 'integration',
    sandbox: 'integration',
    webhooks: 'integration',
    access: 'settings',
    about: 'settings'
  };
  const DEFAULT_ORIGIN = 'https://yookassa.ruka.me';
  const POLL_INTERVAL_MS = 10000;
  const ADMIN_KEY_STORAGE = 'yoogate_admin_key';
  const SIDEBAR_COLLAPSED_KEY = 'yoogate_sidebar_collapsed';
  const DRAWER_IDS = ['detail-drawer', 'settings-drawer', 'help-drawer'];

  const TIPS = {
    HITL: {
      title: 'HITL — подтверждение человеком',
      body: 'Операции возврата, удаления и платежи выше заданного порога ставятся на паузу и выполняются только после одобрения оператором.'
    },
    'Dry-Run': {
      title: 'Dry-Run — репетиция плана',
      body: 'Шлюз выполняет только безопасные операции чтения, а мутации симулирует и возвращает сводку: какие ID затронуты, сумму и флаги риска.'
    },
    OpenAPI: {
      title: 'Спецификация OpenAPI',
      body: 'Файл specs/yookassa.yaml описывает методы ЮKassa REST API v3. Шлюз автоматически превращает его в каталог инструментов и обновляет без перезапуска.'
    },
    Overlay: {
      title: 'OpenAPI Overlay',
      body: 'Позволяет добавить недостающий REST-метод поверх базовой спецификации на лету, без правки исходного YAML-файла.'
    },
    'Code Mode': {
      title: 'Code Mode (Monty)',
      body: 'Запуск короткого Python-выражения в изолированной песочнице для нестандартной выборки и проекции полей каталога инструментов.'
    },
    '54-ФЗ': {
      title: 'Фискальный чек 54-ФЗ',
      body: 'Передача позиций корзины, ставки НДС и контакта покупателя (receipt) вместе с платежом для автоматической отправки чека через ЮKassa.'
    },
    Compact: {
      title: 'Компактный режим (compact)',
      body: 'Урезает глубоко вложенные описания JSON-схем, чтобы ответ поиска укладывался в минимальный объём токенов для LLM.'
    },
    RBAC: {
      title: 'Ролевой доступ (RBAC)',
      body: 'Ограничивает для каждого AI-агента допустимые HTTP/MCP методы, список инструментов и максимальную сумму одной операции в рублях.'
    },
    'Idempotence-Key': {
      title: 'Ключ идемпотентности',
      body: 'Уникальный заголовок запроса ЮKassa, который защищает от двойного списания или повторного возврата при сетевых повторах.'
    }
  };

  const state = {
    view: 'home',
    accountId: 'shop_1551443',
    adminKey: sessionStorage.getItem(ADMIN_KEY_STORAGE) || '',
    sidebarCollapsed: localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1',
    testBannerDismissed: false,
    adminAuthEnabled: false,
    adminUnlocked: false,
    demoMode: true,
    health: {},
    metrics: {},
    tools: [],
    mappingByName: new Map(),
    mappingSpecHash: null,
    overlayOps: [],
    packs: [],
    actions: [],
    approvals: [],
    policy: { enabled: false, amount_threshold: 10000 },
    roles: [],
    agents: [],
    accounts: [],
    webhooksRules: [],
    webhooksEvents: [],
    authStatus: null,
    events: [],
    connectClient: 'cursor',
    connectAgentId: '',
    approvalsFilter: 'pending',
    toolsFilter: 'all',
    toolsQuery: '',
    showMockPacks: false,
    sandboxSearchMode: 'filter',
    selectedRoleTools: new Set(),
    activeDrawerId: null,
    drawerCloseTimer: null,
    drawerContext: null,
    drawerTab: 'overview',
    dashboardFallback: false,
    lastIssuedTokens: new Map(),
    refreshSeq: 0,
    pollPausedUntil: 0
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatInt(num) {
    const n = Number(num);
    if (!Number.isFinite(n)) return '0';
    return Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, '\u00A0');
  }

  function formatPercent(num) {
    const n = Number(num);
    if (!Number.isFinite(n)) return '0%';
    return n.toFixed(1).replace('.', ',') + '%';
  }

  function pluralRu(n, forms) {
    const abs = Math.abs(Math.trunc(Number(n) || 0));
    const mod10 = abs % 10;
    const mod100 = abs % 100;
    if (mod10 === 1 && mod100 !== 11) return forms[0];
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return forms[1];
    return forms[2];
  }

  function formatKB(bytes) {
    const b = Number(bytes) || 0;
    const kb = b / 1024;
    if (kb >= 100) return `${formatInt(Math.round(kb))}\u00A0КБ`;
    return `${kb.toFixed(1).replace('.', ',')}\u00A0КБ`;
  }

  function formatRubFromMinor(minor) {
    if (minor === null || minor === undefined || Number.isNaN(Number(minor))) return '—';
    const val = Number(minor) / 100;
    const hasFraction = Math.abs(val - Math.round(val)) > 0.001;
    const parts = (hasFraction ? val.toFixed(2) : Math.round(val).toString()).split('.');
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, '\u00A0');
    return `${parts.join(',')}\u00A0₽`;
  }

  function formatRubInputValue(minor) {
    const n = Number(minor);
    if (!Number.isFinite(n)) return '';
    const rub = n / 100;
    return Number.isInteger(rub) ? String(rub) : rub.toFixed(2);
  }

  /**
   * Parse a ruble amount typed by the operator. Returns { ok, minor, error }.
   * Blank / whitespace input is NEVER coerced to 0: it is either null (allowEmpty) or an error.
   */
  function parseRubInput(rawValue, { allowEmpty = false } = {}) {
    const raw = String(rawValue ?? '').trim().replace(',', '.');
    if (raw === '') {
      return allowEmpty ? { ok: true, minor: null } : { ok: false, error: 'Укажите сумму в рублях' };
    }
    const val = Number(raw);
    if (!Number.isFinite(val) || val < 0) {
      return { ok: false, error: 'Сумма должна быть неотрицательным числом' };
    }
    return { ok: true, minor: Math.round(val * 100) };
  }

  function validateRubField(input, opts) {
    if (!input) return { ok: true, minor: null };
    const parsed = parseRubInput(input.value, opts);
    input.setCustomValidity(parsed.ok ? '' : parsed.error);
    input.setAttribute('aria-invalid', parsed.ok ? 'false' : 'true');
    if (!parsed.ok) {
      input.reportValidity();
      input.focus();
      showToast(parsed.error, 'error');
    }
    return parsed;
  }

  /** Typographic polish for server-provided trace / risk strings. */
  function prettyText(value) {
    return String(value ?? '')
      .replace(/\s*->\s*/g, ' → ')
      .replace(/>=/g, '≥')
      .replace(/<=/g, '≤');
  }

  /** Normalise lowercase brand mentions in upstream MCP descriptions. */
  function normalizeBrand(value) {
    return String(value ?? '').replace(/\byookassa\b(?![./_-])/g, 'ЮKassa');
  }

  function formatTime(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(11, 19) || String(iso);
    return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function formatDateTime(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString('ru-RU', {
      day: '2-digit',
      month: '2-digit',
      hour: '2-digit',
      minute: '2-digit'
    });
  }

  function extractShopNumber(accountId) {
    const clean = String(accountId || 'shop_1551443').replace(/^@/, '');
    const m = clean.match(/^shop[_-]?(\d+)$/i);
    return m ? m[1] : clean;
  }

  function formatShopTitle(accountId) {
    const num = extractShopNumber(accountId);
    return /^\d+$/.test(num) ? `ShopID ${num}` : num;
  }

  function publicBaseOrigin() {
    const host = window.location.hostname;
    if (!host || host === 'localhost' || host === '127.0.0.1' || host === '0.0.0.0') {
      return DEFAULT_ORIGIN;
    }
    return window.location.origin;
  }

  function showToast(message, variant = 'default') {
    const region = $('toast-region');
    if (!region) return;
    const el = document.createElement('div');
    el.className = `toast${variant === 'error' ? ' toast--error' : variant === 'ok' ? ' toast--ok' : ''}`;
    el.textContent = message;
    region.appendChild(el);
    window.setTimeout(() => {
      el.remove();
    }, 3400);
  }

  async function copyText(text, successMsg = 'Скопировано в буфер обмена') {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      showToast(successMsg, 'ok');
    } catch {
      showToast('Не удалось скопировать текст', 'error');
    }
  }

  function buildHeaders(extra = {}) {
    const headers = { ...extra };
    if (state.adminKey) headers['X-Admin-Key'] = state.adminKey;
    if (state.accountId) headers['X-Account-Id'] = state.accountId;
    return headers;
  }

  async function apiFetch(url, options = {}) {
    const headers = buildHeaders(options.headers || {});
    if (options.body && typeof options.body === 'object' && !(options.body instanceof FormData)) {
      headers['Content-Type'] = 'application/json';
      options = { ...options, body: JSON.stringify(options.body) };
    }
    const resp = await fetch(url, { ...options, headers });
    const text = await resp.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = { raw: text };
      }
    }
    const retryAfterRaw = resp.headers.get('Retry-After');
    const retryAfter = retryAfterRaw !== null && Number.isFinite(Number(retryAfterRaw))
      ? Math.max(1, Math.ceil(Number(retryAfterRaw)))
      : null;
    if (resp.status === 429) pausePolling(retryAfter);
    return { ok: resp.ok, status: resp.status, data, retryAfter };
  }

  /** Respect 429 Retry-After: silent auto-refresh stays paused until it expires. */
  function pausePolling(retryAfterSec) {
    const secs = Number.isFinite(Number(retryAfterSec)) && Number(retryAfterSec) > 0 ? Number(retryAfterSec) : 30;
    state.pollPausedUntil = Math.max(state.pollPausedUntil, Date.now() + secs * 1000);
  }

  /** Human-readable, honest error text for a failed apiFetch result. */
  function describeHttpError(res, fallbackMsg = 'Ошибка запроса') {
    const serverMsg = res && res.data && typeof res.data.error === 'string' ? res.data.error : '';
    if (!res) return fallbackMsg;
    if (res.status === 429) {
      const wait = res.retryAfter || 30;
      return `Слишком много запросов. Повторите через ${wait} с.`;
    }
    if (res.status === 401) return serverMsg || 'Требуется ключ администратора';
    if (res.status === 403) return serverMsg || 'Доступ запрещён для текущего ключа';
    if (res.status >= 500) return `Сервер временно недоступен (HTTP ${res.status})`;
    return serverMsg || `${fallbackMsg} (HTTP ${res.status})`;
  }

  function clearIssuedTokens(agentId = null) {
    if (agentId) {
      state.lastIssuedTokens.delete(agentId);
      if (state.connectAgentId === agentId) state.connectAgentId = '';
    } else {
      state.lastIssuedTokens.clear();
      state.connectAgentId = '';
    }
    const banner = $('token-reveal-banner');
    const value = $('token-reveal-value');
    if (banner) banner.hidden = true;
    if (value) value.value = '';
  }

  async function switchAccount(accountId) {
    if (!accountId || accountId === state.accountId) return;
    state.accountId = accountId;
    clearIssuedTokens();
    state.approvals = [];
    state.actions = [];
    state.agents = [];
    state.events = [];
    state.mappingByName = new Map();
    state.mappingSpecHash = null;
    await refreshDashboard();
  }

  function resolveToolName(candidates) {
    const names = new Set(state.tools.map((t) => t.name));
    for (const c of candidates) {
      if (names.has(c)) return c;
    }
    return candidates[0];
  }

  function extractPlanAmountMinor(plan) {
    if (!plan || !Array.isArray(plan.steps)) return null;
    let maxMinor = null;
    for (const step of plan.steps) {
      const args = step && step.arguments ? step.arguments : {};
      const candidates = [args.amount, args.body && args.body.amount];
      for (const amt of candidates) {
        if (amt === undefined || amt === null) continue;
        let minor = null;
        if (typeof amt === 'number' && Number.isFinite(amt)) {
          minor = Math.round(Math.abs(amt));
        } else if (typeof amt === 'string') {
          const parsed = Number.parseFloat(amt);
          if (Number.isFinite(parsed)) minor = Math.round(Math.abs(parsed) * 100);
        } else if (typeof amt === 'object' && amt.value !== undefined) {
          const parsed = Number.parseFloat(String(amt.value));
          if (Number.isFinite(parsed)) minor = Math.round(Math.abs(parsed) * 100);
        }
        if (minor !== null && (maxMinor === null || minor > maxMinor)) {
          maxMinor = minor;
        }
      }
    }
    return maxMinor;
  }

  /* =========================================================
     Sidebar Collapse & Accordion
     ========================================================= */

  function applySidebarCollapsed() {
    const shell = $('lk-shell');
    const btn = $('sidebar-collapse-btn');
    if (shell) shell.classList.toggle('is-collapsed', state.sidebarCollapsed);
    if (btn) {
      btn.setAttribute('aria-expanded', String(!state.sidebarCollapsed));
      btn.setAttribute('aria-label', state.sidebarCollapsed ? 'Развернуть меню' : 'Свернуть меню');
    }
  }

  function setSidebarCollapsed(collapsed) {
    state.sidebarCollapsed = Boolean(collapsed);
    try {
      localStorage.setItem(SIDEBAR_COLLAPSED_KEY, state.sidebarCollapsed ? '1' : '0');
    } catch {
      // ignore storage errors
    }
    applySidebarCollapsed();
  }

  function openMobileSidebar() {
    const sidebar = $('sidebar');
    const backdrop = $('mobile-backdrop');
    const btn = $('mobile-menu-btn');
    if (sidebar) sidebar.classList.add('is-mobile-open');
    if (backdrop) backdrop.hidden = false;
    if (btn) btn.setAttribute('aria-expanded', 'true');
  }

  function closeMobileSidebar() {
    const sidebar = $('sidebar');
    const backdrop = $('mobile-backdrop');
    const btn = $('mobile-menu-btn');
    if (sidebar) sidebar.classList.remove('is-mobile-open');
    if (backdrop) backdrop.hidden = true;
    if (btn) btn.setAttribute('aria-expanded', 'false');
  }

  /* =========================================================
     Slide-Over Drawers (Light Translucent Veil + Smooth Slide)
     ========================================================= */

  function openDrawerById(drawerId) {
    if (state.drawerCloseTimer) {
      clearTimeout(state.drawerCloseTimer);
      state.drawerCloseTimer = null;
    }

    DRAWER_IDS.forEach((id) => {
      const el = $(id);
      if (el && id !== drawerId) {
        el.classList.remove('is-open');
        el.hidden = true;
      }
    });

    const backdrop = $('drawer-backdrop');
    const drawer = $(drawerId);
    if (!drawer || !backdrop) return;

    state.activeDrawerId = drawerId;
    backdrop.hidden = false;
    drawer.hidden = false;

    requestAnimationFrame(() => {
      backdrop.classList.add('is-open');
      drawer.classList.add('is-open');
    });
  }

  function closeDrawers(immediate = false) {
    if (state.drawerCloseTimer) {
      clearTimeout(state.drawerCloseTimer);
      state.drawerCloseTimer = null;
    }
    const backdrop = $('drawer-backdrop');
    const finalize = () => {
      if (backdrop) {
        backdrop.classList.remove('is-open');
        backdrop.hidden = true;
      }
      DRAWER_IDS.forEach((id) => {
        const el = $(id);
        if (el) {
          el.classList.remove('is-open');
          el.hidden = true;
        }
      });
      state.activeDrawerId = null;
      state.drawerContext = null;
    };

    if (immediate) {
      finalize();
      return;
    }

    if (backdrop) backdrop.classList.remove('is-open');
    DRAWER_IDS.forEach((id) => {
      const el = $(id);
      if (el) el.classList.remove('is-open');
    });
    state.drawerCloseTimer = window.setTimeout(finalize, 200);
  }

  /* =========================================================
     Data Loading & Polling
     ========================================================= */

  async function refreshDashboard(silent = false) {
    if (silent && Date.now() < state.pollPausedUntil) return;
    // Monotonic sequence: a late response for an older request / another account never wins.
    const seq = ++state.refreshSeq;
    const reqAccount = state.accountId;
    const isCurrent = () => seq === state.refreshSeq && reqAccount === state.accountId;
    const accQuery = reqAccount ? `?account_id=${encodeURIComponent(reqAccount)}` : '';
    if (!state.dashboardFallback) {
      const res = await apiFetch(`/api/dashboard${accQuery}`);
      if (!isCurrent()) return;
      if (res.ok && res.data) {
        applyDashboardPayload(res.data);
        await hydrateActiveView(true, isCurrent);
        if (!isCurrent()) return;
        renderAll();
        return;
      }
      if (res.status === 404 || res.status === 405) {
        state.dashboardFallback = true;
      } else {
        if (!silent) showToast(describeHttpError(res, 'Не удалось обновить данные'), 'error');
        return;
      }
    }

    await refreshFallback(isCurrent);
    if (!isCurrent()) return;
    await hydrateActiveView(true, isCurrent);
    if (!isCurrent()) return;
    renderAll();
  }

  async function refreshFallback(isCurrent = () => true) {
    const [h, m, c] = await Promise.all([
      apiFetch('/health'),
      apiFetch(`/metrics?account_id=${encodeURIComponent(state.accountId)}`),
      apiFetch('/catalog')
    ]);
    if (!isCurrent()) return;
    if (h.ok && h.data) {
      state.health = h.data;
      state.demoMode = Boolean(h.data.demo_mode);
    }
    if (m.ok && m.data) {
      state.metrics = m.data;
      state.events = Array.isArray(m.data.events) ? m.data.events : [];
    }
    if (c.ok && c.data && Array.isArray(c.data.tools)) {
      state.tools = c.data.tools;
    }
  }

  function applyDashboardPayload(d) {
    state.health = d.health || {};
    state.demoMode = d.demo_mode !== undefined ? Boolean(d.demo_mode) : Boolean(state.health.demo_mode);
    state.adminAuthEnabled = Boolean(d.admin_auth_enabled);
    state.adminUnlocked = Boolean(d.admin_unlocked);
    if (d.account_id) state.accountId = d.account_id;
    state.metrics = d.metrics || {};
    state.events = Array.isArray(d.events) ? d.events : (Array.isArray(state.metrics.events) ? state.metrics.events : []);
    state.tools = d.mapping_summary && Array.isArray(d.mapping_summary.tools) ? d.mapping_summary.tools : [];
    if (Array.isArray(d.packs)) state.packs = d.packs;
    if (Array.isArray(d.roles)) state.roles = d.roles;
    if (Array.isArray(d.agents)) state.agents = d.agents;
    if (Array.isArray(d.accounts)) {
      if (!state.adminUnlocked || state.accounts.length <= 1) {
        state.accounts = d.accounts;
      }
    }
    if (d.policy) state.policy = d.policy;

    if (Array.isArray(d.actions)) {
      const prevByName = new Map(state.actions.map((a) => [a.name, a]));
      state.actions = d.actions.map((a) => ({ ...(prevByName.get(a.name) || {}), ...a }));
    }
    if (Array.isArray(d.approvals)) {
      const prevById = new Map(state.approvals.map((a) => [a.id, a]));
      state.approvals = d.approvals.map((a) => ({ ...(prevById.get(a.id) || {}), ...a }));
    }
    if (Array.isArray(d.webhooks_rules)) {
      const prevRules = new Map(state.webhooksRules.map((r) => [r.id, r]));
      state.webhooksRules = d.webhooks_rules.map((r) => ({ ...(prevRules.get(r.id) || {}), ...r }));
    }
    if (Array.isArray(d.webhooks_events)) {
      state.webhooksEvents = d.webhooks_events;
    }
    if (Array.isArray(d.overlay_ops)) {
      state.overlayOps = d.overlay_ops;
    }
  }

  async function hydrateActiveView(silent = false, isCurrent = () => true) {
    const accountId = state.accountId;
    const fresh = () => isCurrent() && accountId === state.accountId;
    try {
      if (state.adminUnlocked) {
        const accRes = await apiFetch('/admin/accounts');
        if (fresh() && accRes.ok && accRes.data && Array.isArray(accRes.data.accounts)) {
          state.accounts = accRes.data.accounts;
        }
      }
      if (state.view === 'scenarios') {
        const res = await apiFetch(`/actions?account_id=${encodeURIComponent(accountId)}`);
        if (!fresh()) return;
        if (res.ok && res.data && Array.isArray(res.data.actions)) {
          state.actions = res.data.actions;
        }
        if (state.dashboardFallback) {
          const pk = await apiFetch(`/packs?account_id=${encodeURIComponent(accountId)}`);
          if (!fresh()) return;
          if (pk.ok && pk.data && Array.isArray(pk.data.packs)) state.packs = pk.data.packs;
        }
      } else if (state.view === 'approvals') {
        const res = await apiFetch('/approvals');
        if (!fresh()) return;
        if (res.ok && res.data && Array.isArray(res.data.approvals)) {
          // /approvals is global for admins: keep only the active account's queue.
          state.approvals = res.data.approvals.filter((a) => a && a.account_id === accountId);
        }
        if (state.dashboardFallback) {
          const pol = await apiFetch('/policy');
          if (!fresh()) return;
          if (pol.ok && pol.data) state.policy = pol.data;
        }
      } else if (state.view === 'tools') {
        const res = await apiFetch('/openapi/custom');
        if (!fresh()) return;
        if (res.ok && res.data && Array.isArray(res.data.items)) {
          state.overlayOps = res.data.items;
        }
      } else if (state.view === 'access' && state.dashboardFallback) {
        const [r, ag] = await Promise.all([apiFetch('/roles'), apiFetch('/agents')]);
        if (!fresh()) return;
        if (r.ok && r.data && Array.isArray(r.data.roles)) state.roles = r.data.roles;
        if (ag.ok && ag.data && Array.isArray(ag.data.agents)) {
          state.agents = ag.data.agents.filter((a) => !a.account_id || a.account_id === accountId);
        }
      } else if (state.view === 'webhooks') {
        const calls = [apiFetch('/auth/status')];
        if (state.adminUnlocked || state.dashboardFallback) {
          const q = `?account_id=${encodeURIComponent(accountId)}`;
          calls.push(apiFetch(`/webhooks/rules${q}`), apiFetch(`/webhooks/log${q}`));
        }
        const [authRes, rulesRes, logRes] = await Promise.all(calls);
        if (!fresh()) return;
        if (authRes && authRes.ok && authRes.data) state.authStatus = authRes.data;
        if (rulesRes && rulesRes.ok && rulesRes.data && Array.isArray(rulesRes.data.rules)) {
          state.webhooksRules = rulesRes.data.rules;
        }
        if (logRes && logRes.ok && logRes.data && Array.isArray(logRes.data.deliveries)) {
          state.webhooksEvents = logRes.data.deliveries;
        }
      }
    } catch {
      if (!silent) showToast('Не удалось загрузить дополнительные данные раздела', 'error');
    }
  }

  async function ensureMappingLoaded() {
    const currentHash = state.health.spec_hash || 'default';
    if (state.mappingByName.size > 0 && state.mappingSpecHash === currentHash) return;
    const res = await apiFetch(`/mapping?account_id=${encodeURIComponent(state.accountId)}`);
    if (res.ok && res.data && Array.isArray(res.data.items)) {
      state.mappingByName = new Map(res.data.items.map((item) => [item.name, item]));
      state.mappingSpecHash = res.data.spec_hash || currentHash;
    }
  }

  /* =========================================================
     Routing & Navigation
     ========================================================= */

  function parseHashView() {
    const raw = (window.location.hash || '').replace(/^#\/?/, '').trim().toLowerCase();
    return VIEWS.includes(raw) ? raw : 'home';
  }

  async function switchView(viewName, { pushHash = true } = {}) {
    const target = VIEWS.includes(viewName) ? viewName : 'home';
    state.view = target;

    if (pushHash && window.location.hash !== `#${target}`) {
      window.location.hash = `#${target}`;
    }

    document.querySelectorAll('.view').forEach((section) => {
      section.hidden = section.dataset.view !== target;
    });

    const activeGroup = VIEW_TO_GROUP[target] || 'operations';
    document.querySelectorAll('.nav-accordion').forEach((acc) => {
      const isActiveGroup = acc.dataset.group === activeGroup;
      acc.classList.toggle('has-active', isActiveGroup);
      if (isActiveGroup) acc.classList.add('is-open');
    });

    document.querySelectorAll('.nav-subitem[data-nav]').forEach((link) => {
      const active = link.dataset.nav === target;
      link.classList.toggle('is-active', active);
      if (active) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });

    closeMobileSidebar();
    hideInfoPopover();

    await hydrateActiveView(true);
    renderAll();
  }

  /* =========================================================
     Rendering
     ========================================================= */

  function renderAll() {
    renderSidebar();
    renderHome();
    renderConnect();
    renderApprovals();
    renderScenarios();
    renderTools();
    renderAccess();
    renderSandboxControls();
    renderWebhooks();
    renderLogs();
    renderAbout();
    renderSettingsDrawerState();
  }

  function renderSidebar() {
    const shopIdStr = formatShopTitle(state.accountId);
    if ($('sidebar-shop-title')) {
      $('sidebar-shop-title').textContent = state.demoMode ? 'Тестовый магазин' : 'Магазин ЮKassa';
    }
    if ($('sidebar-shop-meta')) {
      $('sidebar-shop-meta').textContent = shopIdStr;
    }

    const wrap = $('sidebar-account-wrap');
    const selectEl = $('sidebar-account-select');
    if (wrap && selectEl) {
      if (state.accounts.length > 1) {
        wrap.hidden = false;
        selectEl.innerHTML = state.accounts
          .map((a) => `<option value="${escapeHtml(a.id)}"${a.id === state.accountId ? ' selected' : ''}>${escapeHtml(formatShopTitle(a.id))}</option>`)
          .join('');
      } else {
        wrap.hidden = true;
      }
    }

    const pendingCount = state.approvals.filter((a) => a.status === 'pending').length;
    const badge = $('nav-approvals-count');
    if (badge) {
      badge.textContent = String(pendingCount);
      badge.hidden = pendingCount === 0;
    }

    const upstreamCount = Number(state.health.upstream_mcp_tools ?? 0);
    const unavailable = Boolean(state.health.upstream_unavailable);
    if ($('sidebar-mcp-dot')) {
      $('sidebar-mcp-dot').className = `status-dot ${unavailable ? 'status-dot--warn' : 'status-dot--ok'}`;
    }
    if ($('sidebar-mcp-text')) {
      $('sidebar-mcp-text').textContent = unavailable
        ? 'MCP ЮKassa · недоступен'
        : `MCP ЮKassa · ${upstreamCount}/${Math.max(upstreamCount, 9)}`;
    }

    if ($('sidebar-profile-title')) {
      $('sidebar-profile-title').textContent = state.adminUnlocked ? 'Администратор' : 'Демо-профиль';
    }
    if ($('sidebar-profile-sub')) {
      $('sidebar-profile-sub').textContent = state.adminUnlocked ? 'Ключ активен' : 'Публичный доступ';
    }
  }

  function renderHome() {
    const banner = $('home-test-banner');
    if (banner) {
      banner.hidden = !state.demoMode || state.testBannerDismissed;
    }

    const cmp = (state.metrics && state.metrics.comparison) || {};
    const totals = (state.metrics && state.metrics.totals) || {};
    const catalogCount = Number(cmp.catalog_tools_count ?? state.tools.length ?? 45);
    const gwCount = Number(cmp.gateway_tools_count ?? 3);
    const naiveTok = Number(cmp.naive_tokens ?? 102066);
    const naiveBytes = Number(cmp.naive_bytes ?? 329930);
    const gwTok = Number(cmp.gateway_tokens ?? 1692);
    const gwBytes = Number(cmp.gateway_bytes ?? 5016);
    const savedTok = Number(cmp.per_round_saved_tokens ?? Math.max(0, naiveTok - gwTok));
    const savedPct = Number(cmp.per_round_saved_pct ?? (naiveTok ? ((naiveTok - gwTok) / naiveTok) * 100 : 98.3));

    if ($('home-hero-subtitle')) {
      $('home-hero-subtitle').textContent = `${formatInt(catalogCount)} операций ЮKassa через ${gwCount} метаинструмента — экономия контекста и контроль рискованных шагов`;
    }

    const pctFormatted = `−${formatPercent(savedPct)}`;
    if ($('hero-compare-pct')) $('hero-compare-pct').textContent = pctFormatted;
    if ($('hero-naive-val')) $('hero-naive-val').textContent = `${formatInt(naiveTok)} ток. · ${formatKB(naiveBytes)}`;
    if ($('hero-gw-val')) $('hero-gw-val').textContent = `${formatInt(gwTok)} ток. · ${formatKB(gwBytes)}`;
    if ($('hero-gw-bar')) {
      const ratio = naiveTok > 0 ? Math.max(2.5, Math.min(100, (gwTok / naiveTok) * 100)) : 3;
      $('hero-gw-bar').style.width = `${ratio.toFixed(1)}%`;
    }
    if ($('hero-saved-foot')) {
      $('hero-saved-foot').textContent = `${formatPercent(savedPct)} экономии · ${formatInt(savedTok)} ток. на каждом ходе агента`;
    }

    // KPI #1: schema tokens this session did NOT send to the LLM (server metric, grows with every
    // search / execute round, including 1-click demo runs).
    const sessionSaved = Number(totals.schema_overhead_saved_tokens ?? totals.net_tokens_saved ?? 0);
    const sessionRounds = Number(
      (totals.search_filter_calls ?? 0) + (totals.search_code_calls ?? 0) + (totals.execute_calls ?? 0)
    );
    if ($('kpi-session-saved')) $('kpi-session-saved').textContent = `${formatInt(sessionSaved)} ток.`;
    if ($('kpi-session-sub')) {
      $('kpi-session-sub').textContent = `${formatInt(sessionRounds)} ${pluralRu(sessionRounds, ['раунд', 'раунда', 'раундов'])} LLM без полного каталога схем`;
    }

    const mcpCount = Number(state.health.upstream_mcp_tools ?? state.tools.filter((t) => t.source === 'upstream_mcp').length);
    const restCount = Number(state.health.openapi_tools ?? state.tools.filter((t) => t.source === 'openapi').length);
    const customCount = Number(state.health.custom_actions ?? state.actions.length);
    if ($('kpi-tools-ratio')) $('kpi-tools-ratio').textContent = `${formatInt(catalogCount)} → ${gwCount}`;
    if ($('kpi-tools-sub')) {
      const extra = customCount > 0 ? ` · ${customCount} сцен.` : '';
      $('kpi-tools-sub').textContent = `${mcpCount} Official MCP · ${restCount} REST API v3${extra}`;
    }

    const pendingCount = state.approvals.filter((a) => a.status === 'pending').length;
    if ($('kpi-hitl-state')) {
      $('kpi-hitl-state').textContent = state.policy.enabled ? 'HITL активен' : 'HITL выключен';
    }
    if ($('kpi-hitl-sub')) {
      $('kpi-hitl-sub').textContent = `Порог ${formatRubFromMinor(state.policy.amount_threshold)} · ${pendingCount} ожидают`;
    }

    const mcpUrl = `${publicBaseOrigin()}/mcp`;
    if ($('home-mcp-url')) $('home-mcp-url').value = mcpUrl;
    if ($('home-account-label')) {
      $('home-account-label').textContent = formatShopTitle(state.accountId);
    }

    const eventsBox = $('home-events-container');
    if (eventsBox) {
      const recent = state.events.slice(0, 6);
      if (recent.length === 0) {
        eventsBox.innerHTML = `
          <div class="empty-state">
            <p>За текущую сессию обращений к шлюзу пока не было.</p>
            <button type="button" class="btn btn-secondary btn-sm" data-demo="catalog_search">Выполнить пробный запрос</button>
          </div>
        `;
      } else {
        const rows = recent.map((ev, idx) => {
          const saved = Number(ev.saved_tokens ?? 0);
          return `
            <tr data-log-index="${idx}">
              <td class="tabular">${escapeHtml(formatTime(ev.timestamp))}</td>
              <td class="cell-mono">${escapeHtml(ev.kind || 'call')}</td>
              <td class="tabular">${saved > 0 ? `${formatInt(saved)} ток.` : '—'}</td>
              <td>${renderStatusTag(ev.status)}</td>
            </tr>
          `;
        }).join('');
        eventsBox.innerHTML = `
          <div class="table-wrap">
            <table class="data-table data-table--interactive">
              <thead>
                <tr>
                  <th>Время</th>
                  <th>Операция</th>
                  <th>Экономия</th>
                  <th>Статус</th>
                </tr>
              </thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `;
      }
    }
  }

  function renderStatusTag(status) {
    const s = String(status || 'ok').toLowerCase();
    if (s === 'ok' || s === 'executed' || s === 'succeeded') {
      return '<span class="status-tag">Успешно</span>';
    }
    if (s === 'dry_run') {
      return '<span class="status-tag status-tag--neutral">Dry-Run</span>';
    }
    if (s === 'approval_required' || s === 'pending') {
      return '<span class="status-tag status-tag--warn">Ожидает HITL</span>';
    }
    if (s === 'rejected' || s === 'error' || s === 'failed') {
      return `<span class="status-tag status-tag--danger">${escapeHtml(s === 'rejected' ? 'Отклонено' : 'Ошибка')}</span>`;
    }
    return `<span class="status-tag status-tag--neutral">${escapeHtml(status)}</span>`;
  }

  function renderConnect() {
    const select = $('connect-agent-select');
    if (select) {
      const options = ['<option value="">Анонимный демо-режим</option>'];
      state.agents.forEach((ag) => {
        const sel = state.connectAgentId === ag.id ? ' selected' : '';
        options.push(`<option value="${escapeHtml(ag.id)}"${sel}>${escapeHtml(ag.name)} (${escapeHtml(ag.role)})</option>`);
      });
      select.innerHTML = options.join('');
    }

    document.querySelectorAll('#connect-client-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.client === state.connectClient;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });

    const mcpUrl = `${publicBaseOrigin()}/mcp`;
    const selectedToken = state.connectAgentId
      ? (state.lastIssuedTokens.get(state.connectAgentId) || '<AGENT_TOKEN>')
      : null;

    const authHeadersJson = selectedToken
      ? `,\n      "headers": {\n        "Authorization": "Bearer ${selectedToken}"\n      }`
      : '';

    const snippets = {
      cursor: {
        file: '~/.cursor/mcp.json',
        hint: 'Streamable HTTP · JSON',
        code: `{\n  "mcpServers": {\n    "yookassa-yoogate": {\n      "url": "${mcpUrl}"${authHeadersJson}\n    }\n  }\n}`
      },
      claude: {
        file: 'claude_desktop_config.json',
        hint: 'mcp-remote bridge · JSON',
        code: `{\n  "mcpServers": {\n    "yookassa-yoogate": {\n      "command": "npx",\n      "args": [\n        "-y",\n        "mcp-remote",\n        "${mcpUrl}"${selectedToken ? `,\n        "--header",\n        "Authorization: Bearer ${selectedToken}"` : ''}\n      ]\n    }\n  }\n}`
      },
      vscode: {
        file: '.vscode/mcp.json',
        hint: 'VS Code MCP · JSON',
        code: `{\n  "servers": {\n    "yookassa-yoogate": {\n      "type": "http",\n      "url": "${mcpUrl}"${authHeadersJson}\n    }\n  }\n}`
      },
      codex: {
        file: '~/.codex/config.toml',
        hint: 'Codex CLI · TOML',
        code: `[mcp_servers.yookassa_yoogate]\nurl = "${mcpUrl}"${selectedToken ? `\nbearer_token_env_var = "YOOGATE_TOKEN"` : ''}`
      },
      python: {
        file: 'client.py',
        hint: 'FastMCP Client · Python',
        code: `import asyncio\nfrom fastmcp import Client\n\nasync def main():\n    async with Client("${mcpUrl}"${selectedToken ? `, auth="${selectedToken}"` : ''}) as client:\n        tools = await client.list_tools()\n        print([t.name for t in tools])\n\nasyncio.run(main())`
      }
    };

    const spec = snippets[state.connectClient] || snippets.cursor;
    if ($('connect-config-filename')) $('connect-config-filename').textContent = spec.file;
    if ($('connect-config-hint')) $('connect-config-hint').textContent = spec.hint;
    if ($('connect-config-code')) $('connect-config-code').textContent = spec.code;
  }

  function renderApprovals() {
    const enabledInput = $('policy-enabled-input');
    const rubInput = $('policy-threshold-rub');
    if (enabledInput && document.activeElement !== enabledInput) {
      enabledInput.checked = Boolean(state.policy.enabled);
    }
    if (rubInput && document.activeElement !== rubInput) {
      rubInput.value = formatRubInputValue(Number(state.policy.amount_threshold) || 0);
      rubInput.setCustomValidity('');
      rubInput.setAttribute('aria-invalid', 'false');
    }

    document.querySelectorAll('#approvals-filter-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.approvalsFilter === state.approvalsFilter;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });

    const listEl = $('approvals-list');
    if (!listEl) return;

    const filtered = state.approvals.filter((item) => (
      state.approvalsFilter === 'pending' ? item.status === 'pending' : item.status !== 'pending'
    ));

    if (filtered.length === 0) {
      const msg = state.approvalsFilter === 'pending'
        ? 'Нет заявок, ожидающих подтверждения.'
        : 'История обработанных заявок пока пуста.';
      listEl.innerHTML = `<div class="empty-state"><p>${escapeHtml(msg)}</p></div>`;
      return;
    }

    listEl.innerHTML = filtered.map((item) => {
      const amountMinor = extractPlanAmountMinor(item.plan);
      const amountText = amountMinor !== null ? formatRubFromMinor(amountMinor) : 'Сумма не указана';
      const steps = item.plan && Array.isArray(item.plan.steps) ? item.plan.steps : [];
      const toolsStr = steps.map((s) => s.tool).filter(Boolean).join(', ') || 'План операции';
      const reasons = Array.isArray(item.risky_steps) && item.risky_steps.length > 0
        ? item.risky_steps.map((r) => `${r.tool}: ${prettyText(r.reason)}`).join(' · ')
        : 'Требуется подтверждение оператором';
      const isPending = item.status === 'pending';

      return `
        <div class="approval-item">
          <div class="approval-main">
            <div class="inline-row">
              <span class="approval-amount">${escapeHtml(amountText)}</span>
              ${renderStatusTag(item.status)}
            </div>
            <div class="approval-meta">
              <code>${escapeHtml(toolsStr)}</code> · ${escapeHtml(formatShopTitle(item.account_id))} · ${escapeHtml(formatDateTime(item.created_at))}
            </div>
            <div class="approval-reasons">${escapeHtml(reasons)}</div>
          </div>
          <div class="approval-actions">
            ${isPending ? `
              <button type="button" class="btn btn-primary btn-sm" data-approve-id="${escapeHtml(item.id)}">Одобрить и выполнить</button>
              <button type="button" class="btn btn-outline-danger btn-sm" data-reject-id="${escapeHtml(item.id)}">Отклонить</button>
            ` : ''}
            <button type="button" class="btn btn-secondary btn-sm" data-inspect-approval="${escapeHtml(item.id)}">JSON</button>
          </div>
        </div>
      `;
    }).join('');
  }

  function isMockPack(pack) {
    if (!pack) return false;
    if (pack.id === 'shop_starter') return true;
    const target = String(pack.target || '').toLowerCase();
    return target.includes('mock') || target.includes('demo payments');
  }

  function renderScenarios() {
    const mockToggle = $('scenarios-show-mock');
    if (mockToggle) mockToggle.checked = state.showMockPacks;

    const packsGrid = $('scenarios-packs-grid');
    if (packsGrid) {
      const visiblePacks = state.packs.filter((p) => state.showMockPacks || !isMockPack(p));
      if (visiblePacks.length === 0) {
        packsGrid.innerHTML = '<div class="empty-state"><p>Пакеты сценариев не найдены.</p></div>';
      } else {
        packsGrid.innerHTML = visiblePacks.map((pack) => {
          const actionsList = (pack.actions || []).map((a) => `
            <li>
              <code>${escapeHtml(a.name)}</code>
              <span>${escapeHtml(a.description || '')}</span>
            </li>
          `).join('');
          const installedAll = pack.total_count > 0 && pack.installed_count >= pack.total_count;
          const missing = Array.isArray(pack.missing_tools) ? pack.missing_tools : [];
          const statusNote = installedAll
            ? 'Установлен'
            : pack.compatible
              ? `${pack.total_count} сценариев готовы к установке`
              : `Требуются инструменты: ${missing.join(', ')}`;

          return `
            <div class="pack-item">
              <h4 class="pack-title">${escapeHtml(pack.title)}</h4>
              <p class="pack-desc">${escapeHtml(pack.description || '')}</p>
              <ul class="pack-actions-list">${actionsList}</ul>
              <div class="pack-foot">
                <span class="muted-meta">${escapeHtml(statusNote)}</span>
                <button type="button" class="btn ${installedAll ? 'btn-secondary' : 'btn-primary'} btn-sm" data-install-pack="${escapeHtml(pack.id)}"${!pack.compatible && !installedAll ? ' disabled' : ''}>
                  ${installedAll ? 'Переустановить' : 'Установить'}
                </button>
              </div>
            </div>
          `;
        }).join('');
      }
    }

    if ($('scenarios-actions-count')) $('scenarios-actions-count').textContent = `${state.actions.length} сценариев`;

    const actionsBox = $('scenarios-actions-container');
    if (actionsBox) {
      if (state.actions.length === 0) {
        actionsBox.innerHTML = '<div class="empty-state"><p>Пока нет сохранённых сценариев. Установите пакет выше или создайте сценарий вручную.</p></div>';
      } else {
        const rows = state.actions.map((act) => {
          const stepsCount = act.plan && Array.isArray(act.plan.steps) ? act.plan.steps.length : '—';
          return `
            <tr>
              <td class="cell-mono">${escapeHtml(act.name)}</td>
              <td>${escapeHtml(act.description || 'Пользовательский сценарий')}</td>
              <td class="tabular">${escapeHtml(String(stepsCount))}</td>
              <td>
                <div class="inline-row">
                  <button type="button" class="btn btn-secondary btn-xs" data-action-to-sandbox="${escapeHtml(act.name)}">В песочницу</button>
                  <button type="button" class="btn btn-outline btn-xs" data-inspect-action="${escapeHtml(act.name)}">План</button>
                  <button type="button" class="btn btn-outline-danger btn-xs" data-delete-action="${escapeHtml(act.name)}">Удалить</button>
                </div>
              </td>
            </tr>
          `;
        }).join('');
        actionsBox.innerHTML = `
          <div class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Название</th>
                  <th>Описание</th>
                  <th>Шаги</th>
                  <th>Действия</th>
                </tr>
              </thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `;
      }
    }
  }

  function formatSourceLabel(source) {
    if (source === 'upstream_mcp') return 'Official MCP';
    if (source === 'custom') return 'Сценарий';
    return 'REST API v3';
  }

  function renderTools() {
    const hashShort = state.health.spec_hash ? String(state.health.spec_hash).slice(0, 8) : 'актуальна';
    if ($('tools-source-info')) {
      $('tools-source-info').textContent = `Спецификация ЮKassa REST API v3 (specs/yookassa.yaml) · версия ${hashShort} · Official MCP: mcp.yookassa.ru/hackathon`;
    }

    document.querySelectorAll('#tools-source-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.toolFilter === state.toolsFilter;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });

    const q = state.toolsQuery.trim().toLowerCase();
    const filtered = state.tools.filter((tool) => {
      if (state.toolsFilter !== 'all' && tool.source !== state.toolsFilter) return false;
      if (!q) return true;
      const hay = `${tool.name} ${tool.path || ''} ${tool.summary || ''} ${(tool.tags || []).join(' ')}`.toLowerCase();
      return hay.includes(q);
    });

    if ($('tools-visible-count')) {
      $('tools-visible-count').textContent = `${formatInt(filtered.length)} из ${formatInt(state.tools.length)}`;
    }

    const tbody = $('tools-tbody');
    if (tbody) {
      if (filtered.length === 0) {
        tbody.innerHTML = '<tr><td colspan="4"><div class="empty-state"><p>По вашему фильтру инструменты не найдены.</p></div></td></tr>';
      } else {
        tbody.innerHTML = filtered.map((tool) => {
          const methodUpper = String(tool.method || 'GET').toUpperCase();
          const methodClass = methodUpper === 'MCP'
            ? 'cell-method--mcp'
            : methodUpper === 'POST'
              ? 'cell-method--post'
              : methodUpper === 'DELETE'
                ? 'cell-method--delete'
                : '';
          const isMcp = tool.source === 'upstream_mcp';
          const shortPath = isMcp ? '/hackathon' : (tool.path || '—');
          const mcpDupNote = tool.covered_by_official_mcp && tool.official_mcp_tool
            ? `<span class="cell-sub">Есть в MCP: ${escapeHtml(tool.official_mcp_tool)}</span>`
            : '';

          return `
            <tr data-tool-name="${escapeHtml(tool.name)}">
              <td class="cell-mono">${escapeHtml(tool.name)}${mcpDupNote}</td>
              <td class="cell-source">${escapeHtml(formatSourceLabel(tool.source))}</td>
              <td><span class="cell-method ${methodClass}">${escapeHtml(methodUpper)}</span><span class="cell-mono${isMcp ? ' cell-mono--quiet' : ''}">${escapeHtml(shortPath)}</span></td>
              <td class="cell-desc">${escapeHtml(normalizeBrand(tool.summary || '—'))}</td>
            </tr>
          `;
        }).join('');
      }
    }

    const overlayBox = $('overlay-list');
    if (overlayBox) {
      if (state.overlayOps.length === 0) {
        overlayBox.innerHTML = '';
      } else {
        const rows = state.overlayOps.map((op) => `
          <tr>
            <td class="cell-mono">${escapeHtml(op.operation_id)}</td>
            <td class="cell-mono">${escapeHtml(op.method)} ${escapeHtml(op.path)}</td>
            <td>${escapeHtml(op.summary || '')}</td>
            <td><button type="button" class="btn btn-outline-danger btn-xs" data-delete-overlay="${escapeHtml(op.operation_id)}">Удалить</button></td>
          </tr>
        `).join('');
        overlayBox.innerHTML = `
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>operation_id</th><th>Метод и путь</th><th>Описание</th><th></th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `;
      }
    }
  }

  function formatRoleLimit(maxMinor) {
    if (maxMinor === null || maxMinor === undefined) return 'Без лимита';
    if (Number(maxMinor) === 0) return 'Только чтение';
    return `До ${formatRubFromMinor(maxMinor)}`;
  }

  function renderAccess() {
    const rolesTbody = $('roles-tbody');
    if (rolesTbody) {
      rolesTbody.innerHTML = state.roles.map((r) => {
        const methods = Array.isArray(r.allowed_methods) ? r.allowed_methods.join(', ') : '—';
        return `
          <tr>
            <td>
              <strong>${escapeHtml(r.label || r.name)}</strong>
              <span class="cell-sub">${escapeHtml(r.description || r.name)}</span>
            </td>
            <td class="cell-mono">${escapeHtml(methods)}</td>
            <td class="tabular">${escapeHtml(formatRoleLimit(r.max_amount_minor))}</td>
            <td>${r.can_save_actions ? 'Разрешено' : 'Запрещено'}</td>
            <td>
              ${r.builtin ? '' : `<button type="button" class="btn btn-outline-danger btn-xs" data-delete-role="${escapeHtml(r.name)}">Удалить</button>`}
            </td>
          </tr>
        `;
      }).join('');
    }

    const agentRoleSelect = $('agent-role');
    if (agentRoleSelect && state.roles.length > 0) {
      const prev = agentRoleSelect.value;
      agentRoleSelect.innerHTML = state.roles
        .map((r) => `<option value="${escapeHtml(r.name)}">${escapeHtml(r.label || r.name)}</option>`)
        .join('');
      if (prev && state.roles.some((r) => r.name === prev)) agentRoleSelect.value = prev;
    }

    const agentsBox = $('agents-table-container');
    if (agentsBox) {
      if (state.agents.length === 0) {
        agentsBox.innerHTML = '<div class="empty-state"><p>Активных ключей агентов нет. Выпустите ключ выше, чтобы ограничить права подключённой LLM.</p></div>';
      } else {
        const rows = state.agents.map((ag) => {
          const allowCnt = Array.isArray(ag.allowed_tools) ? ag.allowed_tools.length : 0;
          const denyCnt = Array.isArray(ag.denied_tools) ? ag.denied_tools.length : 0;
          const scopeStr = allowCnt || denyCnt ? `allow: ${allowCnt}, deny: ${denyCnt}` : 'По политике роли';
          return `
            <tr>
              <td><strong>${escapeHtml(ag.name)}</strong></td>
              <td>${escapeHtml(ag.role)}</td>
              <td class="tabular">${ag.max_amount_minor !== null && ag.max_amount_minor !== undefined ? escapeHtml(formatRubFromMinor(ag.max_amount_minor)) : 'По роли'}</td>
              <td>${escapeHtml(scopeStr)}</td>
              <td class="tabular">${escapeHtml(formatDateTime(ag.created_at))}</td>
              <td>
                ${ag.from_env ? '<span class="muted-meta">ENV</span>' : `<button type="button" class="btn btn-outline-danger btn-xs" data-revoke-agent="${escapeHtml(ag.id)}">Отозвать</button>`}
              </td>
            </tr>
          `;
        }).join('');
        agentsBox.innerHTML = `
          <div class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Имя</th>
                  <th>Роль</th>
                  <th>Лимит</th>
                  <th>Ограничения</th>
                  <th>Создан</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `;
      }
    }

    renderRoleToolPicker();
  }

  function renderRoleToolPicker() {
    const picker = $('role-tool-picker');
    if (!picker) return;
    const searchVal = ($('role-tool-search') ? $('role-tool-search').value : '').trim().toLowerCase();
    const list = state.tools.filter((t) => !searchVal || t.name.toLowerCase().includes(searchVal) || (t.summary || '').toLowerCase().includes(searchVal));
    picker.innerHTML = list.slice(0, 60).map((t) => `
      <label class="checkbox-inline">
        <input type="checkbox" data-role-tool="${escapeHtml(t.name)}"${state.selectedRoleTools.has(t.name) ? ' checked' : ''} />
        <span>${escapeHtml(t.name)}</span>
      </label>
    `).join('');
  }

  function buildAdaptivePlanPreset(presetKey) {
    const paymentsListTool = resolveToolName(['yk_get_payments', 'yk_get_payments_list', 'get_payments']);
    const refundsListTool = resolveToolName(['yk_get_refunds', 'yk_get_refunds_list', 'get_refunds']);
    const refundCreateTool = resolveToolName(['yk_create_refund', 'post_refunds']);
    const paymentCreateTool = resolveToolName(['post_payments', 'yk_create_payment']);
    const shopInfoTool = resolveToolName(['get_me', paymentsListTool]);

    if (presetKey === 'mcp_payments') {
      return {
        steps: [
          { id: 'payments', tool: paymentsListTool, arguments: {} },
          { id: 'refunds', tool: refundsListTool, arguments: {} }
        ],
        return: ['payments', 'refunds']
      };
    }

    if (presetKey === 'refund_hitl') {
      const args = refundCreateTool === 'post_refunds'
        ? {
            body: {
              payment_id: '2d9f8a10-000f-5000-a000-1890demo0001',
              amount: { value: '2500.00', currency: 'RUB' },
              description: 'Возврат по обращению клиента (демо HITL)'
            }
          }
        : {
            payment_id: '2d9f8a10-000f-5000-a000-1890demo0001',
            amount: { value: '2500.00', currency: 'RUB' },
            description: 'Возврат по обращению клиента (демо HITL)'
          };
      return {
        steps: [{ id: 'refund', tool: refundCreateTool, arguments: args }],
        return: ['refund']
      };
    }

    if (presetKey === 'payment_54fz') {
      const args = paymentCreateTool === 'post_payments'
        ? {
            body: {
              amount: { value: '490.00', currency: 'RUB' },
              capture: true,
              save_payment_method: true,
              confirmation: { type: 'redirect', return_url: publicBaseOrigin() },
              description: 'Подписка Pro + чек 54-ФЗ',
              receipt: {
                customer: { email: 'buyer@example.com' },
                items: [
                  {
                    description: 'Подписка на сервис (1 мес.)',
                    quantity: 1,
                    amount: { value: '490.00', currency: 'RUB' },
                    vat_code: 1,
                    payment_mode: 'full_payment',
                    payment_subject: 'service'
                  }
                ]
              }
            }
          }
        : {
            amount: { value: '490.00', currency: 'RUB' },
            description: 'Подписка Pro + чек 54-ФЗ'
          };
      return {
        steps: [{ id: 'payment', tool: paymentCreateTool, arguments: args }],
        return: ['payment']
      };
    }

    return {
      steps: [
        { id: 'payments', tool: paymentsListTool, arguments: {} },
        { id: 'shop', tool: shopInfoTool, arguments: {} }
      ],
      return: ['payments', 'shop']
    };
  }

  function renderSandboxControls() {
    const roleSelect = $('sb-role');
    if (roleSelect && state.roles.length > 0) {
      const prev = roleSelect.value;
      roleSelect.innerHTML = state.roles
        .map((r) => `<option value="${escapeHtml(r.name)}">Роль: ${escapeHtml(r.label || r.name)}</option>`)
        .join('');
      if (prev && state.roles.some((r) => r.name === prev)) roleSelect.value = prev;
    }
    const roleNote = $('sb-role-note');
    if (roleNote) {
      if (state.adminUnlocked && state.adminAuthEnabled) {
        roleNote.textContent = 'С ключом администратора сервер принудительно применяет роль admin: выбор роли не влияет на проверку прав.';
      } else if (state.demoMode) {
        roleNote.textContent = 'Демо-режим: сервер принудительно применяет роль analyst (анонимный доступ). Реальная роль берётся из Bearer-токена агента.';
      } else {
        roleNote.textContent = 'Локальный режим без ключей: сервер учитывает только роли support и analyst, остальные выполняются как admin.';
      }
    }

    document.querySelectorAll('#sandbox-search-mode .segmented-btn').forEach((btn) => {
      const active = btn.dataset.searchMode === state.sandboxSearchMode;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    if ($('sandbox-filter-fields')) $('sandbox-filter-fields').hidden = state.sandboxSearchMode !== 'filter';
    if ($('sandbox-code-fields')) $('sandbox-code-fields').hidden = state.sandboxSearchMode !== 'code';

    const planTextarea = $('sandbox-plan-input');
    if (planTextarea && state.tools.length > 0 && !planTextarea.value.trim()) {
      planTextarea.value = JSON.stringify(buildAdaptivePlanPreset('refund_hitl'), null, 2);
    }
  }

  function renderWebhooks() {
    if ($('webhook-endpoint-url')) {
      $('webhook-endpoint-url').value = `${publicBaseOrigin()}/webhooks/yookassa`;
    }

    const secEl = $('webhook-security-status');
    if (secEl) {
      if (state.authStatus) {
        const cidr = state.authStatus.webhook_cidr_restricted ? 'CIDR ЮKassa: включена' : 'CIDR ЮKassa: не ограничена';
        const secret = state.authStatus.webhook_secret_enabled ? 'Секрет заголовка: настроен' : 'Секрет заголовка: не задан';
        secEl.innerHTML = `<span>${escapeHtml(cidr)}</span><span>·</span><span>${escapeHtml(secret)}</span>`;
      } else {
        secEl.innerHTML = '<span>Проверка источника: стандартная политика шлюза</span>';
      }
    }

    const rulesBox = $('webhooks-rules-container');
    if (rulesBox) {
      if (state.webhooksRules.length === 0) {
        rulesBox.innerHTML = '<div class="empty-state"><p>Правила вебхуков пока не добавлены.</p></div>';
      } else {
        const rows = state.webhooksRules.map((rule) => `
          <tr>
            <td class="cell-mono">${escapeHtml(rule.event)}</td>
            <td class="cell-mono">${escapeHtml(rule.action_name)}</td>
            <td>${rule.dry_run ? 'Dry-Run' : 'Выполнение'}</td>
            <td><button type="button" class="btn btn-outline-danger btn-xs" data-delete-wh-rule="${escapeHtml(rule.id)}">Удалить</button></td>
          </tr>
        `).join('');
        rulesBox.innerHTML = `
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>Событие</th><th>Сценарий / инструмент</th><th>Режим</th><th></th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `;
      }
    }

    const delivBox = $('webhooks-deliveries-container');
    if (delivBox) {
      if (state.webhooksEvents.length === 0) {
        delivBox.innerHTML = '<div class="empty-state"><p>Доставок вебхуков пока не зарегистрировано.</p></div>';
      } else {
        const rows = state.webhooksEvents.map((ev) => `
          <tr>
            <td class="tabular">${escapeHtml(formatTime(ev.timestamp))}</td>
            <td class="cell-mono">${escapeHtml(ev.event)}</td>
            <td class="cell-mono">${escapeHtml(ev.action_name || '—')}</td>
            <td>${renderStatusTag(ev.status)}${ev.simulated ? ' <span class="status-tag status-tag--neutral">Симуляция</span>' : ''}</td>
          </tr>
        `).join('');
        delivBox.innerHTML = `
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>Время</th><th>Событие</th><th>Сценарий</th><th>Статус</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `;
      }
    }
  }

  function renderLogs() {
    if ($('logs-total-count')) {
      $('logs-total-count').textContent = `${formatInt(state.events.length)} записей`;
    }
    if ($('logs-formula-note') && state.metrics && state.metrics.formula_note) {
      $('logs-formula-note').textContent = state.metrics.formula_note;
    }

    const box = $('logs-table-container');
    if (!box) return;
    if (state.events.length === 0) {
      box.innerHTML = '<div class="empty-state"><p>Журнал вызовов пока пуст. Запустите сценарий на Главной или в Песочнице.</p></div>';
      return;
    }

    const rows = state.events.map((ev, idx) => {
      const details = ev.rest_calls ? `Вызовов API: ${ev.rest_calls}` : (ev.duration_ms ? `${Math.round(ev.duration_ms)} мс` : '—');
      const saved = Number(ev.saved_tokens ?? 0);
      return `
        <tr data-log-index="${idx}">
          <td class="tabular">${escapeHtml(formatTime(ev.timestamp))}</td>
          <td class="cell-mono">${escapeHtml(ev.kind || 'call')}</td>
          <td>${escapeHtml(details)}</td>
          <td class="tabular">${saved > 0 ? `${formatInt(saved)} ток.` : '—'}</td>
          <td>${renderStatusTag(ev.status)}</td>
        </tr>
      `;
    }).join('');
    box.innerHTML = `
      <div class="table-wrap">
        <table class="data-table data-table--interactive">
          <thead>
            <tr>
              <th>Время</th>
              <th>Операция</th>
              <th>Детали</th>
              <th>Экономия ток.</th>
              <th>Статус</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    `;
  }

  function renderAbout() {
    if ($('about-mcp-url')) $('about-mcp-url').textContent = `${publicBaseOrigin()}/mcp`;
    if ($('about-shop-id')) $('about-shop-id').textContent = extractShopNumber(state.accountId);
    const hashShort = state.health.spec_hash ? String(state.health.spec_hash).slice(0, 12) : '—';
    if ($('about-spec-hash')) $('about-spec-hash').textContent = `specs/yookassa.yaml (SHA-256: ${hashShort})`;
    const mcpCount = Number(state.health.upstream_mcp_tools ?? 0);
    const restCount = Number(state.health.openapi_tools ?? 0);
    const customCount = Number(state.health.custom_actions ?? state.actions.length);
    if ($('about-catalog-counts')) {
      $('about-catalog-counts').textContent = `${mcpCount} Official MCP · ${restCount} REST API v3 · ${customCount} сценариев`;
    }
    if ($('about-last-reload')) {
      $('about-last-reload').textContent = formatDateTime(state.health.last_reload_at);
    }
  }

  function renderSettingsDrawerState() {
    if ($('settings-profile-sub')) {
      $('settings-profile-sub').textContent = state.adminUnlocked
        ? 'Администратор · Полный доступ к настройкам'
        : 'Демо-профиль · Публичный доступ';
    }
    if ($('settings-admin-status')) {
      $('settings-admin-status').textContent = state.adminUnlocked
        ? 'Доступ администратора активен для текущей сессии браузера.'
        : 'Для изменения политики, ролей, ключей и сброса стенда требуется ADMIN_API_KEY.';
    }
    if ($('admin-key-clear-btn')) {
      $('admin-key-clear-btn').hidden = !state.adminKey;
    }
    const accListEl = $('settings-accounts-list');
    if (accListEl) {
      if (state.adminUnlocked && state.accounts.length > 1) {
        accListEl.hidden = false;
        accListEl.innerHTML = state.accounts.map((a) => {
          const isCurrent = a.id === state.accountId;
          const isDefault = a.id === 'shop_1551443';
          return `
            <div class="inline-row" style="justify-content:space-between;padding:4px 0;border-top:1px solid var(--border-subtle, #e6e8ec)">
              <span class="cell-mono">${escapeHtml(a.id)}${isCurrent ? ' · активен' : ''}</span>
              <span class="inline-row">
                ${isCurrent ? '' : `<button type="button" class="btn btn-secondary btn-xs" data-switch-account="${escapeHtml(a.id)}">Открыть</button>`}
                ${isDefault ? '' : `<button type="button" class="btn btn-outline-danger btn-xs" data-delete-account="${escapeHtml(a.id)}">Удалить</button>`}
              </span>
            </div>
          `;
        }).join('');
      } else {
        accListEl.hidden = true;
        accListEl.innerHTML = '';
      }
    }
  }

  /* =========================================================
     Live Demo Execution (Backend v2 Contract + Fallback)
     ========================================================= */

  const DEMO_META = {
    catalog_search: {
      title: 'Поиск в каталоге ЮKassa',
      subtitle: 'Фильтрация 45 инструментов через метаинструмент search без загрузки всех схем в контекст'
    },
    refund_hitl_preview: {
      title: 'Возврат 2 500 ₽ · репетиция и HITL',
      subtitle: 'Симуляция возврата через dry_run с проверкой порога риска и контролем оператора'
    },
    payment_54fz_autopay: {
      title: 'Платёж с чеком 54-ФЗ и автоплатежом',
      subtitle: 'Валидация фискального чека и флага save_payment_method без реального списания'
    },
    hybrid_batch_audit: {
      title: 'Гибридная сверка Official MCP + REST API v3',
      subtitle: 'Объединение вызовов MCP ЮKassa и REST-ручки /me в одном декларативном плане'
    }
  };

  async function runDemoScenario(scenarioId, triggerBtn = null) {
    if (triggerBtn) triggerBtn.classList.add('is-loading');
    try {
      const resp = await apiFetch('/api/demo/run', {
        method: 'POST',
        body: { scenario: scenarioId, account_id: state.accountId }
      });

      let payload;
      if (resp.ok && resp.data) {
        payload = resp.data;
      } else if (resp.status === 404 || resp.status === 405) {
        // Only an older backend without POST /api/demo/run falls back to search / dry-run.
        payload = await runDemoFallback(scenarioId);
      } else {
        // 401 / 403 / 429 / 5xx: honest error, never a fabricated result.
        throw new Error(describeHttpError(resp, 'Демо-сценарий недоступен'));
      }
      renderDemoResult(scenarioId, payload);
      refreshDashboard(true);
    } catch (err) {
      showToast(err && err.message ? err.message : 'Ошибка выполнения демо-сценария', 'error');
    } finally {
      if (triggerBtn) triggerBtn.classList.remove('is-loading');
    }
  }

  async function runDemoFallback(scenarioId) {
    if (scenarioId === 'catalog_search') {
      const res = await apiFetch('/api/search', {
        method: 'POST',
        body: { query: 'payment|refund', compact: true, account_id: state.accountId }
      });
      if (!res.ok) throw new Error(describeHttpError(res, 'Поиск недоступен'));
      const items = Array.isArray(res.data && res.data.result) ? res.data.result : [];
      // No savings figure here: the legacy endpoint does not report one, so none is shown.
      return {
        scenario: scenarioId,
        mode: 'search',
        ok: true,
        summary: {
          steps_count: items.length,
          requires_approval: false,
          risk_flags: []
        },
        steps: items.slice(0, 6).map((t) => ({
          id: t.name,
          tool: t.name,
          source: t.source || 'openapi',
          status: 'matched',
          detail: t.path || t.summary || ''
        })),
        raw: res.data
      };
    }

    const presetMap = {
      refund_hitl_preview: 'refund_hitl',
      payment_54fz_autopay: 'payment_54fz',
      hybrid_batch_audit: 'hybrid_audit'
    };
    const plan = buildAdaptivePlanPreset(presetMap[scenarioId] || 'hybrid_audit');
    const res = await apiFetch('/api/execute', {
      method: 'POST',
      body: { plan, dry_run: true, account_id: state.accountId }
    });
    if (!res.ok) throw new Error(describeHttpError(res, 'Ошибка выполнения репетиции'));
    return res.data;
  }

  function countRiskySteps(payload, summary) {
    if (Number.isFinite(Number(summary.risky_steps_count))) return Number(summary.risky_steps_count);
    if (Array.isArray(payload.risky_steps)) return payload.risky_steps.length;
    const muts = Array.isArray(payload.planned_mutations)
      ? payload.planned_mutations
      : (payload.raw && Array.isArray(payload.raw.planned_mutations) ? payload.raw.planned_mutations : null);
    if (muts) return muts.filter((m) => Array.isArray(m.risk_reasons) && m.risk_reasons.length > 0).length;
    return null;
  }

  function renderDemoResult(scenarioId, payload) {
    const panel = $('demo-result-panel');
    if (!panel) return;
    payload = payload || {};

    const meta = DEMO_META[scenarioId] || { title: 'Результат сценария', subtitle: '' };
    const summary = payload.summary || {};
    const isError = payload.ok === false || Boolean(payload.error);
    const errorText = (payload.raw && payload.raw.error) || payload.error || 'Сценарий завершился с ошибкой';
    const isDryRun = payload.mode === 'dry_run' || payload.dry_run === true;

    // Only real numbers reported by the server are shown; nothing is substituted.
    const savedRaw = summary.round_saved_tokens ?? summary.saved_tokens ?? payload.saved_tokens;
    const savedTokens = savedRaw === undefined || savedRaw === null ? null : Number(savedRaw);
    const amountMinor = summary.amount_minor ?? summary.total_amount_minor ?? null;

    // Distinguish an actually queued approval from a dry-run prediction.
    const queuedForApproval = payload.status === 'approval_required';
    const predictedApproval = !queuedForApproval && Boolean(
      summary.would_require_approval || (isDryRun && summary.requires_approval)
    );
    const requiresApproval = queuedForApproval || (!isDryRun && summary.requires_approval === true);
    const riskyCount = countRiskySteps(payload, summary);

    const riskFlags = [];
    if (Array.isArray(summary.risk_flags)) riskFlags.push(...summary.risk_flags);
    if (Array.isArray(payload.risk_flags)) riskFlags.push(...payload.risk_flags);
    const plannedMuts = Array.isArray(payload.planned_mutations)
      ? payload.planned_mutations
      : (payload.raw && Array.isArray(payload.raw.planned_mutations) ? payload.raw.planned_mutations : []);
    plannedMuts.forEach((m) => {
      if (Array.isArray(m.risk_reasons)) riskFlags.push(...m.risk_reasons);
    });
    const uniqueRisks = [...new Set(riskFlags.filter(Boolean).map(prettyText))];

    $('demo-result-title').textContent = payload.title || meta.title;
    $('demo-result-subtitle').textContent = payload.description || meta.subtitle;

    const statusBadge = $('demo-result-status');
    if (isError) {
      statusBadge.className = 'status-tag status-tag--danger';
      statusBadge.textContent = 'Ошибка';
    } else if (requiresApproval) {
      statusBadge.className = 'status-tag status-tag--warn';
      statusBadge.textContent = 'Ожидает HITL';
    } else if (predictedApproval) {
      statusBadge.className = 'status-tag status-tag--warn';
      statusBadge.textContent = 'Dry-Run · потребуется HITL';
    } else {
      statusBadge.className = 'status-tag';
      statusBadge.textContent = isDryRun ? 'Dry-Run выполнен' : 'Выполнено';
    }

    const metrics = [];
    if (isError) {
      metrics.push({ label: 'Ошибка', value: prettyText(errorText), tone: 'warn' });
    } else {
      if (savedTokens !== null && Number.isFinite(savedTokens) && savedTokens > 0) {
        metrics.push({ label: 'Экономия на ход', value: `${formatInt(savedTokens)} ток.`, tone: 'ok' });
      }
      if (amountMinor !== null && Number(amountMinor) > 0) {
        metrics.push({ label: 'Сумма операции', value: formatRubFromMinor(amountMinor), tone: '' });
      }
      if (summary.steps_count !== undefined) {
        metrics.push({ label: 'Шагов в трассе', value: formatInt(summary.steps_count), tone: '' });
      }
      if (riskyCount !== null && riskyCount > 0) {
        metrics.push({ label: 'Рискованных шагов', value: formatInt(riskyCount), tone: 'warn' });
      }
      metrics.push({
        label: 'Контроль HITL',
        value: requiresApproval
          ? 'Заявка ждёт одобрения'
          : predictedApproval
            ? 'Потребуется при выполнении'
            : (riskyCount && !state.policy.enabled ? 'HITL выключен в политике' : 'Одобрение не нужно'),
        tone: requiresApproval || predictedApproval || (riskyCount && !state.policy.enabled) ? 'warn' : 'ok'
      });
    }

    $('demo-metrics-strip').innerHTML = metrics.map((m) => `
      <div class="metric-cell">
        <span class="metric-cell-label">${escapeHtml(m.label)}</span>
        <span class="metric-cell-value${m.tone === 'warn' ? ' metric-cell-value--warn' : m.tone === 'ok' ? ' metric-cell-value--ok' : ''}">${escapeHtml(m.value)}</span>
      </div>
    `).join('');

    const risksBox = $('demo-risks');
    if (uniqueRisks.length > 0) {
      risksBox.hidden = false;
      risksBox.innerHTML = `<strong>Флаги риска:</strong> ${uniqueRisks.map((r) => `<span>• ${escapeHtml(r)}</span>`).join('')}`;
    } else {
      risksBox.hidden = true;
      risksBox.innerHTML = '';
    }

    const trace = Array.isArray(payload.steps)
      ? payload.steps
      : Array.isArray(payload.step_trace)
        ? payload.step_trace
        : (payload.raw && Array.isArray(payload.raw.step_trace) ? payload.raw.step_trace : []);

    const outcomeLabels = {
      executed_read: 'Чтение выполнено',
      planned_mutation: 'Перехвачено (Dry-Run)',
      simulated_dependent_read: 'Симуляция',
      skipped_offline_read: 'Чтение пропущено (офлайн)',
      skipped_by_when: 'Пропущено',
      matched: 'Найден в каталоге',
      ok: 'Успешно'
    };

    const traceBox = $('demo-trace');
    if (trace.length > 0) {
      traceBox.innerHTML = trace.map((step, i) => `
        <div class="trace-row">
          <span class="trace-num">${i + 1}</span>
          <span class="trace-tool">${escapeHtml(step.tool || step.id || 'step')}</span>
          <span class="trace-detail">${escapeHtml(prettyText(step.detail || step.path || step.source || ''))}</span>
          <span class="trace-outcome">${escapeHtml(outcomeLabels[step.status || step.action] || step.status || step.action || 'OK')}</span>
        </div>
      `).join('');
    } else {
      traceBox.innerHTML = '';
    }

    $('demo-result-json').textContent = JSON.stringify(payload.raw || payload, null, 2);
    panel.hidden = false;
  }

  /* =========================================================
     Detail / Settings / Help Drawers
     ========================================================= */

  async function openToolDrawer(toolName) {
    const basic = state.tools.find((t) => t.name === toolName);
    if (!basic) return;
    state.drawerContext = { type: 'tool', toolName, basic };
    state.drawerTab = 'overview';

    $('drawer-title').textContent = basic.name;
    $('drawer-subtitle').textContent = `${basic.method || 'API'} · ${basic.path || formatSourceLabel(basic.source)}`;
    $('drawer-tabs').hidden = false;
    openDrawerById('detail-drawer');

    renderDrawerContent();
    await ensureMappingLoaded();
    if (state.drawerContext && state.drawerContext.type === 'tool' && state.drawerContext.toolName === toolName) {
      renderDrawerContent();
    }
  }

  function openJsonDrawer(title, subtitle, jsonObj) {
    state.drawerContext = { type: 'json', jsonObj };
    $('drawer-title').textContent = title;
    $('drawer-subtitle').textContent = subtitle || '';
    $('drawer-tabs').hidden = true;
    $('drawer-body').innerHTML = `<pre class="code-pre">${escapeHtml(JSON.stringify(jsonObj, null, 2))}</pre>`;
    openDrawerById('detail-drawer');
  }

  function openSettingsDrawer() {
    $('reset-step-1').hidden = false;
    $('reset-step-2').hidden = true;
    $('admin-key-input').value = '';
    $('account-login-nick').value = state.accountId;
    renderSettingsDrawerState();
    openDrawerById('settings-drawer');
  }

  function renderDrawerContent() {
    if (!state.drawerContext || state.drawerContext.type !== 'tool') return;
    const { toolName, basic } = state.drawerContext;
    const detailed = state.mappingByName.get(toolName) || basic;

    document.querySelectorAll('#drawer-tabs .drawer-tab').forEach((tab) => {
      tab.classList.toggle('is-active', tab.dataset.drawerTab === state.drawerTab);
    });

    const body = $('drawer-body');
    if (state.drawerTab === 'schema') {
      const schemaPayload = {
        input_schema: detailed.input_schema || { required: detailed.required_args || [] },
        ...(detailed.response_schema ? { response_schema: detailed.response_schema } : {}),
        ...(detailed.plan ? { plan: detailed.plan } : {})
      };
      body.innerHTML = `<pre class="code-pre">${escapeHtml(JSON.stringify(schemaPayload, null, 2))}</pre>`;
      return;
    }

    const inputProps = (detailed.input_schema && detailed.input_schema.properties) || {};
    const requiredSet = new Set(detailed.required_args || (detailed.input_schema && detailed.input_schema.required) || []);
    const propNames = Object.keys(inputProps);
    const hasAutoIdemp = Array.isArray(detailed.parameters) && detailed.parameters.some((p) => p.auto_idempotence);

    let paramsHtml = '';
    if (propNames.length > 0) {
      paramsHtml = propNames.map((key) => {
        const prop = inputProps[key] || {};
        const typeStr = Array.isArray(prop.type) ? prop.type.join(' | ') : (prop.type || (prop.properties ? 'object' : 'any'));
        const reqBadge = requiredSet.has(key) ? '<span class="param-req">обязательно</span>' : '';
        return `
          <div class="param-item">
            <div class="param-head">
              <span class="param-name">${escapeHtml(key)}</span>
              <span class="param-type">${escapeHtml(typeStr)}</span>
              ${reqBadge}
            </div>
            ${prop.description ? `<div class="param-desc">${escapeHtml(prop.description)}</div>` : ''}
          </div>
        `;
      }).join('');
    } else if (requiredSet.size > 0) {
      paramsHtml = [...requiredSet].map((key) => `
        <div class="param-item">
          <div class="param-head">
            <span class="param-name">${escapeHtml(key)}</span>
            <span class="param-req">обязательно</span>
          </div>
        </div>
      `).join('');
    } else {
      paramsHtml = '<p class="muted-meta">Обязательных параметров нет.</p>';
    }

    const dupNote = detailed.covered_by_official_mcp && detailed.official_mcp_tool
      ? `<p class="muted-meta">Аналог в Official MCP: <code>${escapeHtml(detailed.official_mcp_tool)}</code></p>`
      : '';
    const idempNote = hasAutoIdemp
      ? `<div class="inline-row"><span class="muted-meta">Заголовок Idempotence-Key подставляется шлюзом автоматически</span><button type="button" class="info-btn" data-tip="Idempotence-Key" aria-label="Что такое Idempotence-Key">i</button></div>`
      : '';

    body.innerHTML = `
      <div>
        <div class="field-label">Описание</div>
        <p style="margin:6px 0 0;color:var(--ink);">${escapeHtml(detailed.description || detailed.summary || 'Нет описания')}</p>
      </div>
      ${dupNote}
      ${idempNote}
      <div>
        <div class="field-label" style="margin-bottom:6px;">Аргументы</div>
        ${paramsHtml}
      </div>
    `;
  }

  /* =========================================================
     Info Popover
     ========================================================= */

  function showInfoPopover(anchorBtn, key) {
    const tip = TIPS[key];
    const pop = $('info-popover');
    if (!tip || !pop) return;

    if (!pop.hidden && pop.dataset.activeKey === key) {
      hideInfoPopover();
      return;
    }

    pop.dataset.activeKey = key;
    pop.innerHTML = `<strong>${escapeHtml(tip.title)}</strong><span>${escapeHtml(tip.body)}</span>`;
    pop.hidden = false;

    const rect = anchorBtn.getBoundingClientRect();
    const popRect = pop.getBoundingClientRect();
    const margin = 12;
    let top = rect.bottom + 8;
    if (top + popRect.height > window.innerHeight - margin) {
      top = Math.max(margin, rect.top - popRect.height - 8);
    }
    let left = rect.left + rect.width / 2 - popRect.width / 2;
    left = Math.max(margin, Math.min(left, window.innerWidth - popRect.width - margin));

    pop.style.top = `${Math.round(top)}px`;
    pop.style.left = `${Math.round(left)}px`;
  }

  function hideInfoPopover() {
    const pop = $('info-popover');
    if (pop) {
      pop.hidden = true;
      pop.dataset.activeKey = '';
    }
  }

  /* =========================================================
     Connect Probe & Sandbox Actions
     ========================================================= */

  async function testMcpConnection() {
    const out = $('connect-probe-result');
    if (!out) return;
    out.hidden = false;
    out.className = 'probe-result';
    out.textContent = 'Проверка /ready и JSON-RPC tools/list...';

    const t0 = performance.now();
    try {
      const readyRes = await apiFetch('/ready');
      const mcpResp = await fetch('/mcp', {
        method: 'POST',
        headers: buildHeaders({
          'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream'
        }),
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} })
      });
      const ms = Math.round(performance.now() - t0);
      if (!readyRes.ok) {
        out.className = 'probe-result is-error';
        out.textContent = `Шлюз не готов (/ready вернул ${readyRes.status}).`;
        return;
      }
      const txt = await mcpResp.text();
      let rpc = null;
      try {
        rpc = JSON.parse(txt);
      } catch {
        // Streamable HTTP may answer as SSE: take the last `data:` JSON frame.
        const frames = txt.split(/\r?\n/).filter((line) => line.startsWith('data:'));
        for (const frame of frames) {
          try {
            rpc = JSON.parse(frame.slice(5).trim());
          } catch {
            // ignore malformed frame
          }
        }
      }
      const tools = rpc && rpc.result && Array.isArray(rpc.result.tools) ? rpc.result.tools : null;
      if (!mcpResp.ok || !rpc || rpc.error || !tools) {
        out.className = 'probe-result is-error';
        const reason = rpc && rpc.error
          ? (rpc.error.message || JSON.stringify(rpc.error))
          : (!mcpResp.ok ? `HTTP ${mcpResp.status}` : 'ответ без result.tools');
        out.textContent = `Шлюз отвечает на /ready, но MCP tools/list не прошёл проверку: ${reason}.`;
        return;
      }
      const toolNames = tools.map((t) => t && t.name).filter(Boolean);
      const totalTools = (readyRes.data && readyRes.data.total_tools) || state.tools.length;
      out.textContent = `Подключение успешно за ${ms} мс · ${toolNames.length} метаинструмента (${toolNames.join(', ')}) поверх ${totalTools} операций каталога.`;
    } catch {
      out.className = 'probe-result is-error';
      out.textContent = 'Не удалось подключиться к /ready или /mcp.';
    }
  }

  async function runSandboxSearch() {
    const body = { account_id: state.accountId };
    if (state.sandboxSearchMode === 'code') {
      body.code = $('sb-code').value;
    } else {
      const q = $('sb-query').value.trim();
      const tag = $('sb-tag').value.trim();
      const method = $('sb-method').value.trim();
      if (q) body.query = q;
      if (tag) body.tag = tag;
      if (method) body.method = method;
      body.compact = $('sb-compact').checked;
      body.include_schemas = $('sb-schemas').checked;
    }

    const res = await apiFetch('/api/search', { method: 'POST', body });
    const out = $('sandbox-search-output');
    const pre = $('sandbox-search-pre');
    const meta = $('sandbox-search-meta');
    out.hidden = false;

    if (!res.ok) {
      meta.textContent = `Ошибка ${res.status}`;
      pre.textContent = JSON.stringify(res.data, null, 2);
      return;
    }
    const result = res.data && res.data.result;
    meta.textContent = Array.isArray(result) ? `Найдено: ${result.length}` : 'Выполнено';
    pre.textContent = JSON.stringify(res.data, null, 2);
    refreshDashboard(true);
  }

  async function runSandboxExecute(dryRun) {
    let plan;
    try {
      plan = JSON.parse($('sandbox-plan-input').value);
    } catch {
      showToast('Некорректный JSON в поле плана', 'error');
      return;
    }

    const role = $('sb-role') ? $('sb-role').value : '';
    const extraHeaders = role ? { 'X-Agent-Role': role } : {};
    const res = await apiFetch('/api/execute', {
      method: 'POST',
      headers: extraHeaders,
      body: { plan, dry_run: dryRun, account_id: state.accountId }
    });

    const out = $('sandbox-execute-output');
    const metricsEl = $('sandbox-impact-metrics');
    const risksEl = $('sandbox-impact-risks');
    const pre = $('sandbox-execute-pre');
    out.hidden = false;
    pre.textContent = JSON.stringify(res.data, null, 2);

    if (!res.ok) {
      metricsEl.innerHTML = `<div class="metric-cell"><span class="metric-cell-label">Ошибка</span><span class="metric-cell-value metric-cell-value--warn">${escapeHtml(describeHttpError(res, 'Ошибка выполнения'))}</span></div>`;
      risksEl.hidden = true;
      return;
    }

    const data = res.data || {};
    if (data.ok === false || data.error) {
      metricsEl.innerHTML = `<div class="metric-cell"><span class="metric-cell-label">Ошибка</span><span class="metric-cell-value metric-cell-value--warn">${escapeHtml(prettyText(data.error || 'План завершился с ошибкой'))}</span></div>`;
      risksEl.hidden = true;
      refreshDashboard(true);
      return;
    }
    if (data.dry_run && data.summary) {
      const s = data.summary;
      const riskyCount = countRiskySteps(data, s);
      const cells = [
        { label: 'Чтений / мутаций', value: `${s.read_calls_executed || 0} / ${s.mutations_planned || 0}` },
        { label: 'Сумма операций', value: s.total_amount_minor ? formatRubFromMinor(s.total_amount_minor) : '0 ₽' },
        { label: 'Подтверждение HITL', value: s.would_require_approval ? 'Потребуется при выполнении' : 'Не требуется', warn: s.would_require_approval }
      ];
      if (riskyCount !== null && riskyCount > 0) {
        cells.push({ label: 'Рискованных шагов', value: formatInt(riskyCount), warn: true });
      }
      metricsEl.innerHTML = cells.map((c) => `
        <div class="metric-cell">
          <span class="metric-cell-label">${escapeHtml(c.label)}</span>
          <span class="metric-cell-value${c.warn ? ' metric-cell-value--warn' : ''}">${escapeHtml(c.value)}</span>
        </div>
      `).join('');

      const risks = [];
      (data.planned_mutations || []).forEach((m) => (m.risk_reasons || []).forEach((r) => risks.push(r)));
      if (risks.length > 0) {
        risksEl.hidden = false;
        risksEl.innerHTML = `<strong>Выявленные риски:</strong> ${[...new Set(risks.map(prettyText))].map((r) => `<span>• ${escapeHtml(r)}</span>`).join('')}`;
      } else {
        risksEl.hidden = true;
      }
    } else if (data.status === 'approval_required') {
      metricsEl.innerHTML = `
        <div class="metric-cell">
          <span class="metric-cell-label">Статус</span>
          <span class="metric-cell-value metric-cell-value--warn">Отправлено в HITL</span>
        </div>
        <div class="metric-cell">
          <span class="metric-cell-label">ID заявки</span>
          <span class="metric-cell-value">${escapeHtml(data.approval_id || '')}</span>
        </div>
        ${Array.isArray(data.risky_steps) && data.risky_steps.length ? `
        <div class="metric-cell">
          <span class="metric-cell-label">Рискованных шагов</span>
          <span class="metric-cell-value metric-cell-value--warn">${escapeHtml(formatInt(data.risky_steps.length))}</span>
        </div>` : ''}
      `;
      risksEl.hidden = true;
    } else {
      metricsEl.innerHTML = `
        <div class="metric-cell">
          <span class="metric-cell-label">Результат</span>
          <span class="metric-cell-value metric-cell-value--ok">Успешно выполнено</span>
        </div>
      `;
      risksEl.hidden = true;
    }

    refreshDashboard(true);
  }

  /* =========================================================
     Event Delegation & Hotkeys
     ========================================================= */

  function isEditableTarget(el) {
    if (!el) return false;
    const tag = el.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
  }

  function bindEvents() {
    window.addEventListener('hashchange', () => {
      switchView(parseHashView(), { pushHash: false });
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        hideInfoPopover();
        if (state.activeDrawerId) closeDrawers();
        closeMobileSidebar();
        return;
      }

      if (isEditableTarget(e.target) || e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.key === '[') {
        e.preventDefault();
        setSidebarCollapsed(!state.sidebarCollapsed);
      } else if (e.key === '/') {
        e.preventDefault();
        switchView('tools').then(() => {
          const input = $('tools-search-input');
          if (input) input.focus();
        });
      }
    });

    document.addEventListener('click', async (e) => {
      const target = e.target;

      // Info popover
      const tipBtn = target.closest('.info-btn[data-tip]');
      if (tipBtn) {
        e.stopPropagation();
        showInfoPopover(tipBtn, tipBtn.dataset.tip);
        return;
      }
      if (!target.closest('#info-popover')) {
        hideInfoPopover();
      }

      // Mobile menu
      if (target.closest('#mobile-menu-btn')) {
        openMobileSidebar();
        return;
      }
      if (target.id === 'mobile-backdrop') {
        closeMobileSidebar();
        return;
      }

      // Accordion group toggle
      const groupBtn = target.closest('[data-toggle-group]');
      if (groupBtn) {
        const groupName = groupBtn.dataset.toggleGroup;
        if (state.sidebarCollapsed && window.innerWidth > 960) {
          setSidebarCollapsed(false);
          const acc = groupBtn.closest('.nav-accordion');
          if (acc) acc.classList.add('is-open');
          const defaultNav = groupBtn.dataset.defaultNav;
          if (defaultNav) await switchView(defaultNav);
        } else {
          const acc = groupBtn.closest('.nav-accordion');
          if (acc) acc.classList.toggle('is-open');
        }
        return;
      }

      // Navigation links
      const navLink = target.closest('[data-nav]');
      if (navLink) {
        e.preventDefault();
        await switchView(navLink.dataset.nav);
        return;
      }

      // Demo buttons
      const demoBtn = target.closest('[data-demo]');
      if (demoBtn) {
        await runDemoScenario(demoBtn.dataset.demo, demoBtn);
        return;
      }

      // Named data-action buttons
      const actionBtn = target.closest('[data-action]');
      if (actionBtn) {
        const act = actionBtn.dataset.action;
        if (act === 'toggle-sidebar') {
          setSidebarCollapsed(!state.sidebarCollapsed);
        } else if (act === 'dismiss-test-banner') {
          state.testBannerDismissed = true;
          if ($('home-test-banner')) $('home-test-banner').hidden = true;
        } else if (act === 'quick-demo') {
          if (state.view !== 'home') await switchView('home');
          await runDemoScenario('refund_hitl_preview');
        } else if (act === 'close-demo-panel') {
          $('demo-result-panel').hidden = true;
        } else if (act === 'copy-mcp-url') {
          await copyText($('home-mcp-url').value, 'MCP-адрес скопирован');
        } else if (act === 'copy-connect-config') {
          await copyText($('connect-config-code').textContent, 'Конфигурация скопирована');
        } else if (act === 'test-mcp-connection') {
          await testMcpConnection();
        } else if (act === 'copy-webhook-url') {
          await copyText($('webhook-endpoint-url').value, 'URL вебхука скопирован');
        } else if (act === 'copy-issued-token') {
          await copyText($('token-reveal-value').value, 'Токен агента скопирован');
        } else if (act === 'hide-token-banner') {
          $('token-reveal-banner').hidden = true;
          $('token-reveal-value').value = '';
        } else if (act === 'sandbox-dry-run') {
          await runSandboxExecute(true);
        } else if (act === 'sandbox-execute') {
          await runSandboxExecute(false);
        } else if (act === 'open-settings') {
          openSettingsDrawer();
        } else if (act === 'open-help') {
          openDrawerById('help-drawer');
        } else if (act === 'close-drawers') {
          closeDrawers();
        } else if (act === 'clear-admin-key') {
          state.adminKey = '';
          sessionStorage.removeItem(ADMIN_KEY_STORAGE);
          clearIssuedTokens();
          showToast('Ключ администратора удалён из сессии');
          await refreshDashboard();
        } else if (act === 'reload-catalog') {
          const res = await apiFetch('/reload', { method: 'POST' });
          if (res.ok) {
            showToast('Каталог OpenAPI и MCP обновлён', 'ok');
            await refreshDashboard();
          } else {
            showToast((res.data && res.data.error) || 'Нужен ключ администратора', 'error');
          }
        } else if (act === 'arm-reset') {
          $('reset-step-1').hidden = true;
          $('reset-step-2').hidden = false;
        } else if (act === 'cancel-reset') {
          $('reset-step-1').hidden = false;
          $('reset-step-2').hidden = true;
        } else if (act === 'confirm-reset') {
          const res = await apiFetch('/admin/reset', { method: 'POST' });
          if (res.ok) {
            clearIssuedTokens();
            state.accountId = 'shop_1551443';
            state.approvals = [];
            state.webhooksRules = [];
            state.webhooksEvents = [];
            if ($('reset-step-1')) $('reset-step-1').hidden = false;
            if ($('reset-step-2')) $('reset-step-2').hidden = true;
            if ($('wh-sim-output')) { $('wh-sim-output').hidden = true; $('wh-sim-output').textContent = ''; }
            if ($('sandbox-search-output')) $('sandbox-search-output').hidden = true;
            if ($('sandbox-execute-output')) $('sandbox-execute-output').hidden = true;
            showToast('Стенд сброшен к исходному состоянию', 'ok');
            closeDrawers();
            await refreshDashboard();
          } else {
            showToast((res.data && res.data.error) || 'Требуется ключ администратора', 'error');
          }
        }
        return;
      }

      const switchAccBtn = target.closest('[data-switch-account]');
      if (switchAccBtn) {
        const accId = switchAccBtn.dataset.switchAccount;
        closeDrawers();
        await switchAccount(accId);
        showToast(`Аккаунт переключён на ${formatShopTitle(state.accountId)}`, 'ok');
        return;
      }

      const delAccBtn = target.closest('[data-delete-account]');
      if (delAccBtn) {
        const accId = delAccBtn.dataset.deleteAccount;
        const res = await apiFetch(`/admin/accounts/${encodeURIComponent(accId)}`, { method: 'DELETE' });
        if (res.ok) {
          showToast(`Аккаунт ${accId} удалён`);
          if (state.accountId === accId) {
            state.accountId = 'shop_1551443';
          }
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Не удалось удалить аккаунт', 'error');
        }
        return;
      }

      // Drawer backdrop click
      if (target.id === 'drawer-backdrop') {
        closeDrawers();
        return;
      }

      // Copy prompt buttons
      const promptBtn = target.closest('[data-copy-prompt]');
      if (promptBtn) {
        await copyText(promptBtn.dataset.copyPrompt, 'Промпт скопирован');
        return;
      }

      // Connect client tabs
      const clientTab = target.closest('[data-client]');
      if (clientTab) {
        state.connectClient = clientTab.dataset.client;
        renderConnect();
        return;
      }

      // Approvals filter tabs
      const apprTab = target.closest('[data-approvals-filter]');
      if (apprTab) {
        state.approvalsFilter = apprTab.dataset.approvalsFilter;
        renderApprovals();
        return;
      }

      // Approve / Reject / Inspect approval
      const approveBtn = target.closest('[data-approve-id]');
      if (approveBtn) {
        const res = await apiFetch(`/approvals/${encodeURIComponent(approveBtn.dataset.approveId)}/approve`, {
          method: 'POST',
          body: { execute: true }
        });
        if (res.ok) {
          showToast('Заявка одобрена и выполнена', 'ok');
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Ошибка одобрения', 'error');
        }
        return;
      }

      const rejectBtn = target.closest('[data-reject-id]');
      if (rejectBtn) {
        const res = await apiFetch(`/approvals/${encodeURIComponent(rejectBtn.dataset.rejectId)}/reject`, { method: 'POST' });
        if (res.ok) {
          showToast('Заявка отклонена');
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Ошибка отклонения', 'error');
        }
        return;
      }

      const inspectApprBtn = target.closest('[data-inspect-approval]');
      if (inspectApprBtn) {
        const item = state.approvals.find((a) => a.id === inspectApprBtn.dataset.inspectApproval);
        if (item) openJsonDrawer(`Заявка ${item.id}`, item.status, item);
        return;
      }

      // Install pack
      const installPackBtn = target.closest('[data-install-pack]');
      if (installPackBtn) {
        const packId = installPackBtn.dataset.installPack;
        const res = await apiFetch(`/packs/${encodeURIComponent(packId)}/install`, {
          method: 'POST',
          body: { account_id: state.accountId }
        });
        if (res.ok) {
          showToast('Пакет сценариев установлен', 'ok');
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Не удалось установить пакет', 'error');
        }
        return;
      }

      // Action buttons
      const toSbBtn = target.closest('[data-action-to-sandbox]');
      if (toSbBtn) {
        const act = state.actions.find((a) => a.name === toSbBtn.dataset.actionToSandbox);
        if (act) {
          const plan = { steps: [{ id: 'run', tool: act.name, arguments: {} }], return: ['run'] };
          $('sandbox-plan-input').value = JSON.stringify(plan, null, 2);
          await switchView('sandbox');
        }
        return;
      }

      const inspActBtn = target.closest('[data-inspect-action]');
      if (inspActBtn) {
        const act = state.actions.find((a) => a.name === inspActBtn.dataset.inspectAction);
        if (act) openJsonDrawer(act.name, 'Сохранённый сценарий', act);
        return;
      }

      const delActBtn = target.closest('[data-delete-action]');
      if (delActBtn) {
        const name = delActBtn.dataset.deleteAction;
        const res = await apiFetch(`/actions/${encodeURIComponent(name)}?account_id=${encodeURIComponent(state.accountId)}`, { method: 'DELETE' });
        if (res.ok) {
          showToast(`Сценарий ${name} удалён`);
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Не удалось удалить сценарий', 'error');
        }
        return;
      }

      // Tools filter tabs
      const toolTab = target.closest('[data-tool-filter]');
      if (toolTab) {
        state.toolsFilter = toolTab.dataset.toolFilter;
        renderTools();
        return;
      }

      // Tool table row -> Drawer
      const toolRow = target.closest('tr[data-tool-name]');
      if (toolRow) {
        await openToolDrawer(toolRow.dataset.toolName);
        return;
      }

      // Drawer tabs
      const drawerTab = target.closest('[data-drawer-tab]');
      if (drawerTab) {
        state.drawerTab = drawerTab.dataset.drawerTab;
        renderDrawerContent();
        return;
      }

      // Overlay presets & delete
      const overlayPreset = target.closest('[data-overlay-preset]');
      if (overlayPreset) {
        const presets = {
          invoices_list: { method: 'GET', path: '/invoices', opid: 'get_invoices', summary: 'Список выставленных счетов магазина' },
          cancel_invoice: { method: 'POST', path: '/invoices/{invoice_id}/cancel', opid: 'post_invoices_cancel', summary: 'Отменить выставленный счёт' },
          webhook_detail: { method: 'GET', path: '/webhooks/{webhook_id}', opid: 'get_webhooks_webhook_id', summary: 'Получить детали подписки вебхука по ID' }
        };
        const p = presets[overlayPreset.dataset.overlayPreset];
        if (p) {
          $('overlay-method').value = p.method;
          $('overlay-path').value = p.path;
          $('overlay-opid').value = p.opid;
          $('overlay-summary').value = p.summary;
        }
        return;
      }

      const delOverlayBtn = target.closest('[data-delete-overlay]');
      if (delOverlayBtn) {
        const opId = delOverlayBtn.dataset.deleteOverlay;
        const res = await apiFetch(`/openapi/custom/${encodeURIComponent(opId)}`, { method: 'DELETE' });
        if (res.ok) {
          showToast(`Метод ${opId} удалён`);
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Ошибка удаления', 'error');
        }
        return;
      }

      // Roles & Agents deletes
      const delRoleBtn = target.closest('[data-delete-role]');
      if (delRoleBtn) {
        const res = await apiFetch(`/roles/${encodeURIComponent(delRoleBtn.dataset.deleteRole)}`, { method: 'DELETE' });
        if (res.ok) {
          showToast('Роль удалена');
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Ошибка удаления роли', 'error');
        }
        return;
      }

      const revokeBtn = target.closest('[data-revoke-agent]');
      if (revokeBtn) {
        const agentId = revokeBtn.dataset.revokeAgent;
        const res = await apiFetch(`/agents/${encodeURIComponent(agentId)}`, { method: 'DELETE' });
        if (res.ok) {
          clearIssuedTokens(agentId);
          showToast('Ключ агента отозван');
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Ошибка отзыва ключа', 'error');
        }
        return;
      }

      // Sandbox mode & presets
      const searchModeBtn = target.closest('[data-search-mode]');
      if (searchModeBtn) {
        state.sandboxSearchMode = searchModeBtn.dataset.searchMode;
        renderSandboxControls();
        return;
      }

      const codePresetBtn = target.closest('[data-code-preset]');
      if (codePresetBtn) {
        $('sb-code').value = codePresetBtn.dataset.codePreset === 'mcp'
          ? '[t["name"] for t in tools if t["source"] == "upstream_mcp"]'
          : '[{"name": t["name"], "method": t["method"]} for t in tools if "payment" in t["name"]]';
        return;
      }

      const planPresetBtn = target.closest('[data-plan-preset]');
      if (planPresetBtn) {
        const plan = buildAdaptivePlanPreset(planPresetBtn.dataset.planPreset);
        $('sandbox-plan-input').value = JSON.stringify(plan, null, 2);
        return;
      }

      // Webhook rule delete
      const delWhBtn = target.closest('[data-delete-wh-rule]');
      if (delWhBtn) {
        const res = await apiFetch(`/webhooks/rules/${encodeURIComponent(delWhBtn.dataset.deleteWhRule)}`, { method: 'DELETE' });
        if (res.ok) {
          showToast('Правило вебхука удалено');
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Ошибка удаления правила', 'error');
        }
        return;
      }

      // Log row click -> Drawer
      const logRow = target.closest('tr[data-log-index]');
      if (logRow) {
        const ev = state.events[Number(logRow.dataset.logIndex)];
        if (ev) openJsonDrawer(`Событие ${ev.kind || ''}`, formatDateTime(ev.timestamp), ev);
      }
    });

    // Inputs & forms
    $('sidebar-account-select')?.addEventListener('change', async (e) => {
      await switchAccount(e.target.value);
    });

    // Clear custom validation as soon as the operator edits a ruble field.
    ['policy-threshold-rub', 'agent-max-rub', 'role-max-rub'].forEach((id) => {
      $(id)?.addEventListener('input', (e) => {
        e.target.setCustomValidity('');
        e.target.setAttribute('aria-invalid', 'false');
      });
    });

    $('connect-agent-select')?.addEventListener('change', (e) => {
      state.connectAgentId = e.target.value;
      renderConnect();
    });

    $('scenarios-show-mock')?.addEventListener('change', (e) => {
      state.showMockPacks = e.target.checked;
      renderScenarios();
    });

    $('tools-search-input')?.addEventListener('input', (e) => {
      state.toolsQuery = e.target.value;
      renderTools();
    });

    $('role-tool-search')?.addEventListener('input', () => {
      renderRoleToolPicker();
    });

    $('role-tool-picker')?.addEventListener('change', (e) => {
      const cb = e.target.closest('input[data-role-tool]');
      if (!cb) return;
      if (cb.checked) state.selectedRoleTools.add(cb.dataset.roleTool);
      else state.selectedRoleTools.delete(cb.dataset.roleTool);
    });

    $('policy-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const enabled = $('policy-enabled-input').checked;
      const threshold = validateRubField($('policy-threshold-rub'), { allowEmpty: false });
      if (!threshold.ok) return;
      const res = await apiFetch('/policy', {
        method: 'POST',
        body: { enabled, amount_threshold: threshold.minor }
      });
      const notice = $('policy-auth-notice');
      if (res.ok) {
        if (notice) notice.hidden = true;
        showToast('Политика подтверждений сохранена', 'ok');
        await refreshDashboard();
      } else if (res.status === 401) {
        if (notice) notice.hidden = false;
        showToast('Требуется ключ администратора', 'error');
      } else {
        showToast((res.data && res.data.error) || 'Ошибка сохранения политики', 'error');
      }
    });

    $('create-action-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      try {
        const inputSchema = JSON.parse($('action-schema').value);
        const plan = JSON.parse($('action-plan').value);
        const tags = $('action-tags').value.split(',').map((s) => s.trim()).filter(Boolean);
        const res = await apiFetch('/api/actions', {
          method: 'POST',
          body: {
            name: $('action-name').value.trim(),
            description: $('action-description').value.trim(),
            tags,
            input_schema: inputSchema,
            plan,
            account_id: state.accountId
          }
        });
        if (res.ok) {
          showToast('Сценарий сохранён', 'ok');
          $('action-name').value = '';
          $('action-description').value = '';
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Ошибка сохранения сценария', 'error');
        }
      } catch {
        showToast('Проверьте валидность JSON в input_schema и plan', 'error');
      }
    });

    $('overlay-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      let path = $('overlay-path').value.trim();
      // REST_BASE_URL already ends with /v3: drop a duplicated leading /v3 prefix.
      if (state.health.rest_base_v3 !== false && /^\/?v3(\/|$)/i.test(path)) {
        path = path.replace(/^\/?v3/i, '') || '/';
        if (!path.startsWith('/')) path = `/${path}`;
        $('overlay-path').value = path;
        showToast(`Префикс /v3 уже входит в базу API — путь исправлен на ${path}`);
      }
      const res = await apiFetch('/openapi/custom', {
        method: 'POST',
        body: {
          method: $('overlay-method').value,
          path,
          operation_id: $('overlay-opid').value.trim(),
          summary: $('overlay-summary').value.trim(),
          tag: $('overlay-tag').value.trim() || 'Dynamic OpenAPI'
        }
      });
      if (res.ok) {
        showToast('Метод добавлен в каталог', 'ok');
        await refreshDashboard();
      } else {
        showToast((res.data && res.data.error) || 'Требуется ключ администратора', 'error');
      }
    });

    $('create-agent-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const agentLimit = validateRubField($('agent-max-rub'), { allowEmpty: true });
      if (!agentLimit.ok) return;
      const allow = $('agent-allow').value.split(',').map((s) => s.trim()).filter(Boolean);
      const deny = $('agent-deny').value.split(',').map((s) => s.trim()).filter(Boolean);
      const body = {
        name: $('agent-name').value.trim(),
        role: $('agent-role').value,
        account_id: state.accountId
      };
      if (agentLimit.minor !== null) body.max_amount_minor = agentLimit.minor;
      if (allow.length) body.allowed_tools = allow;
      if (deny.length) body.denied_tools = deny;

      const res = await apiFetch('/agents', { method: 'POST', body });
      if (res.ok && res.data) {
        if (res.data.agent && res.data.token) {
          state.lastIssuedTokens.set(res.data.agent.id, res.data.token);
          $('token-reveal-value').value = res.data.token;
          $('token-reveal-banner').hidden = false;
        }
        $('agent-name').value = '';
        showToast('Ключ агента выпущен', 'ok');
        await refreshDashboard();
      } else {
        showToast((res.data && res.data.error) || 'Требуется ключ администратора', 'error');
      }
    });

    $('create-role-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const methods = [...document.querySelectorAll('#role-methods-group input:checked')].map((i) => i.value);
      const roleLimit = validateRubField($('role-max-rub'), { allowEmpty: true });
      if (!roleLimit.ok) return;
      const body = {
        name: $('role-name').value.trim(),
        label: $('role-label').value.trim(),
        description: $('role-description').value.trim(),
        allowed_methods: methods,
        allowed_tools: [...state.selectedRoleTools],
        can_save_actions: $('role-can-save').checked,
        max_amount_minor: roleLimit.minor
      };
      const res = await apiFetch('/roles', { method: 'POST', body });
      if (res.ok) {
        state.selectedRoleTools.clear();
        $('role-name').value = '';
        $('role-label').value = '';
        $('role-description').value = '';
        showToast('Кастомная роль создана', 'ok');
        await refreshDashboard();
      } else {
        showToast((res.data && res.data.error) || 'Требуется ключ администратора', 'error');
      }
    });

    $('sandbox-search-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      await runSandboxSearch();
    });

    $('webhook-rule-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      try {
        const mapping = JSON.parse($('wh-mapping').value || '{}');
        const res = await apiFetch('/webhooks/rules', {
          method: 'POST',
          body: {
            event: $('wh-event').value,
            action_name: $('wh-action').value.trim(),
            argument_mapping: mapping,
            dry_run: $('wh-dry-run').checked,
            enabled: true,
            account_id: state.accountId
          }
        });
        if (res.ok) {
          showToast('Правило вебхука добавлено', 'ok');
          await refreshDashboard();
        } else {
          showToast((res.data && res.data.error) || 'Требуется ключ администратора', 'error');
        }
      } catch {
        showToast('Некорректный JSON в маппинге аргументов', 'error');
      }
    });

    $('webhook-sim-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      let payload;
      try {
        payload = JSON.parse($('wh-sim-payload').value);
      } catch {
        showToast('Некорректный JSON в payload вебхука', 'error');
        return;
      }
      // Safe simulator: never the real /webhooks/yookassa; every matching rule runs as dry_run.
      const res = await apiFetch('/webhooks/simulate', { method: 'POST', body: payload });
      const out = $('wh-sim-output');
      out.hidden = false;
      out.textContent = JSON.stringify(res.data, null, 2);
      if (res.ok) {
        const matched = Number(res.data && res.data.matched_rules) || 0;
        showToast(matched > 0
          ? `Симуляция: ${matched} ${pluralRu(matched, ['правило', 'правила', 'правил'])} выполнено в режиме dry_run`
          : 'Симуляция: подходящих правил нет', 'ok');
        await refreshDashboard();
      } else if (res.status === 401 || res.status === 403) {
        if ($('wh-sim-auth-notice')) $('wh-sim-auth-notice').hidden = false;
        showToast(describeHttpError(res, 'Симулятор доступен только администратору'), 'error');
      } else {
        showToast(describeHttpError(res, 'Ошибка симуляции'), 'error');
      }
    });

    $('admin-key-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const key = $('admin-key-input').value.trim();
      if (!key) return;
      state.adminKey = key;
      sessionStorage.setItem(ADMIN_KEY_STORAGE, key);
      await refreshDashboard();
      if (state.adminUnlocked || !state.adminAuthEnabled) {
        showToast('Ключ администратора применён', 'ok');
        if ($('policy-auth-notice')) $('policy-auth-notice').hidden = true;
      } else {
        showToast('Ключ не принят сервером', 'error');
      }
    });

    $('account-login-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const nick = $('account-login-nick').value.trim();
      if (!nick) return;
      const res = await apiFetch('/accounts/login', { method: 'POST', body: { nickname: nick } });
      if (res.ok && res.data && res.data.account) {
        closeDrawers();
        await switchAccount(res.data.account.id);
        showToast(`Аккаунт переключён на ${formatShopTitle(state.accountId)}`, 'ok');
      } else {
        showToast((res.data && res.data.error) || 'Не удалось переключить аккаунт', 'error');
      }
    });
  }

  function startPolling() {
    window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        refreshDashboard(true);
      }
    }, POLL_INTERVAL_MS);

    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        refreshDashboard(true);
      }
    });
  }

  async function init() {
    applySidebarCollapsed();
    bindEvents();
    const initialView = parseHashView();
    await switchView(initialView, { pushHash: false });
    await refreshDashboard(true);
    startPolling();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
