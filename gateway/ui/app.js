(() => {
  'use strict';

  const VIEWS = ['home', 'connect', 'approvals', 'scenarios', 'tools', 'access', 'sandbox', 'webhooks', 'logs', 'about', 'docs'];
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
    about: 'settings',
    docs: null
  };
  const DEFAULT_ORIGIN = 'https://yookassa.ruka.me';
  const POLL_INTERVAL_MS = 10000;
  const ADMIN_KEY_STORAGE = 'yoogate_admin_key';
  const SIDEBAR_COLLAPSED_KEY = 'yoogate_sidebar_collapsed';
  const DRAWER_IDS = [
    'detail-drawer', 'settings-drawer', 'help-drawer', 'policy-drawer', 'scenario-drawer',
    'webhook-rule-drawer', 'webhook-sim-drawer', 'agent-drawer', 'role-drawer'
  ];
  const COPY_FEEDBACK_MS = 1800;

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
    scenariosFilter: 'all',
    scenariosQuery: '',
    accessTab: 'agents',
    webhooksTab: 'rules',
    sandboxMode: 'execute',
    sandboxResultTab: 'human',
    sandboxRoleInitialized: false,
    docsMediaLoaded: false,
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
    const raw = String(rawValue ?? '').replace(/[\s\u00A0₽]/g, '').replace(',', '.');
    if (raw === '') {
      return allowEmpty ? { ok: true, minor: null } : { ok: false, error: 'Укажите сумму в рублях' };
    }
    if (/^-/.test(raw)) {
      return { ok: false, error: 'Сумма не может быть отрицательной' };
    }
    if (!/^\d+(\.\d*)?$/.test(raw)) {
      return { ok: false, error: 'Введите сумму цифрами, например 1000 или 999,50' };
    }
    const fraction = raw.split('.')[1] || '';
    if (fraction.length > 2) {
      return { ok: false, error: 'Не больше двух знаков после запятой (копейки)' };
    }
    const val = Number(raw);
    if (!Number.isFinite(val)) {
      return { ok: false, error: 'Сумма должна быть числом' };
    }
    return { ok: true, minor: Math.round(val * 100) };
  }

  function validateRubField(input, opts) {
    if (!input) return { ok: true, minor: null };
    const parsed = parseRubInput(input.value, opts);
    input.setCustomValidity(parsed.ok ? '' : parsed.error);
    input.setAttribute('aria-invalid', parsed.ok ? 'false' : 'true');
    const errEl = input.id ? document.getElementById(`${input.id.replace(/-rub$/, '')}-error`) || document.getElementById(`${input.id}-error`) : null;
    if (errEl) {
      errEl.textContent = parsed.ok ? '' : parsed.error;
      errEl.hidden = parsed.ok;
    }
    if (!parsed.ok) {
      input.focus();
      if (!errEl) showToast(parsed.error, 'error');
    }
    return parsed;
  }

  /** Typographic polish for server-provided trace / risk strings. */
  function prettyText(value) {
    return humanizeKopecks(String(value ?? ''))
      .replace(/\s*->\s*/g, ' → ')
      .replace(/>=/g, '≥')
      .replace(/<=/g, '≤');
  }

  /** Server risk flags may still say "250000 коп.": show them as "2 500 ₽". */
  function humanizeKopecks(text) {
    return String(text ?? '')
      // "до 50 000 коп. (500 ₽)" → "до 500 ₽": drop the kopeck figure when rubles are already given.
      .replace(/(\d(?:[\d \u00A0]*\d)?)\s*коп\.?\s*\(([^)]*₽)\)/g, '$2')
      .replace(/(\d(?:[\d \u00A0]*\d)?)\s*коп\.?/g, (match, digits) => {
        const minor = Number(String(digits).replace(/[ \u00A0]/g, ''));
        return Number.isFinite(minor) ? formatRubFromMinor(minor) : match;
      });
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

  /** Wrap a copy button label so "Скопировать" and "✓ Скопировано" share one grid cell (no layout jump). */
  function prepareCopyButton(btn) {
    if (!btn || btn.dataset.copyReady === '1') return;
    const label = btn.textContent.trim() || 'Скопировать';
    btn.innerHTML = `<span class="copy-label">${escapeHtml(label)}</span><span class="copy-done" aria-hidden="true">✓ Скопировано</span>`;
    btn.dataset.copyReady = '1';
  }

  function flashCopied(btn) {
    if (!btn) return;
    prepareCopyButton(btn);
    if (btn._copyTimer) clearTimeout(btn._copyTimer);
    btn.classList.add('is-copied');
    btn.setAttribute('aria-label', 'Скопировано');
    btn._copyTimer = window.setTimeout(() => {
      btn.classList.remove('is-copied');
      btn.removeAttribute('aria-label');
      btn._copyTimer = null;
    }, COPY_FEEDBACK_MS);
  }

  /** Copy with in-place button feedback; a toast is shown only on failure. */
  async function copyText(text, btn = null) {
    const legacyCopy = () => {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.top = '0';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    };
    let copied = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext) {
        await navigator.clipboard.writeText(String(text ?? ''));
        copied = true;
      }
    } catch {
      copied = false;
    }
    if (!copied) {
      try {
        copied = legacyCopy();
      } catch {
        copied = false;
      }
    }
    if (copied) {
      if (btn && btn.nodeType === 1) flashCopied(btn);
    } else {
      showToast('Не удалось скопировать текст', 'error');
    }
  }

  /* =========================================================
     Background scroll lock for drawers / modals
     ========================================================= */

  function lockScroll() {
    const body = document.body;
    if (body.classList.contains('is-scroll-locked')) return;
    const scrollbar = window.innerWidth - document.documentElement.clientWidth;
    body.style.paddingRight = scrollbar > 0 ? `${scrollbar}px` : '';
    body.classList.add('is-scroll-locked');
  }

  function unlockScroll() {
    const body = document.body;
    body.classList.remove('is-scroll-locked');
    body.style.paddingRight = '';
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
    lockScroll();
  }

  function closeMobileSidebar() {
    const sidebar = $('sidebar');
    const backdrop = $('mobile-backdrop');
    const btn = $('mobile-menu-btn');
    const wasOpen = sidebar && sidebar.classList.contains('is-mobile-open');
    if (sidebar) sidebar.classList.remove('is-mobile-open');
    if (backdrop) backdrop.hidden = true;
    if (btn) btn.setAttribute('aria-expanded', 'false');
    if (wasOpen && !state.activeDrawerId) unlockScroll();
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
    lockScroll();

    requestAnimationFrame(() => {
      backdrop.classList.add('is-open');
      drawer.classList.add('is-open');
    });
    window.setTimeout(() => {
      if (state.activeDrawerId !== drawerId) return;
      const focusTarget = drawer.querySelector('input:not([type="hidden"]):not([readonly]), select, textarea') || drawer.querySelector('[data-action="close-drawers"]');
      if (focusTarget && typeof focusTarget.focus === 'function') focusTarget.focus({ preventScroll: true });
    }, 230);
  }

  function closeDrawers(immediate = false) {
    if (state.drawerCloseTimer) {
      clearTimeout(state.drawerCloseTimer);
      state.drawerCloseTimer = null;
    }
    const backdrop = $('drawer-backdrop');
    state.activeDrawerId = null;
    unlockScroll();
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
    const raw = (window.location.hash || '').replace(/^#\/?/, '').trim().toLowerCase().split('/')[0];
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

    const activeGroup = Object.prototype.hasOwnProperty.call(VIEW_TO_GROUP, target) ? VIEW_TO_GROUP[target] : 'operations';
    document.querySelectorAll('.nav-accordion').forEach((acc) => {
      const isActiveGroup = acc.dataset.group === activeGroup;
      acc.classList.toggle('has-active', isActiveGroup);
      if (isActiveGroup) acc.classList.add('is-open');
    });

    document.querySelectorAll('.nav-subitem[data-nav], .nav-standalone[data-nav]').forEach((link) => {
      const active = link.dataset.nav === target;
      link.classList.toggle('is-active', active);
      if (active) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });

    closeMobileSidebar();
    hideInfoPopover();
    window.scrollTo(0, 0);
    if (target === 'docs') {
      loadDocsMedia();
      updateDocsToc();
    }

    await hydrateActiveView(true);
    renderAll();
  }

  /* =========================================================
     Docs page: lazy screencasts, anchors, sticky TOC scroll-spy
     ========================================================= */

  function loadDocsMedia() {
    if (state.docsMediaLoaded) return;
    state.docsMediaLoaded = true;
    document.querySelectorAll('.video-card img[data-src]').forEach((img) => {
      const card = img.closest('.video-card');
      img.addEventListener('load', () => {
        img.hidden = false;
        if (card) card.classList.add('has-media');
      }, { once: true });
      img.addEventListener('error', () => {
        img.hidden = true;
        if (card) card.classList.remove('has-media');
      }, { once: true });
      img.src = img.dataset.src;
    });
  }

  async function goToDocAnchor(anchorId) {
    if (state.activeDrawerId) closeDrawers(true);
    if (state.view !== 'docs') await switchView('docs');
    const el = $(anchorId);
    if (!el) return;
    const top = el.getBoundingClientRect().top + window.scrollY - 20;
    window.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
    setActiveDocLink(anchorId);
  }

  function setActiveDocLink(anchorId) {
    document.querySelectorAll('#docs-toc [data-doc-anchor]').forEach((a) => {
      const active = a.dataset.docAnchor === anchorId;
      a.classList.toggle('is-active', active);
      if (active) a.setAttribute('aria-current', 'true');
      else a.removeAttribute('aria-current');
    });
  }

  let docsTocRaf = 0;
  function updateDocsToc() {
    if (state.view !== 'docs' || docsTocRaf) return;
    docsTocRaf = requestAnimationFrame(() => {
      docsTocRaf = 0;
      const sections = [...document.querySelectorAll('[data-doc-section]')];
      if (!sections.length) return;
      let current = sections[0].id;
      const nearBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4;
      if (nearBottom) {
        current = sections[sections.length - 1].id;
      } else {
        for (const s of sections) {
          if (s.getBoundingClientRect().top <= 140) current = s.id;
        }
      }
      setActiveDocLink(current);
    });
  }

  /* =========================================================
     Rendering
     ========================================================= */

  function renderAll() {
    renderSidebar();
    renderDocsUrls();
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
      $('home-hero-subtitle').textContent = `YooGate безопасно подключает AI-ассистента к магазину ЮKassa: агент видит ${gwCount} простых инструмента вместо ${formatInt(catalogCount)} операций, а возвраты и крупные суммы ждут вашего подтверждения.`;
    }

    renderIntegrationStatus();

    if ($('hero-compare-pct')) $('hero-compare-pct').textContent = formatPercent(savedPct);
    if ($('hero-naive-val')) $('hero-naive-val').textContent = `${formatInt(naiveTok)} ток.`;
    if ($('hero-gw-val')) $('hero-gw-val').textContent = `${formatInt(gwTok)} ток.`;
    if ($('hero-gw-bar')) {
      const ratio = naiveTok > 0 ? Math.max(2.5, Math.min(100, (gwTok / naiveTok) * 100)) : 3;
      $('hero-gw-bar').style.width = `${ratio.toFixed(1)}%`;
    }

    // KPI #1: schema tokens this session did NOT send to the LLM (server metric, grows with every
    // search / execute round, including 1-click demo runs).
    const sessionSaved = Number(totals.schema_overhead_saved_tokens ?? totals.net_tokens_saved ?? 0);
    const sessionRounds = Number(
      (totals.search_filter_calls ?? 0) + (totals.search_code_calls ?? 0) + (totals.execute_calls ?? 0)
    );
    if ($('kpi-session-saved')) $('kpi-session-saved').textContent = `${formatInt(sessionSaved)} ток.`;
    if ($('kpi-session-sub')) {
      $('kpi-session-sub').textContent = `${formatInt(sessionRounds)} ${pluralRu(sessionRounds, ['запрос', 'запроса', 'запросов'])} агента без полного каталога схем`;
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
      $('kpi-hitl-state').textContent = state.policy.enabled ? 'активен' : 'выключен';
      $('kpi-hitl-state').classList.toggle('kpi-value--muted', !state.policy.enabled);
    }
    if ($('kpi-hitl-sub')) {
      $('kpi-hitl-sub').textContent = `от ${formatRubFromMinor(state.policy.amount_threshold)} · ${pendingCount} ${pluralRu(pendingCount, ['ожидает', 'ожидают', 'ожидают'])}`;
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
            <p>Агент ещё ничего не делал в этой сессии.</p>
            <button type="button" class="btn btn-secondary btn-sm" data-demo="catalog_search">Запустить пробный поиск</button>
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

  function renderIntegrationStatus() {
    const h = state.health || {};
    const mcpCount = Number(h.upstream_mcp_tools ?? state.tools.filter((t) => t.source === 'upstream_mcp').length);
    const mcpTotal = Math.max(mcpCount, 9);
    const mcpDown = Boolean(h.upstream_unavailable) || mcpCount === 0;
    const restCount = Number(h.openapi_tools ?? state.tools.filter((t) => t.source === 'openapi').length);
    const restTotal = Math.max(restCount, 36);
    const restAuth = h.rest_auth_configured;
    if ($('home-status-mcp')) {
      $('home-status-mcp').textContent = mcpDown ? 'Official MCP: недоступен' : `Official MCP: ${mcpCount}/${mcpTotal}`;
    }
    if ($('home-status-mcp-dot')) $('home-status-mcp-dot').className = `status-dot ${mcpDown ? 'status-dot--warn' : 'status-dot--ok'}`;
    let restText = `REST API v3: ${restCount}/${restTotal}`;
    if (restAuth === true) restText += ' · подключён';
    else if (restAuth === false) restText += ' · требуется SecretKey';
    if ($('home-status-rest')) $('home-status-rest').textContent = restText;
    if ($('home-status-rest-dot')) {
      $('home-status-rest-dot').className = `status-dot ${restAuth === false || restCount === 0 ? 'status-dot--warn' : 'status-dot--ok'}`;
    }
  }

  function renderStatusTag(status) {
    const s = String(status || 'ok').toLowerCase();
    if (s === 'blocked_by_rbac' || s === 'forbidden') {
      return '<span class="status-tag status-tag--danger">Заблокировано RBAC</span>';
    }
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

  function syncPolicyForm() {
    const enabledInput = $('policy-enabled-input');
    const rubInput = $('policy-threshold-rub');
    if (enabledInput) enabledInput.checked = Boolean(state.policy.enabled);
    if (rubInput) {
      rubInput.value = formatRubInputValue(Number(state.policy.amount_threshold) || 0).replace('.', ',');
      rubInput.setCustomValidity('');
      rubInput.setAttribute('aria-invalid', 'false');
    }
    if ($('policy-threshold-error')) $('policy-threshold-error').hidden = true;
    if ($('policy-auth-notice')) $('policy-auth-notice').hidden = true;
  }

  function renderApprovals() {
    const enabled = Boolean(state.policy.enabled);
    if ($('policy-summary-dot')) $('policy-summary-dot').className = `status-dot ${enabled ? 'status-dot--ok' : 'status-dot--off'}`;
    if ($('policy-summary-text')) {
      $('policy-summary-text').textContent = enabled
        ? `Защита включена · порог от ${formatRubFromMinor(state.policy.amount_threshold)} · возвраты и отмены требуют одобрения`
        : `Защита выключена · операции выполняются без одобрения · сохранённый порог ${formatRubFromMinor(state.policy.amount_threshold)}`;
    }
    if (state.activeDrawerId !== 'policy-drawer') syncPolicyForm();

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
      if (state.approvalsFilter === 'pending') {
        listEl.innerHTML = `
          <div class="empty-state empty-state--roomy">
            <span class="empty-state-icon" aria-hidden="true"><svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 4.5 6v5.5c0 4.5 3.2 8.3 7.5 9.5 4.3-1.2 7.5-5 7.5-9.5V6z" /><polyline points="9 12 11.2 14.2 15.5 9.8" /></svg></span>
            <p class="empty-state-title">Нет заявок, ожидающих подтверждения</p>
            <p>Когда агент попробует оформить возврат или операцию выше порога, заявка появится здесь.</p>
            <button type="button" class="btn btn-secondary btn-sm" data-action="sandbox-refund-preset">Запустить проверку возврата в песочнице →</button>
          </div>
        `;
      } else {
        listEl.innerHTML = '<div class="empty-state empty-state--roomy"><p>История обработанных заявок пока пуста.</p></div>';
      }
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

  function buildScenarioCatalog() {
    const installedNames = new Set(state.actions.map((a) => a.name));
    const packByAction = new Map();
    state.packs.forEach((pack) => {
      (pack.actions || []).forEach((a) => {
        if (!packByAction.has(a.name)) packByAction.set(a.name, pack);
      });
    });

    const rows = [];
    state.actions.forEach((act) => {
      const pack = packByAction.get(act.name) || null;
      rows.push({
        kind: 'installed',
        name: act.name,
        description: act.description || 'Пользовательский сценарий',
        source: pack ? pack.title : 'Свой сценарий (save_action)',
        steps: act.plan && Array.isArray(act.plan.steps) ? act.plan.steps.length : null,
        pack
      });
    });

    state.packs.forEach((pack) => {
      if (!state.showMockPacks && isMockPack(pack)) return;
      (pack.actions || []).forEach((a) => {
        if (installedNames.has(a.name) || a.installed) return;
        rows.push({
          kind: 'available',
          name: a.name,
          description: a.description || '',
          source: pack.title,
          steps: null,
          pack
        });
      });
    });
    return rows;
  }

  function renderScenarios() {
    const mockToggle = $('scenarios-show-mock');
    if (mockToggle) mockToggle.checked = state.showMockPacks;

    document.querySelectorAll('#scenarios-filter-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.scenariosFilter === state.scenariosFilter;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });

    const all = buildScenarioCatalog();
    const q = state.scenariosQuery.trim().toLowerCase();
    const rows = all.filter((row) => {
      if (state.scenariosFilter !== 'all' && row.kind !== state.scenariosFilter) return false;
      if (!q) return true;
      return `${row.name} ${row.description} ${row.source}`.toLowerCase().includes(q);
    });

    const installedCount = all.filter((r) => r.kind === 'installed').length;
    const availableCount = all.length - installedCount;
    if ($('scenarios-actions-count')) {
      $('scenarios-actions-count').textContent = `${installedCount} ${pluralRu(installedCount, ['установлен', 'установлено', 'установлено'])} · ${availableCount} ${pluralRu(availableCount, ['доступен', 'доступно', 'доступно'])}`;
    }

    const box = $('scenarios-catalog');
    if (!box) return;
    if (rows.length === 0) {
      let msg = 'По вашему запросу сценарии не найдены.';
      if (!q && state.scenariosFilter === 'installed') msg = 'Пока нет установленных сценариев. Установите пакет во вкладке «Доступные» или создайте свой.';
      if (!q && state.scenariosFilter === 'available') msg = 'Все доступные сценарии уже установлены.';
      box.innerHTML = `<div class="empty-state empty-state--roomy"><p>${escapeHtml(msg)}</p><button type="button" class="btn btn-secondary btn-sm" data-open-drawer="scenario-drawer">+ Создать сценарий</button></div>`;
      return;
    }

    const body = rows.map((row) => {
      const isInstalled = row.kind === 'installed';
      const pack = row.pack;
      const missing = pack && Array.isArray(pack.missing_tools) ? pack.missing_tools : [];
      const canInstall = pack ? Boolean(pack.compatible) : false;
      const status = isInstalled
        ? '<span class="status-tag">Установлен</span>'
        : canInstall
          ? '<span class="status-tag status-tag--neutral">Доступен</span>'
          : '<span class="status-tag status-tag--warn">Нет инструментов</span>';
      const missingNote = !isInstalled && !canInstall && missing.length
        ? `<span class="cell-sub">Нужны: ${escapeHtml(missing.slice(0, 4).join(', '))}${missing.length > 4 ? '…' : ''}</span>`
        : '';
      const actions = isInstalled
        ? `
            <button type="button" class="btn btn-secondary btn-xs" data-action-to-sandbox="${escapeHtml(row.name)}">В песочницу</button>
            <button type="button" class="btn btn-outline btn-xs" data-inspect-action="${escapeHtml(row.name)}">План</button>
            <button type="button" class="btn btn-outline-danger btn-xs" data-delete-action="${escapeHtml(row.name)}">Удалить</button>
          `
        : `<button type="button" class="btn btn-primary btn-xs" data-install-pack="${escapeHtml(pack ? pack.id : '')}"${canInstall ? '' : ' disabled'} title="Установить все сценарии пакета «${escapeHtml(row.source)}»">Установить пакет</button>`;
      return `
        <tr>
          <td>
            <span class="cell-mono cell-wrap">${escapeHtml(row.name)}</span>
            <span class="cell-sub">${escapeHtml(row.description)}</span>
          </td>
          <td class="cell-wrap">${escapeHtml(row.source)}${missingNote}</td>
          <td class="tabular">${row.steps === null ? '—' : escapeHtml(String(row.steps))}</td>
          <td>${status}</td>
          <td><div class="row-actions">${actions}</div></td>
        </tr>
      `;
    }).join('');

    box.innerHTML = `
      <div class="table-wrap">
        <table class="data-table data-table--scenarios">
          <thead>
            <tr>
              <th>Сценарий</th>
              <th>Источник</th>
              <th>Шаги</th>
              <th>Статус</th>
              <th></th>
            </tr>
          </thead>
          <tbody>${body}</tbody>
        </table>
      </div>
    `;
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
    document.querySelectorAll('#access-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.accessTab === state.accessTab;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    if ($('access-pane-agents')) $('access-pane-agents').hidden = state.accessTab !== 'agents';
    if ($('access-pane-roles')) $('access-pane-roles').hidden = state.accessTab !== 'roles';

    const rolesTbody = $('roles-tbody');
    if (rolesTbody) {
      rolesTbody.innerHTML = state.roles.map((r) => {
        const methods = Array.isArray(r.allowed_methods) ? r.allowed_methods : [];
        const toolsCount = Array.isArray(r.allowed_tools) ? r.allowed_tools.length : 0;
        const methodsHtml = methods.length
          ? methods.map((m) => `<span class="method-pill">${escapeHtml(m)}</span>`).join('')
          : '—';
        return `
          <tr>
            <td>
              <strong class="cell-wrap">${escapeHtml(r.label || r.name)}</strong>
              <span class="cell-sub cell-wrap">${escapeHtml(humanizeKopecks(r.description || r.name))}</span>
            </td>
            <td>
              <div class="method-pills">${methodsHtml}</div>
              <span class="cell-sub">${toolsCount ? `Инструментов в списке: ${toolsCount}` : 'Все инструменты каталога'}</span>
            </td>
            <td class="tabular">${escapeHtml(formatRoleLimit(r.max_amount_minor))}</td>
            <td>${r.can_save_actions ? 'Разрешено' : 'Запрещено'}</td>
            <td class="cell-actions">
              ${r.builtin ? '<span class="muted-meta">Встроенная</span>' : `<button type="button" class="btn btn-outline-danger btn-xs" data-delete-role="${escapeHtml(r.name)}">Удалить</button>`}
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
        agentsBox.innerHTML = '<div class="empty-state empty-state--roomy"><p>Активных ключей агентов нет. Выпустите ключ, чтобы ограничить права подключённой модели.</p><button type="button" class="btn btn-secondary btn-sm" data-open-drawer="agent-drawer">+ Выпустить ключ</button></div>';
      } else {
        const rows = state.agents.map((ag) => {
          const allowCnt = Array.isArray(ag.allowed_tools) ? ag.allowed_tools.length : 0;
          const denyCnt = Array.isArray(ag.denied_tools) ? ag.denied_tools.length : 0;
          const scopeStr = allowCnt || denyCnt ? `allow: ${allowCnt}, deny: ${denyCnt}` : 'По политике роли';
          const roleObj = state.roles.find((r) => r.name === ag.role);
          return `
            <tr>
              <td><strong class="cell-wrap">${escapeHtml(ag.name)}</strong>${ag.token_preview ? `<span class="cell-sub cell-mono cell-mono--quiet">${escapeHtml(ag.token_preview)}</span>` : ''}</td>
              <td class="cell-wrap">${escapeHtml(roleObj ? (roleObj.label || ag.role) : ag.role)}</td>
              <td class="tabular">${ag.max_amount_minor !== null && ag.max_amount_minor !== undefined ? escapeHtml(formatRubFromMinor(ag.max_amount_minor)) : 'По роли'}</td>
              <td class="cell-wrap">${escapeHtml(scopeStr)}</td>
              <td class="tabular">${escapeHtml(formatDateTime(ag.created_at))}</td>
              <td class="cell-actions">
                ${ag.from_env ? '<span class="muted-meta">ENV</span>' : `<button type="button" class="btn btn-outline-danger btn-xs" data-revoke-agent="${escapeHtml(ag.id)}">Отозвать</button>`}
              </td>
            </tr>
          `;
        }).join('');
        agentsBox.innerHTML = `
          <div class="table-wrap">
            <table class="data-table data-table--agents">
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

    if (state.activeDrawerId !== 'role-drawer') renderRoleToolPicker();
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
    const count = state.selectedRoleTools.size;
    if ($('role-tool-count')) {
      $('role-tool-count').textContent = count ? `выбрано: ${count}` : 'не ограничен';
    }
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

  const ROLE_LABELS_FALLBACK = { admin: 'Администратор', support: 'Поддержка', analyst: 'Аналитик' };

  function roleLabel(name) {
    if (!name) return '—';
    const r = state.roles.find((x) => x.name === name);
    if (r && r.label) return r.label;
    return ROLE_LABELS_FALLBACK[name] || name;
  }

  function renderSandboxControls() {
    const roleSelect = $('sb-role');
    if (roleSelect && state.roles.length > 0) {
      const prev = roleSelect.value;
      roleSelect.innerHTML = state.roles
        .map((r) => `<option value="${escapeHtml(r.name)}">${escapeHtml(r.label || ROLE_LABELS_FALLBACK[r.name] || r.name)}${r.builtin ? '' : ' · своя'}</option>`)
        .join('');
      if (prev && state.roles.some((r) => r.name === prev)) {
        roleSelect.value = prev;
      } else if (!state.sandboxRoleInitialized && state.roles.some((r) => r.name === 'admin')) {
        roleSelect.value = 'admin';
      }
      state.sandboxRoleInitialized = true;
    }

    const isSearch = state.sandboxMode === 'search';
    document.querySelectorAll('#sandbox-mode-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.sandboxMode === state.sandboxMode;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    if ($('sandbox-search-form')) $('sandbox-search-form').hidden = !isSearch;
    if ($('sandbox-execute-input')) $('sandbox-execute-input').hidden = isSearch;
    if ($('sandbox-role-wrap')) $('sandbox-role-wrap').hidden = isSearch;
    if ($('sandbox-search-cta')) $('sandbox-search-cta').hidden = !isSearch;
    if ($('sandbox-execute-cta')) $('sandbox-execute-cta').hidden = isSearch;
    if ($('sandbox-input-meta')) {
      $('sandbox-input-meta').innerHTML = isSearch
        ? 'Фильтр по каталогу или Python-выражение'
        : 'План в Plan DSL (JSON), обязательно поле <code>return</code>';
    }

    document.querySelectorAll('#sandbox-search-mode .segmented-btn').forEach((btn) => {
      const active = btn.dataset.searchMode === state.sandboxSearchMode;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    if ($('sandbox-filter-fields')) $('sandbox-filter-fields').hidden = state.sandboxSearchMode !== 'filter';
    if ($('sandbox-code-fields')) $('sandbox-code-fields').hidden = state.sandboxSearchMode !== 'code';

    // Result pane: show only the active mode's output (or the empty placeholder).
    const searchOut = $('sandbox-search-output');
    const execOut = $('sandbox-execute-output');
    const hasSearch = searchOut && searchOut.dataset.hasResult === '1';
    const hasExec = execOut && execOut.dataset.hasResult === '1';
    if (searchOut) searchOut.hidden = !(isSearch && hasSearch);
    if (execOut) execOut.hidden = !(!isSearch && hasExec);
    const showEmpty = isSearch ? !hasSearch : !hasExec;
    if ($('sandbox-result-empty')) $('sandbox-result-empty').hidden = !showEmpty;
    if ($('sandbox-result-empty-text')) {
      $('sandbox-result-empty-text').textContent = isSearch
        ? 'Задайте запрос и нажмите «Найти»: здесь появятся подходящие инструменты каталога.'
        : 'Выберите пресет и нажмите «Репетиция (Dry-Run)»: здесь появится вердикт роли, сумма в рублях и статус HITL.';
    }

    document.querySelectorAll('#sandbox-result-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.resultTab === state.sandboxResultTab;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    const showJson = state.sandboxResultTab === 'json';
    ['sandbox-search', 'sandbox-execute'].forEach((prefix) => {
      if ($(`${prefix}-human`)) $(`${prefix}-human`).hidden = showJson;
      if ($(`${prefix}-pre`)) $(`${prefix}-pre`).hidden = !showJson;
    });

    const planTextarea = $('sandbox-plan-input');
    if (planTextarea && state.tools.length > 0 && !planTextarea.value.trim()) {
      planTextarea.value = JSON.stringify(buildAdaptivePlanPreset('refund_hitl'), null, 2);
    }
  }

  function renderWebhooks() {
    if ($('webhook-endpoint-url')) {
      $('webhook-endpoint-url').textContent = `${publicBaseOrigin()}/webhooks/yookassa`;
    }

    document.querySelectorAll('#webhooks-tabs .segmented-btn').forEach((btn) => {
      const active = btn.dataset.webhooksTab === state.webhooksTab;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    if ($('webhooks-rules-container')) $('webhooks-rules-container').hidden = state.webhooksTab !== 'rules';
    if ($('webhooks-deliveries-container')) $('webhooks-deliveries-container').hidden = state.webhooksTab !== 'log';

    const secEl = $('webhook-security-status');
    if (secEl) {
      if (state.authStatus) {
        const cidrOn = Boolean(state.authStatus.webhook_cidr_restricted);
        const hmacOn = Boolean(state.authStatus.webhook_secret_enabled);
        secEl.innerHTML = `
          <span class="sec-item"><span class="status-dot ${cidrOn ? 'status-dot--ok' : 'status-dot--off'}"></span>CIDR ЮKassa: ${cidrOn ? 'включена' : 'не ограничена'}</span>
          <span class="sec-item"><span class="status-dot ${hmacOn ? 'status-dot--ok' : 'status-dot--off'}"></span>Секрет вебхука (<code>WEBHOOK_SECRET</code>): ${hmacOn ? 'настроен' : 'не задан'}</span>
        `;
      } else {
        secEl.innerHTML = '<span class="sec-item"><span class="status-dot status-dot--ok"></span>Проверка источника: CIDR ЮKassa + секрет</span>';
      }
    }

    const rulesBox = $('webhooks-rules-container');
    if (rulesBox) {
      if (state.webhooksRules.length === 0) {
        rulesBox.innerHTML = '<div class="empty-state empty-state--roomy"><p>Правил пока нет. Добавьте правило, чтобы шлюз сам реагировал на события ЮKassa.</p><button type="button" class="btn btn-secondary btn-sm" data-open-drawer="webhook-rule-drawer">+ Новое правило</button></div>';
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
              <thead><tr><th>Событие ЮKassa</th><th>Что запускаем</th><th>Режим</th><th></th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `;
      }
    }

    const delivBox = $('webhooks-deliveries-container');
    if (delivBox) {
      if (state.webhooksEvents.length === 0) {
        delivBox.innerHTML = '<div class="empty-state empty-state--roomy"><p>Уведомлений пока не было. Отправьте тестовое, чтобы увидеть запись в журнале.</p><button type="button" class="btn btn-secondary btn-sm" data-open-drawer="webhook-sim-drawer">Тест уведомления</button></div>';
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
    const h = state.health || {};
    const hashShort = h.spec_hash ? String(h.spec_hash).slice(0, 16) : '—';
    if ($('about-spec-hash')) {
      $('about-spec-hash').textContent = hashShort;
      $('about-spec-hash').title = h.spec_hash || '';
    }
    const mcpCount = Number(h.upstream_mcp_tools ?? 0);
    const restCount = Number(h.openapi_tools ?? 0);
    const overlayCount = Number(h.overlay_tools ?? 0);
    const customCount = Number(h.custom_actions ?? state.actions.length);
    if ($('about-mcp-official')) {
      $('about-mcp-official').textContent = h.upstream_unavailable
        ? 'mcp.yookassa.ru/hackathon · временно недоступен'
        : `mcp.yookassa.ru/hackathon · ${mcpCount} ${pluralRu(mcpCount, ['инструмент', 'инструмента', 'инструментов'])} · подключён`;
    }
    if ($('about-rest-status')) {
      let restText = `${restCount} ${pluralRu(restCount, ['метод', 'метода', 'методов'])}`;
      if (overlayCount > 0) restText += ` (+${overlayCount} через Overlay)`;
      if (h.rest_auth_configured === true) restText += ' · подключён';
      else if (h.rest_auth_configured === false) restText += ' · нужен SecretKey';
      $('about-rest-status').textContent = restText;
    }
    if ($('about-catalog-counts')) {
      $('about-catalog-counts').textContent = `${mcpCount} Official MCP · ${restCount} REST API v3 · ${customCount} ${pluralRu(customCount, ['сценарий', 'сценария', 'сценариев'])}`;
    }
    if ($('about-last-reload')) {
      const parts = [];
      if (h.last_checked_at) parts.push(`проверка ${formatDateTime(h.last_checked_at)}`);
      if (h.last_reload_at) parts.push(`обновлено ${formatDateTime(h.last_reload_at)}`);
      if (h.reload_count !== undefined) parts.push(`перезагрузок: ${formatInt(h.reload_count)}`);
      $('about-last-reload').textContent = parts.length ? `Включено · ${parts.join(' · ')}` : 'Включено';
    }
    if ($('about-mode')) {
      $('about-mode').textContent = state.demoMode ? 'Демо · тестовый магазин, без реальных списаний' : 'Рабочий режим';
    }
  }

  function renderDocsUrls() {
    const mcpUrl = `${publicBaseOrigin()}/mcp`;
    document.querySelectorAll('.docs-mcp-url').forEach((el) => { el.textContent = mcpUrl; });
    const cursor = $('docs-code-cursor');
    if (cursor) cursor.textContent = `{\n  "mcpServers": {\n    "yookassa-yoogate": {\n      "url": "${mcpUrl}"\n    }\n  }\n}`;
    const claude = $('docs-code-claude');
    if (claude) claude.textContent = `{\n  "mcpServers": {\n    "yookassa-yoogate": {\n      "command": "npx",\n      "args": ["-y", "mcp-remote", "${mcpUrl}"]\n    }\n  }\n}`;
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
      title: 'Найти методы оплаты',
      subtitle: 'Агент нашёл нужные операции через search, не загружая в контекст все 45 описаний'
    },
    refund_hitl_preview: {
      title: 'Проверка возврата 2 500 ₽',
      subtitle: 'Репетиция возврата: сумма выше порога, поэтому защита HITL потребует подтверждение оператора'
    },
    payment_54fz_autopay: {
      title: 'Платёж с чеком 54-ФЗ',
      subtitle: 'Проверка платежа 490 ₽ с фискальным чеком и сохранением способа оплаты без реального списания'
    },
    hybrid_batch_audit: {
      title: 'Сводка MCP + REST API',
      subtitle: 'Платежи из Official MCP ЮKassa и настройки магазина из REST API v3 одним планом'
    }
  };

  async function runDemoScenario(scenarioId, triggerBtn = null) {
    if (triggerBtn) triggerBtn.classList.add('is-loading');
    try {
      const resp = await apiFetch('/api/demo/run', {
        method: 'POST',
        body: { scenario: scenarioId }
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

  function openFormDrawer(drawerId) {
    if (!DRAWER_IDS.includes(drawerId)) return;
    if (drawerId === 'policy-drawer') syncPolicyForm();
    if (drawerId === 'role-drawer') renderRoleToolPicker();
    if (drawerId === 'agent-drawer') renderAccess();
    if (drawerId === 'settings-drawer') {
      openSettingsDrawer();
      return;
    }
    openDrawerById(drawerId);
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

  const SANDBOX_OUTCOME_LABELS = {
    executed_read: 'Чтение выполнено',
    planned_mutation: 'Перехвачено репетицией',
    simulated_dependent_read: 'Симуляция',
    skipped_offline_read: 'Чтение пропущено (офлайн)',
    skipped_by_when: 'Пропущено по условию',
    blocked_by_rbac: 'Заблокировано ролью',
    ok: 'Успешно'
  };

  const VERDICT_ICONS = {
    ok: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="5 12.5 10 17 19 7.5" /></svg>',
    blocked: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="8" /><line x1="6.5" y1="17.5" x2="17.5" y2="6.5" /></svg>',
    warn: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4 21 19H3z" /><line x1="12" y1="10" x2="12" y2="14" /><circle cx="12" cy="16.6" r="0.4" fill="currentColor" /></svg>',
    info: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="8" /><line x1="12" y1="11" x2="12" y2="16" /><circle cx="12" cy="8" r="0.4" fill="currentColor" /></svg>'
  };

  function verdictHtml(tone, title, sub) {
    return `
      <div class="verdict verdict--${tone}">
        <span class="verdict-icon" aria-hidden="true">${VERDICT_ICONS[tone] || VERDICT_ICONS.info}</span>
        <div class="verdict-body">
          <div class="verdict-title">${escapeHtml(title)}</div>
          ${sub ? `<div class="verdict-sub">${escapeHtml(sub)}</div>` : ''}
        </div>
      </div>
    `;
  }

  function resultRowsHtml(rows) {
    const items = rows.filter(Boolean).map((r) => `
      <div class="result-row">
        <span class="result-key">${escapeHtml(r.k)}</span>
        <span class="result-val${r.tone ? ` result-val--${r.tone}` : ''}">${r.html ? r.v : escapeHtml(r.v)}</span>
      </div>
    `).join('');
    return items ? `<div class="result-rows">${items}</div>` : '';
  }

  function setSandboxOutput(kind, humanHtml, rawData) {
    const out = $(`sandbox-${kind}-output`);
    if (!out) return;
    out.dataset.hasResult = '1';
    $(`sandbox-${kind}-human`).innerHTML = humanHtml;
    $(`sandbox-${kind}-pre`).textContent = JSON.stringify(rawData ?? null, null, 2);
    renderSandboxControls();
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
    if (!res.ok) {
      setSandboxOutput('search', verdictHtml('blocked', 'Поиск не выполнен', describeHttpError(res, 'Ошибка поиска')), res.data);
      return;
    }
    const result = res.data && res.data.result;
    let html = '';
    if (Array.isArray(result)) {
      const objects = result.filter((t) => t && typeof t === 'object' && t.name);
      html += verdictHtml('ok', `Найдено: ${formatInt(result.length)} ${pluralRu(result.length, ['инструмент', 'инструмента', 'инструментов'])}`,
        state.sandboxSearchMode === 'code' ? 'Результат Python-выражения в изолированной песочнице' : 'Агент получит только эти описания, а не весь каталог');
      if (objects.length) {
        html += `<div class="found-list">${objects.slice(0, 40).map((t) => {
          const m = String(t.method || (t.source === 'upstream_mcp' ? 'MCP' : 'GET')).toUpperCase();
          const path = t.source === 'upstream_mcp' ? 'Official MCP' : (t.path || '');
          return `
            <div class="found-row">
              <span class="method-pill method-pill--${escapeHtml(m.toLowerCase())}">${escapeHtml(m)}</span>
              <div class="found-main">
                <span class="cell-mono cell-wrap">${escapeHtml(t.name)}</span>
                <span class="cell-sub cell-wrap">${escapeHtml(normalizeBrand(t.summary || t.description || path))}</span>
              </div>
            </div>
          `;
        }).join('')}</div>`;
      } else if (result.length) {
        html += `<div class="chip-list">${result.slice(0, 60).map((v) => `<span class="chip">${escapeHtml(typeof v === 'object' ? JSON.stringify(v) : String(v))}</span>`).join('')}</div>`;
      }
    } else {
      html += verdictHtml('ok', 'Выполнено', 'Подробный ответ — на вкладке JSON');
    }
    setSandboxOutput('search', html, res.data);
    refreshDashboard(true);
  }

  function describeRbacBlock(data, roleName) {
    const rbac = (data && data.rbac_decision) || {};
    const effRole = (data && (data.simulated_role || data.effective_role)) || roleName;
    const reason = prettyText(rbac.reason || (data && data.error) || 'Операция запрещена политикой роли');
    const limit = rbac.role_limit_minor;
    const isLimit = /лимит|limit|amount|сумм|превыш/i.test(reason) && limit !== null && limit !== undefined && Number(limit) > 0;
    const title = isLimit
      ? `Превышен лимит роли ${roleLabel(effRole)}: ${formatRubFromMinor(limit)}`
      : `Заблокировано ролью ${roleLabel(effRole)}`;
    return { title, reason, effRole, limit };
  }

  function renderExecuteHuman(res, dryRun, roleName) {
    const data = res.data || {};
    const modeRow = { k: 'Режим', v: dryRun ? 'Репетиция (Dry-Run) — деньги не списываются' : 'Реальное выполнение' };

    // RBAC block: HTTP 403 (Backend v3) or 200 with ok:false (compatible variant).
    if (data.blocked_by_rbac) {
      const b = describeRbacBlock(data, roleName);
      return verdictHtml('blocked', b.title, b.reason) + resultRowsHtml([
        modeRow,
        { k: 'Роль симуляции', v: `${escapeHtml(roleLabel(b.effRole))} <code>${escapeHtml(b.effRole)}</code>`, html: true },
        { k: 'Лимит роли', v: b.limit === null || b.limit === undefined ? 'Без лимита' : (Number(b.limit) === 0 ? 'Только чтение' : formatRubFromMinor(b.limit)) },
        { k: 'Мутации в ЮKassa', v: 'Не выполнялись', tone: 'ok' }
      ]);
    }

    if (!res.ok) {
      const title = res.status === 400 ? 'Запрос отклонён' : 'Не удалось выполнить план';
      return verdictHtml('blocked', title, prettyText(describeHttpError(res, 'Ошибка выполнения')));
    }
    if (data.ok === false || data.error) {
      return verdictHtml('blocked', 'План завершился с ошибкой', prettyText(data.error || 'Ошибка выполнения плана'));
    }

    const rbac = data.rbac_decision;
    const simRole = data.simulated_role || data.effective_role || null;
    let html = '';

    if (data.status === 'approval_required') {
      html += verdictHtml('warn', 'Отправлено на подтверждение HITL', 'Мутации не выполнены: заявка ждёт решения оператора в разделе «Подтверждения HITL».');
      html += resultRowsHtml([
        modeRow,
        { k: 'ID заявки', v: `<code>${escapeHtml(data.approval_id || '—')}</code>`, html: true },
        Array.isArray(data.risky_steps) && data.risky_steps.length ? { k: 'Рискованных шагов', v: formatInt(data.risky_steps.length), tone: 'warn' } : null
      ]);
      html += '<div class="result-actions"><a href="#approvals" class="text-link" data-nav="approvals">Открыть очередь подтверждений →</a></div>';
      return html;
    }

    if (data.dry_run && data.summary) {
      const s = data.summary;
      const amount = Number(s.total_amount_minor || 0);
      const needsHitl = Boolean(s.would_require_approval);
      if (rbac && rbac.allowed !== false) {
        const lim = rbac.role_limit_minor;
        html += verdictHtml('ok', `Разрешено ролью ${roleLabel(simRole || roleName)}`,
          lim === null || lim === undefined ? 'Лимит суммы для роли не задан' : `Лимит роли: ${Number(lim) === 0 ? 'только чтение' : formatRubFromMinor(lim)}`);
      } else if (simRole) {
        html += verdictHtml('info', `Права проверены для роли ${roleLabel(simRole)}`, '');
      } else {
        html += verdictHtml('info', 'Репетиция выполнена', 'Сервер применил роль из токена или демо-режима');
      }
      html += resultRowsHtml([
        modeRow,
        simRole ? { k: 'Роль симуляции', v: `${escapeHtml(roleLabel(simRole))} <code>${escapeHtml(simRole)}</code>`, html: true } : null,
        { k: 'Финансовый эффект', v: amount > 0 ? formatRubFromMinor(amount) : '0 ₽ (только чтение)', tone: amount > 0 ? '' : 'ok' },
        { k: 'Чтений / мутаций', v: `${formatInt(s.read_calls_executed || 0)} / ${formatInt(s.mutations_planned || 0)}` },
        {
          k: 'Защита HITL',
          v: needsHitl
            ? `Потребуется одобрение оператора${state.policy.enabled ? ` (порог от ${formatRubFromMinor(state.policy.amount_threshold)})` : ''}`
            : (state.policy.enabled ? 'Одобрение не требуется' : 'HITL выключен в политике'),
          tone: needsHitl ? 'warn' : 'ok'
        }
      ]);
      const risks = [];
      (data.planned_mutations || []).forEach((m) => (m.risk_reasons || []).forEach((r) => risks.push(prettyText(r))));
      if (risks.length) {
        html += `<div class="risk-box"><strong>Флаги риска</strong>${[...new Set(risks)].map((r) => `<span>• ${escapeHtml(r)}</span>`).join('')}</div>`;
      }
      const trace = Array.isArray(data.step_trace) ? data.step_trace : [];
      if (trace.length) {
        html += `<div class="trace-list">${trace.map((step, i) => `
          <div class="trace-row">
            <span class="trace-num">${i + 1}</span>
            <span class="trace-tool">${escapeHtml(step.tool || step.id || 'step')}</span>
            <span class="trace-detail">${escapeHtml(prettyText(step.detail || step.path || (step.tool && step.id !== step.tool ? `шаг ${step.id}` : '')))}</span>
            <span class="trace-outcome">${escapeHtml(SANDBOX_OUTCOME_LABELS[step.action || step.status] || step.action || step.status || 'OK')}</span>
          </div>
        `).join('')}</div>`;
      }
      return html;
    }

    html += verdictHtml('ok', 'План успешно выполнен', dryRun ? '' : 'Операции отправлены в ЮKassa');
    html += resultRowsHtml([modeRow]);
    return html;
  }

  async function runSandboxExecute(dryRun) {
    let plan;
    try {
      plan = JSON.parse($('sandbox-plan-input').value);
    } catch {
      setSandboxOutput('execute', verdictHtml('blocked', 'Некорректный JSON в плане', 'Проверьте запятые и кавычки в редакторе слева.'), null);
      return;
    }

    const role = $('sb-role') ? $('sb-role').value : '';
    const extraHeaders = role ? { 'X-Agent-Role': role } : {};
    const body = { plan, dry_run: dryRun, account_id: state.accountId };
    // Only dry-runs send simulate_role. The header also supports legacy local role restrictions.
    if (dryRun && role) body.simulate_role = role;
    const res = await apiFetch('/api/execute', {
      method: 'POST',
      headers: extraHeaders,
      body
    });

    setSandboxOutput('execute', renderExecuteHuman(res, dryRun, role), res.data);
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

      // Docs anchors (TOC, help drawer): scroll within the docs page without touching the hash route.
      const docAnchor = target.closest('[data-doc-anchor]');
      if (docAnchor) {
        e.preventDefault();
        await goToDocAnchor(docAnchor.dataset.docAnchor);
        return;
      }

      // Slide-over form drawers
      const drawerOpener = target.closest('[data-open-drawer]');
      if (drawerOpener) {
        e.preventDefault();
        openFormDrawer(drawerOpener.dataset.openDrawer);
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
          await copyText($('home-mcp-url').value, actionBtn);
        } else if (act === 'copy-connect-config') {
          await copyText($('connect-config-code').textContent, actionBtn);
        } else if (act === 'test-mcp-connection') {
          await testMcpConnection();
        } else if (act === 'copy-webhook-url') {
          await copyText($('webhook-endpoint-url').textContent.trim(), actionBtn);
        } else if (act === 'copy-issued-token') {
          await copyText($('token-reveal-value').value, actionBtn);
        } else if (act === 'sandbox-refund-preset') {
          state.sandboxMode = 'execute';
          $('sandbox-plan-input').value = JSON.stringify(buildAdaptivePlanPreset('refund_hitl'), null, 2);
          await switchView('sandbox');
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
            ['sandbox-search', 'sandbox-execute'].forEach((prefix) => {
              const output = $(`${prefix}-output`);
              if (!output) return;
              delete output.dataset.hasResult;
              output.hidden = true;
              $(`${prefix}-human`).replaceChildren();
              $(`${prefix}-pre`).replaceChildren();
            });
            ['sandbox-search-output', 'sandbox-execute-output'].forEach((id) => {
              if ($(id)) delete $(id).dataset.hasResult;
            });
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
        await copyText(promptBtn.dataset.copyPrompt, promptBtn);
        return;
      }

      // Copy code blocks (docs)
      const copyFromBtn = target.closest('[data-copy-from]');
      if (copyFromBtn) {
        const src = $(copyFromBtn.dataset.copyFrom);
        if (src) await copyText(src.value !== undefined && src.tagName !== 'PRE' ? src.value : src.textContent, copyFromBtn);
        return;
      }

      // Segmented tabs: scenarios / access / webhooks / sandbox
      const scenTab = target.closest('[data-scenarios-filter]');
      if (scenTab) {
        state.scenariosFilter = scenTab.dataset.scenariosFilter;
        renderScenarios();
        return;
      }
      const accessTab = target.closest('[data-access-tab]');
      if (accessTab) {
        state.accessTab = accessTab.dataset.accessTab;
        renderAccess();
        return;
      }
      const whTab = target.closest('[data-webhooks-tab]');
      if (whTab) {
        state.webhooksTab = whTab.dataset.webhooksTab;
        renderWebhooks();
        return;
      }
      const sbModeBtn = target.closest('[data-sandbox-mode]');
      if (sbModeBtn) {
        state.sandboxMode = sbModeBtn.dataset.sandboxMode;
        renderSandboxControls();
        return;
      }
      const resultTab = target.closest('[data-result-tab]');
      if (resultTab) {
        state.sandboxResultTab = resultTab.dataset.resultTab;
        renderSandboxControls();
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
          state.sandboxMode = 'execute';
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
        const errEl = $(`${id.replace(/-rub$/, '')}-error`) || $(`${id}-error`);
        if (errEl) errEl.hidden = true;
      });
    });

    $('scenarios-search-input')?.addEventListener('input', (e) => {
      state.scenariosQuery = e.target.value;
      renderScenarios();
    });

    window.addEventListener('scroll', updateDocsToc, { passive: true });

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
      const count = state.selectedRoleTools.size;
      if ($('role-tool-count')) $('role-tool-count').textContent = count ? `выбрано: ${count}` : 'не ограничен';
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
        closeDrawers();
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
          state.scenariosFilter = 'installed';
          closeDrawers();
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
      if (!$('agent-name').value.trim()) {
        $('agent-name').focus();
        showToast('Укажите имя агента', 'error');
        return;
      }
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
        $('agent-max-rub').value = '';
        state.accessTab = 'agents';
        closeDrawers();
        showToast('Ключ агента выпущен', 'ok');
        await refreshDashboard();
      } else {
        showToast((res.data && res.data.error) || 'Требуется ключ администратора', 'error');
      }
    });

    $('create-role-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!$('role-name').value.trim() || !$('role-label').value.trim()) {
        ($('role-name').value.trim() ? $('role-label') : $('role-name')).focus();
        showToast('Укажите системное имя и название роли', 'error');
        return;
      }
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
        $('role-max-rub').value = '';
        state.accessTab = 'roles';
        closeDrawers();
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
          state.webhooksTab = 'rules';
          closeDrawers();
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
        const executions = Array.isArray(res.data && res.data.executions) ? res.data.executions : [];
        const failures = executions.filter((entry) => entry.status === 'error').length;
        if (failures) {
          showToast(`Симуляция: ошибок в правилах — ${failures} из ${matched}`, 'error');
        } else {
          showToast(matched > 0
            ? `Симуляция: ${matched} ${pluralRu(matched, ['правило', 'правила', 'правил'])} выполнено в режиме dry_run`
            : 'Симуляция: подходящих правил нет', 'ok');
        }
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
    document.querySelectorAll('.btn-copy').forEach(prepareCopyButton);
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
