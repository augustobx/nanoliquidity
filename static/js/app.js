/* SPA Principal NanoLiquidity V1.3.2 — Visual NanoLabs Theme 2 */
(function () {
  "use strict";

  const PALETTES = [
    { id: "orange", name: "Sunset Orange", color: "#FF6600" },
    { id: "blue", name: "Orion Blue", color: "#2563EB" },
    { id: "emerald", name: "Emerald Racing", color: "#059669" },
    { id: "purple", name: "Purple Nebula", color: "#7C3AED" },
    { id: "crimson", name: "Crimson Sport", color: "#DC2626" },
    { id: "amber", name: "Cyber Gold", color: "#D97706" },
    { id: "slate", name: "Titanium Stealth", color: "#475569" },
  ];

  const MODALITY_LABELS = {
    GOLD_LIQUIDITY_TREND: "V1 · Gold Liquidity Trend",
    GOLD_LIQUIDITY_FREE: "V2 · Gold Liquidity Free",
    NASDAQ_OPENING_RANGE: "V3 · NASDAQ Opening Range",
    XAUUSD_SMC_REVERSAL: "SMC · XAUUSD Reversal (ICT 2022)",
    XAUUSD_SMC_CONTINUATION: "SMC · XAUUSD Continuation (BOS+OB+FVG)",
    NAS100_SMC_REVERSAL: "SMC · NAS100 Reversal (ICT 2022)",
    NAS100_SMC_CONTINUATION: "SMC · NAS100 Continuation (BOS+OB+FVG)",
  };

  const state = {
    auth: { authenticated: false, needs_setup: false, username: "", csrf_token: "" },
    screen: "overview",
    sidebarCollapsed: localStorage.getItem("nl-sidebar-plegado") === "1",
    theme: localStorage.getItem("nl-theme") || "light",
    palette: localStorage.getItem("nl-palette") || "orange",
    live: null,
    wsConnected: false,
    ws: null,
    chartParams: { symbol: "XAUUSD", timeframe: "M5", modality: "XAUUSD_SMC_REVERSAL", trade_id: "" },
    chartOverlays: {
      levels: true, m15Swings: true, eqZones: true, consumedLevels: false,
      sessions: true, orb: true, pivots: true, setups: true,
      smcStructure: true, smcFvg: true, smcOb: true, smcPremiumDiscount: true, smcOrders: true
    },
    chartData: null,
    historyParams: { preset: "today", from: "", to: "", symbol: "", modality: "", direction: "", session_name: "", result_filter: "" },
    historyData: null,
    compPreset: "all",
    compData: null,
    configData: null,
    auditParams: { category: "", level: "", q: "" },
    auditData: null,
    exportPeriod: { preset: "all", from: "", to: "" },
    btCoverage: null,
    btRuns: [],
    btSelectedRunId: "",
    btReport: null,
    btFunnel: null,
    btFunnelFilter: { symbol: "", modality: "", direction: "", session: "", setup_type: "", rejection_code: "", include_warmup: false },
    btSetupInspect: null,
    btSetupChart: null,
    btSetupChartTf: "M1",
    btTradeChart: null,
    btTradeChartTf: "M5",
    btPollTimer: null,
    chartPollTimer: null,
    btForm: {
      period_preset: "max_high_fidelity",
      from_date: "",
      to_date: "",
      warmup_days: 14,
      v1: false,
      v2: false,
      v3: false,
      smc_xau_rev: true,
      smc_xau_cont: true,
      smc_nas_rev: true,
      smc_nas_cont: true,
      initial_capital_usd: 10000,
      risk_per_trade_usd: 25,
      daily_budget_usd: 100,
      daily_target_usd: 100,
      min_rr: 2.0,
      latency_ms: 0,
      extra_slippage_ticks: 0,
      use_ticks_if_available: true,
      apply_news_filter: true,
      note: "Corrida SMC/ICT",
    },
    modal: null,
    loginError: "",
  };

  function applyThemeAndPalette() {
    const html = document.documentElement;
    html.setAttribute("data-theme", state.theme);
    if (state.theme === "dark") html.classList.add("dark");
    else html.classList.remove("dark");
    html.setAttribute("data-palette", state.palette);
    document.cookie = "nl-theme=" + state.theme + ";path=/;SameSite=Strict";
    document.cookie = "nl-palette=" + state.palette + ";path=/;SameSite=Strict";
  }

  function toast(msg, kind) {
    const host = document.getElementById("nl-toasts");
    if (!host) return;
    const div = document.createElement("div");
    div.className = "ot-toast ot-toast--" + (kind || "info");
    div.textContent = msg;
    host.appendChild(div);
    setTimeout(() => div.remove(), 4500);
  }

  async function api(url, opts) {
    const o = Object.assign({ credentials: "same-origin", headers: {} }, opts || {});
    if (o.method && o.method.toUpperCase() !== "GET") {
      o.headers["Content-Type"] = "application/json";
      if (state.auth.csrf_token) o.headers["X-NL-CSRF"] = state.auth.csrf_token;
    }
    const resp = await fetch(url, o);
    if (resp.status === 401) {
      state.auth.authenticated = false;
      state.loginError = "Sesión expirada o cerrada. Ingrese nuevamente para continuar.";
      disconnectWS();
      render();
      throw new Error("Sesión expirada");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || data.error || ("Error HTTP " + resp.status));
    return data;
  }

  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtUsd(v) {
    if (v == null || !isFinite(v)) return "—";
    const n = Number(v);
    return (n < 0 ? "-USD " : "USD ") + Math.abs(n).toFixed(2);
  }

  function fmtDur(sec) {
    if (sec == null || !isFinite(sec)) return "—";
    const s = Math.max(0, Math.floor(Number(sec)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return h + "h " + m + "m";
    if (m > 0) return m + "m " + r + "s";
    return r + "s";
  }

  function fmtTsArg(sec) {
    if (!sec) return "—";
    return new Date(Number(sec) * 1000).toLocaleString("es-AR", {
      timeZone: "America/Argentina/Buenos_Aires",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
  }

  function fmtIsoArg(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString("es-AR", {
        timeZone: "America/Argentina/Buenos_Aires",
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
    } catch (e) {
      return iso;
    }
  }

  function chip(text, tone) {
    return '<span class="bh-chip bh-chip--' + (tone || "neutral") + '">' + esc(text) + "</span>";
  }

  function connectWS() {
    disconnectWS();
    if (!state.auth.authenticated) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(proto + "//" + location.host + "/ws/live");
    state.ws = ws;
    ws.onopen = () => {
      state.wsConnected = true;
      updateLiveDom();
    };
    ws.onmessage = (ev) => {
      try {
        state.live = JSON.parse(ev.data);
        updateLiveDom();
      } catch (e) {}
    };
    ws.onclose = () => {
      state.wsConnected = false;
      if (state.auth.authenticated) {
        setTimeout(() => {
          if (state.auth.authenticated && (!state.ws || state.ws.readyState === WebSocket.CLOSED)) connectWS();
        }, 3000);
      }
    };
  }

  function disconnectWS() {
    if (state.ws) {
      try { state.ws.close(); } catch (e) {}
      state.ws = null;
    }
    state.wsConnected = false;
  }

  function updateLiveDom() {
    if (state.screen === "overview" || state.screen === "live" || state.screen === "positions") {
      const slot = document.getElementById("nl-screen-root");
      if (slot) slot.innerHTML = renderActiveScreen();
      bindScreenHandlers();
    }
    const hdr = document.getElementById("nl-header-status");
    if (hdr) hdr.innerHTML = renderHeaderStatusPills();
    const btns = document.getElementById("nl-pause-btn");
    if (btns && state.live) {
      const paused = state.live.engine.pause_new_entries || state.live.engine.operational_mode === "PAUSED";
      btns.textContent = paused ? "Reanudar entradas" : "Pausar entradas";
      btns.className = "bh-btn bh-btn-small " + (paused ? "bh-btn-primary" : "bh-btn-warning");
    }
  }

  async function bootstrap() {
    applyThemeAndPalette();
    try {
      const st = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) => r.json());
      state.auth = st;
      if (st.authenticated) {
        state.live = await api("/api/overview");
        connectWS();
      }
    } catch (e) {}
    render();
  }

  function render() {
    const app = document.getElementById("app");
    if (!app) return;
    if (!state.auth.authenticated) {
      app.innerHTML = renderLoginScreen();
      bindLoginHandlers();
      if (window.initNanoLabsLoginScene) window.initNanoLabsLoginScene();
      return;
    }
    app.innerHTML = renderShell();
    bindShellHandlers();
    loadScreenDataIfNeeded();
  }

  function renderLoginScreen() {
    const isSetup = state.auth.needs_setup;
    return `
      <div class="nl-login-root">
        <div class="nl-login-nebula"></div>
        <canvas id="nl-login-canvas"></canvas>
        <div class="nl-login-brand-col">
          <div class="nl-login-area">
            <span class="nl-login-area-dot"></span>
            <span>NanoLiquidity V1.3.2 · Trading Algorítmico Cuantitativo</span>
          </div>
          <div id="nl-login-hero" class="nl-login-hero">
            <h1 class="nl-login-title">NanoLiquidity</h1>
            <p class="nl-login-subtitle">
              Ejecución algorítmica determinista basada en liquidez, estructura de mercado y control estricto de riesgo en MetaTrader 5 (Pepperstone DEMO).
            </p>
          </div>
          <div class="nl-login-footer">
            <div class="nl-powered-pill">
              <img src="/static/nanolabs/logo-nanolabs.svg" width="18" height="18" alt="NanoLabs" />
              <span>Powered by NanoLabs</span>
            </div>
            <div class="nl-login-foot-sub">NanoLabs · Quantitative Execution Cloud · Acceso Local Protegido</div>
          </div>
        </div>
        <div class="nl-login-card-wrap">
          <form id="nl-login-form" class="nl-login-card">
            <div class="nl-login-card-head">
              <div class="nl-login-mark-box">
                <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M3 3v18h18"/><path d="M7 14l4-4 4 3 5-6"/>
                </svg>
              </div>
              <div>
                <h2>${isSetup ? "Configurar Acceso Local" : "NanoLiquidity V1.3.2"}</h2>
                <p class="desc">${isSetup ? "Defina su usuario y contraseña de operador local para proteger el panel." : "Panel de Control Financiero y Auditoría · Tema Claro"}</p>
              </div>
            </div>
            ${state.loginError ? `<div class="bh-alert bh-alert--danger" style="margin-bottom:14px">${esc(state.loginError)}</div>` : ""}
            <div class="nl-field">
              <label for="nl-user">Usuario operador</label>
              <div class="nl-input-wrap">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="8" r="4"/><path d="M4 20c1.5-4 14.5-4 16 0"/></svg>
                <input id="nl-user" type="text" required autocomplete="username" placeholder="operador" value="${isSetup ? "operador" : ""}" />
              </div>
            </div>
            <div class="nl-field">
              <label for="nl-pass">Contraseña local ${isSetup ? "(mín. 8 caracteres)" : ""}</label>
              <div class="nl-input-wrap">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
                <input id="nl-pass" type="password" required autocomplete="${isSetup ? "new-password" : "current-password"}" placeholder="••••••••" />
              </div>
            </div>
            <button type="submit" class="bhi-brillo">${isSetup ? "Crear credencial e ingresar" : "Ingresar al panel"}</button>
            <div class="nl-login-secure">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
              <span>Conexión local exclusiva en 127.0.0.1 · Sesión protegida con CSRF.</span>
            </div>
          </form>
        </div>
      </div>
    `;
  }

  function bindLoginHandlers() {
    const form = document.getElementById("nl-login-form");
    if (!form) return;
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      state.loginError = "";
      const username = document.getElementById("nl-user").value.trim();
      const password = document.getElementById("nl-pass").value;
      const endpoint = state.auth.needs_setup ? "/api/auth/setup" : "/api/auth/login";
      try {
        const res = await fetch(endpoint, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username, password }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "No se pudo iniciar sesión");
        state.auth = { authenticated: true, needs_setup: false, username: data.username, csrf_token: data.csrf_token };
        state.live = await api("/api/overview");
        connectWS();
        render();
      } catch (err) {
        state.loginError = err.message;
        render();
      }
    });
  }

  function renderHeaderStatusPills() {
    const lv = state.live;
    if (!lv) return chip("Cargando...", "neutral");
    const eng = lv.engine;
    const engChip = eng.alive
      ? (eng.status === "PAUSADO" ? chip("Motor: PAUSADO", "warning") : eng.status === "BLOQUEADO" ? chip("Motor: BLOQUEADO", "danger") : chip("Motor: ACTIVO", "success"))
      : chip("Motor: DETENIDO", "danger");
    const modeTone = eng.operational_mode === "DEMO_ORDERS" ? "success" : eng.operational_mode === "PAUSED" ? "warning" : "info";
    const modeChip = chip("Modo: " + eng.operational_mode, modeTone);
    const mt5Chip = eng.account_key ? chip("MT5: " + eng.account_key, "info") : chip("MT5: Sin enlace", "danger");
    const newsOk = lv.news && lv.news.health && lv.news.health.status === "OK";
    const newsChip = lv.news && lv.news.blocked ? chip("Noticias: BLOQUEADO", "warning") : newsOk ? chip("Calendario: OK", "success") : chip("Calendario: " + (lv.news?.health?.status || "N/D"), "danger");
    return [engChip, modeChip, mt5Chip, newsChip].join(" ");
  }

  function renderShell() {
    const lv = state.live;
    const paused = lv && (lv.engine.pause_new_entries || lv.engine.operational_mode === "PAUSED");
    const navItems = [
      { id: "overview", label: "Inicio", icon: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>' },
      { id: "live", label: "Operativa en vivo", icon: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/>' },
      { id: "charts", label: "Gráficos", icon: '<path d="M3 3v18h18"/><path d="M7 15l4-5 4 3 5-7"/>' },
      { id: "positions", label: "Posiciones abiertas", icon: '<path d="M4 7h16M4 12h16M4 17h10"/>' },
      { id: "history", label: "Historial", icon: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/>' },
      { id: "comparisons", label: "Comparativas", icon: '<path d="M18 20V10M12 20V4M6 20v-6"/>' },
      { id: "backtest", label: "Backtesting", icon: '<polygon points="5 3 19 12 5 21 5 3"/>' },
      { id: "settings", label: "Configuración", icon: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>' },
      { id: "audit", label: "Auditoría y logs", icon: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h8"/>' },
      { id: "exports", label: "Exportaciones", icon: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>' },
    ];

    return `
      <div class="bh-shell">
        <header class="bh-header">
          <a href="#inicio" class="bh-logo" data-nav="overview">
            <div class="bh-logo-tile">
              <div class="ot-mark">
                <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
                  <path d="M3 3v18h18"/><path d="M7 14l4-4 4 3 5-6"/>
                </svg>
              </div>
            </div>
            <div class="bh-brand-text">
              <span class="bh-brand-name">NanoLiquidity V1.3.2</span>
              <span class="bh-brand-sub">Pepperstone DEMO · XAUUSD &amp; NAS100</span>
            </div>
          </a>
          <div id="nl-header-status" class="bh-header-center">${renderHeaderStatusPills()}</div>
          <div class="bh-header-actions">
            <button id="nl-pause-btn" class="bh-btn bh-btn-small ${paused ? "bh-btn-primary" : "bh-btn-warning"}">${paused ? "Reanudar entradas" : "Pausar entradas"}</button>
            <button id="nl-close-all-btn" class="bh-btn bh-btn-small bh-btn-danger">Cerrar todas (NL)</button>
            <div class="nl-palette-wrap">
              <button id="nl-palette-btn" class="bh-btn bh-btn-small bh-btn-secondary" title="Paleta corporativa">Paleta</button>
              <div id="nl-palette-menu" class="nl-palette-menu hidden">
                ${PALETTES.map((p) => `<button class="nl-palette-opt" data-palette="${p.id}"><span class="nl-palette-dot" style="background:${p.color}"></span><span>${p.name}</span></button>`).join("")}
              </div>
            </div>
            <button id="nl-theme-btn" class="bh-btn bh-btn-small bh-btn-secondary" title="Tema claro / oscuro">${state.theme === "dark" ? "Tema Claro" : "Tema Oscuro"}</button>
            <button id="nl-logout-btn" class="bh-btn bh-btn-small bh-btn-secondary">Salir (${esc(state.auth.username)})</button>
          </div>
        </header>
        <div class="bh-body">
          <aside class="bh-sidebar ${state.sidebarCollapsed ? "bh-sidebar--collapsed" : ""}">
            ${navItems
              .map(
                (it) => `
              <button class="bh-sidebar__item ${state.screen === it.id ? "active" : ""}" data-nav="${it.id}" title="${it.label}">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">${it.icon}</svg>
                <span class="bh-sidebar__label">${it.label}</span>
              </button>`
              )
              .join("")}
            <div class="bh-sidebar__toggle">
              <button id="nl-collapse-btn" class="bh-sidebar__item" title="Plegar o expandir barra">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 18l-6-6 6-6"/></svg>
                <span class="bh-sidebar__label">${state.sidebarCollapsed ? "Expandir" : "Plegar menú"}</span>
              </button>
            </div>
          </aside>
          <main class="bh-main">
            <div id="nl-screen-root">${renderActiveScreen()}</div>
          </main>
        </div>
      </div>
      ${renderModal()}
    `;
  }

  function renderActiveScreen() {
    switch (state.screen) {
      case "overview": return renderOverview();
      case "live": return renderLive();
      case "charts": return renderCharts();
      case "positions": return renderPositions();
      case "history": return renderHistory();
      case "comparisons": return renderComparisons();
      case "backtest": return renderBacktesting();
      case "settings": return renderSettings();
      case "audit": return renderAudit();
      case "exports": return renderExports();
      default: return renderOverview();
    }
  }

  function renderOverview() {
    const lv = state.live;
    if (!lv) return '<div class="nl-card">Cargando estado en vivo...</div>';
    const eng = lv.engine;
    const sum = lv.nanoliquidity_summary;
    const feeds = lv.feeds || {};
    const mods = lv.modalities || {};

    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div>
            <h1>Centro de Operaciones — Inicio</h1>
            <p>Hora Argentina: <span class="mono">${esc(lv.server_time_arg)}</span> · WebSocket: ${state.wsConnected ? chip("En vivo", "success") : chip("Reconectando", "warning")}</p>
          </div>
        </div>
        ${!eng.alive ? `<div class="bh-alert bh-alert--danger"><strong>Motor detenido o sin latido reciente.</strong> Un motor detenido nunca opera ni se muestra como activo. Último latido: ${esc(fmtIsoArg(eng.heartbeat_utc))}</div>` : ""}
        ${eng.lock_reason ? `<div class="bh-alert bh-alert--danger"><strong>Bloqueo de seguridad activo:</strong> ${esc(eng.lock_reason)}</div>` : ""}
        ${lv.news && lv.news.blocked ? `<div class="bh-alert bh-alert--warning"><strong>Bloqueo por noticias / calendario:</strong> ${esc(lv.news.reason)}</div>` : ""}

        <div class="nl-kpi-grid">
          <div class="nl-kpi">
            <div class="nl-kpi-label">Equity Global de la Cuenta</div>
            <div class="nl-kpi-value mono">${fmtUsd(eng.equity)}</div>
            <div class="nl-kpi-sub">Balance: ${fmtUsd(eng.balance)} · Margen libre: ${fmtUsd(eng.free_margin)}</div>
          </div>
          <div class="nl-kpi">
            <div class="nl-kpi-label">Resultado Diario (Solo NanoLiquidity)</div>
            <div class="nl-kpi-value mono ${sum.daily_realized_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(sum.daily_realized_usd)}</div>
            <div class="nl-kpi-sub">Flotante NL: ${fmtUsd(sum.daily_floating_usd)} · Meta estadística: ${fmtUsd(sum.daily_target_usd)}</div>
          </div>
          <div class="nl-kpi">
            <div class="nl-kpi-label">Resultado Acumulado (NanoLiquidity)</div>
            <div class="nl-kpi-value mono ${sum.cumulative_realized_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(sum.cumulative_realized_usd)}</div>
            <div class="nl-kpi-sub">Excluye otros bots y operaciones manuales</div>
          </div>
          <div class="nl-kpi">
            <div class="nl-kpi-label">Presupuesto de Riesgo Disponible</div>
            <div class="nl-kpi-value mono">${fmtUsd(sum.budget_remaining_usd)}</div>
            <div class="nl-kpi-sub">Usado: ${fmtUsd(sum.budget_used_usd)} / ${fmtUsd(sum.budget_daily_usd)} · Expo. abierta: ${fmtUsd(sum.open_exposure_usd)} (Oro corr.: ${fmtUsd(sum.correlated_gold_exposure_usd)})</div>
          </div>
        </div>

        <div class="nl-grid-3">
          ${["GOLD_LIQUIDITY_TREND", "GOLD_LIQUIDITY_FREE", "NASDAQ_OPENING_RANGE"]
            .map((id) => {
              const m = mods[id] || { state: "SIN_DATOS", symbol: id.includes("NASDAQ") ? "NAS100" : "XAUUSD", enabled: true, narrative: "Esperando ciclo del motor." };
              return `
                <div class="nl-card">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                    <h3 style="margin:0">${esc(MODALITY_LABELS[id])}</h3>
                    ${m.enabled ? chip(m.state, m.state === "POSITION_OPEN" ? "success" : m.state.includes("BLOCKED") || m.state === "DATA_UNAVAILABLE" ? "danger" : "brand") : chip("DESHABILITADA", "neutral")}
                  </div>
                  <div class="nl-narrative-box">${esc(m.narrative || "Sin actividad registrada.")}</div>
                </div>`;
            })
            .join("")}
        </div>

        <div class="nl-grid-2">
          <div class="nl-card">
            <h3>Estado del Feed por Instrumento</h3>
            <div class="overflow-x-auto custom-scrollbar">
              <table class="nl-table">
                <thead><tr><th>Instrumento</th><th>Estado</th><th>Bid / Ask</th><th>Spread (ticks)</th><th>Detalle</th></tr></thead>
                <tbody>
                  ${["XAUUSD", "NAS100"]
                    .map((sym) => {
                      const f = feeds[sym];
                      if (!f) return `<tr><td><strong>${sym}</strong></td><td>${chip("SIN DATOS", "danger")}</td><td>—</td><td>—</td><td>Esperando motor</td></tr>`;
                      return `<tr>
                        <td><strong>${sym}</strong></td>
                        <td>${f.feed_ok ? chip("OK", "success") : chip("BLOQUEADO", "danger")}</td>
                        <td class="mono">${f.bid != null ? f.bid + " / " + f.ask : "—"}</td>
                        <td class="mono">${f.spread_ticks != null ? f.spread_ticks : "—"}</td>
                        <td>${esc(f.reason)}</td>
                      </tr>`;
                    })
                    .join("")}
                </tbody>
              </table>
            </div>
          </div>

          <div class="nl-card">
            <h3>Calendario Económico USD (Alto Impacto)</h3>
            <p style="margin:0 0 10px;font-size:12.5px;color:var(--text-subtle)">
              Fuente: <strong>${esc(lv.news?.health?.source || "N/D")}</strong> · Estado: ${chip(lv.news?.health?.status || "N/D", lv.news?.health?.status === "OK" ? "success" : "danger")} · Última sync: ${esc(fmtIsoArg(lv.news?.health?.last_success_utc))}
            </p>
            <div class="overflow-x-auto custom-scrollbar">
              <table class="nl-table">
                <thead><tr><th>Evento</th><th>Hora ARG</th><th>Impacto</th><th>Previsión</th></tr></thead>
                <tbody>
                  ${(lv.news?.upcoming || []).length
                    ? lv.news.upcoming.slice(0, 6).map((ev) => `<tr><td><strong>${esc(ev.title)}</strong></td><td class="mono">${esc(ev.time_arg)}</td><td>${chip(ev.impact, "danger")}</td><td class="mono">${esc(ev.forecast || "—")}</td></tr>`).join("")
                    : `<tr><td colspan="4">No hay eventos USD de alto impacto en la ventana próxima registrada.</td></tr>`}
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <div class="nl-card">
          <h3>Posiciones Abiertas de NanoLiquidity (${(lv.open_positions || []).length} / 3 máx.)</h3>
          ${renderOpenPositionsTable(lv.open_positions || [], false)}
        </div>
      </div>
    `;
  }

  function renderLive() {
    const lv = state.live;
    if (!lv) return '<div class="nl-card">Cargando operativa en vivo...</div>';
    const mods = lv.modalities || {};
    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div>
            <h1>Operativa en Vivo</h1>
            <p>Seguimiento determinista de estados, niveles relevantes y narrativa comprensible por modalidad.</p>
          </div>
        </div>
        <div class="nl-grid-3">
          ${Object.keys(MODALITY_LABELS)
            .filter((id) => id in mods || id.startsWith("GOLD_") || id.startsWith("NASDAQ_") || id.includes("_SMC_"))
            .map((id) => {
              const m = mods[id] || {};
              const setup = m.current_setup;
              const lvls = m.relevant_levels || [];
              const pendOrd = m.pending_limit_order;
              const openPos = m.open_position;
              const chk = m.checklist || [];
              const stTone = m.state === "POSITION_OPEN" ? "success" : (m.state === "PENDING_LIMIT_EMITTED" ? "warning" : "brand");
              return `
                <div class="nl-card">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                    <h3 style="margin:0;font-size:15px;">${esc(MODALITY_LABELS[id])}</h3>
                    ${chip(m.state || "ESPERANDO", stTone)}
                  </div>
                  <div class="nl-narrative-box">${esc(m.narrative || "Esperando evaluación del motor.")}</div>
                  <dl class="nl-kv">
                    <div class="nl-kv-item"><dt>Instrumento</dt><dd>${esc(m.symbol || "—")}</dd></div>
                    <div class="nl-kv-item"><dt>Presupuesto Disp.</dt><dd class="mono">${fmtUsd(m.budget_remaining_usd)}</dd></div>
                    ${m.h4_context ? `<div class="nl-kv-item"><dt>Estructura H4</dt><dd>${esc(m.h4_context.bias)}</dd></div>` : ""}
                    ${m.h1_context ? `<div class="nl-kv-item"><dt>Estructura H1</dt><dd>${esc(m.h1_context.bias)}</dd></div>` : ""}
                    ${m.m15_context ? `<div class="nl-kv-item"><dt>Contexto M15</dt><dd>${esc(m.m15_context.bias)}</dd></div>` : ""}
                    ${m.dealing_range ? `<div class="nl-kv-item"><dt>Dealing Range Eq 50%</dt><dd class="mono">${m.dealing_range.equilibrium} (${m.dealing_range.direction_context})</dd></div>` : ""}
                    ${m.opening_range ? `<div class="nl-kv-item"><dt>Opening Range NY</dt><dd class="mono">${m.opening_range.or_low != null ? m.opening_range.or_low + " - " + m.opening_range.or_high : m.opening_range.status}</dd></div>` : ""}
                  </dl>
                  ${pendOrd ? `<div style="margin-top:10px;padding:8px 10px;background:var(--bg-warning-subtlest);border:1px solid #F59E0B;border-radius:8px;font-size:12px;">
                    <strong>ORDEN PENDIENTE (NO EJECUTADA AÚN):</strong> #${pendOrd.order_ticket} · ${esc(pendOrd.direction)} LIMIT @ <span class="mono">${pendOrd.requested_price}</span> · SL <span class="mono">${pendOrd.sl_price}</span> · TP <span class="mono">${pendOrd.tp_price}</span>
                  </div>` : ""}
                  ${openPos ? `<div style="margin-top:10px;padding:8px 10px;background:var(--bg-success-subtlest);border:1px solid #10B981;border-radius:8px;font-size:12px;">
                    <strong>POSICIÓN EJECUTADA:</strong> #${openPos.position_id} · ${esc(openPos.direction)} @ <span class="mono">${openPos.entry_price}</span> · SL <span class="mono">${openPos.sl_current}</span> · TP <span class="mono">${openPos.tp_current}</span>
                  </div>` : ""}
                  ${chk.length ? `<ul style="margin:10px 0 0;padding-left:18px;font-size:12px;color:var(--text-default);">
                    ${chk.map((c) => `<li><strong>${c.ok ? "✓" : "○"} ${esc(c.step)}:</strong> ${esc(c.detail)}</li>`).join("")}
                  </ul>` : ""}
                  ${
                    setup
                      ? `<div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border-subtle);font-size:12.5px;">
                          <strong>Setup actual:</strong> <span class="mono">${esc(setup.setup_id)}</span> (${esc(setup.direction)}) · ${chip(setup.setup_type === "LIQUIDITY_REJECTION" ? ("Rechazo" + (setup.wick_ratio != null ? " " + Math.round(Number(setup.wick_ratio) * 100) + "%" : "")) : (setup.setup_type || "BARRIDO"), "info")}<br/>
                          ${setup.swept_level ? "Nivel origen: <strong>" + esc(setup.swept_level) + "</strong> · Extremo: <span class='mono'>" + setup.sweep_extreme + "</span><br/>" : ""}
                          ${setup.breakout_level ? "Nivel ruptura ORB: <span class='mono'>" + setup.breakout_level + "</span><br/>" : ""}
                          ${setup.mss_level ? "Nivel confirmación M1: <span class='mono'>" + setup.mss_level + "</span><br/>" : ""}
                          ${setup.time_remaining_sec != null ? "Tiempo restante de etapa: <strong>" + fmtDur(setup.time_remaining_sec) + "</strong>" : ""}
                        </div>`
                      : ""
                  }
                  <div style="margin-top:12px;">
                    <div style="font-size:12px;font-weight:600;color:var(--text-subtle);margin-bottom:6px;">Niveles disponibles (${lvls.length})</div>
                    <div style="display:flex;flex-wrap:wrap;gap:6px;">
                      ${lvls.slice(0, 6).map((l) => chip((l.merged_labels || [l.level_type]).join("/") + ": " + l.price, l.direction_side === "HIGH" ? "danger" : "info")).join("") || '<span style="font-size:12px;color:var(--text-muted)">Sin niveles disponibles</span>'}
                    </div>
                  </div>
                </div>
              `;
            })
            .join("")}
        </div>
      </div>
    `;
  }

  function renderCharts() {
    const p = state.chartParams;
    const ov = state.chartOverlays;
    const cd = state.chartData;
    const trades = cd ? cd.trades || [] : [];
    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div>
            <h1>Gráficos Interactivos</h1>
            <p>Velas reales MT5 con niveles de liquidez, sesiones, Opening Range, pivotes y reconstrucción exacta de operaciones sin niveles futuros.</p>
          </div>
          <div class="nl-toolbar">
            <select id="ch-symbol" class="nl-select">
              <option value="XAUUSD" ${p.symbol === "XAUUSD" ? "selected" : ""}>XAUUSD</option>
              <option value="NAS100" ${p.symbol === "NAS100" ? "selected" : ""}>NAS100</option>
            </select>
            <select id="ch-tf" class="nl-select">
              ${["M1", "M5", "M15", "H1", "H4"].map((tf) => `<option value="${tf}" ${p.timeframe === tf ? "selected" : ""}>${tf}</option>`).join("")}
            </select>
            <select id="ch-mod" class="nl-select">
              ${Object.entries(MODALITY_LABELS).map(([k, lbl]) => `<option value="${k}" ${p.modality === k ? "selected" : ""}>${lbl}</option>`).join("")}
            </select>
            <select id="ch-trade" class="nl-select">
              <option value="">Tiempo real (sin replay)</option>
              ${trades.map((t) => `<option value="${t.position_id}" ${String(p.trade_id) === String(t.position_id) ? "selected" : ""}>Replay #${t.position_id} (${t.direction} ${fmtUsd(t.net_pnl)})</option>`).join("")}
            </select>
            <button id="ch-reload" class="bh-btn bh-btn-primary bh-btn-small">Actualizar</button>
          </div>
        </div>
        <div class="nl-card" style="padding:14px 18px;">
          <div class="nl-toolbar" style="margin-bottom:12px;flex-wrap:wrap;">
            <label><input type="checkbox" class="ch-ov" data-ov="levels" ${ov.levels ? "checked" : ""}/> PDH/PDL y Sesiones</label>
            <label><input type="checkbox" class="ch-ov" data-ov="m15Swings" ${ov.m15Swings ? "checked" : ""}/> Swings M15 (2+2)</label>
            <label><input type="checkbox" class="ch-ov" data-ov="eqZones" ${ov.eqZones ? "checked" : ""}/> Zonas EQH/EQL</label>
            <label><input type="checkbox" class="ch-ov" data-ov="consumedLevels" ${ov.consumedLevels ? "checked" : ""}/> Niveles consumidos/exp.</label>
            <label><input type="checkbox" class="ch-ov" data-ov="sessions" ${ov.sessions ? "checked" : ""}/> Rangos en formación</label>
            <label><input type="checkbox" class="ch-ov" data-ov="orb" ${ov.orb ? "checked" : ""}/> Opening Range NAS100</label>
            <label><input type="checkbox" class="ch-ov" data-ov="pivots" ${ov.pivots ? "checked" : ""}/> Pivotes 2+2</label>
            <label><input type="checkbox" class="ch-ov" data-ov="setups" ${ov.setups ? "checked" : ""}/> Barridos / Rechazos / ORB</label>
            <label><input type="checkbox" class="ch-ov" data-ov="smcStructure" ${ov.smcStructure ? "checked" : ""}/> Estructura SMC (BOS/CHoCH/MSS/HH-LL)</label>
            <label><input type="checkbox" class="ch-ov" data-ov="smcFvg" ${ov.smcFvg ? "checked" : ""}/> FVG SMC</label>
            <label><input type="checkbox" class="ch-ov" data-ov="smcOb" ${ov.smcOb ? "checked" : ""}/> Order Blocks SMC</label>
            <label><input type="checkbox" class="ch-ov" data-ov="smcPremiumDiscount" ${ov.smcPremiumDiscount ? "checked" : ""}/> Premium / Discount / OTE</label>
            <label><input type="checkbox" class="ch-ov" data-ov="smcOrders" ${ov.smcOrders ? "checked" : ""}/> Órdenes Limit SMC</label>
          </div>
          ${cd && cd.market_status_message ? `<div class="bh-alert ${cd.market_closed ? "bh-alert--warning" : "bh-alert--info"}" style="margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;"><span><strong>${cd.market_closed ? "Mercado cerrado" : "En tiempo real"} (${esc(cd.data_source || "MT5")}):</strong> ${esc(cd.market_status_message)}</span><span class="mono" style="font-size:12px;">Última vela: ${esc(cd.last_bar_arg || "—")} · ${(cd.bars || []).length} velas</span></div>` : ""}
          <div id="nl-main-chart" class="nl-chart-box"></div>
        </div>
      </div>
    `;
  }

  function renderOpenPositionsTable(rows, allowClose) {
    if (!rows.length) return '<p style="margin:0;color:var(--text-subtle);font-size:13px;">No hay posiciones abiertas de NanoLiquidity en este momento.</p>';
    return `
      <div class="overflow-x-auto custom-scrollbar">
        <table class="nl-table min-w-1000">
          <thead>
            <tr>
              <th>Ticket</th><th>Modalidad</th><th>Símbolo</th><th>Dir</th><th>Vol</th>
              <th>Entrada</th><th>SL / TP</th><th>Flotante</th><th>Riesgo / RR</th>
              <th>MFE / MAE</th><th>Duración</th><th>Motivo entrada</th>
              ${allowClose ? "<th>Acción</th>" : ""}
            </tr>
          </thead>
          <tbody>
            ${rows
              .map(
                (p) => `
              <tr>
                <td class="mono">#${p.position_id}</td>
                <td>${esc(MODALITY_LABELS[p.modality] || p.modality)}</td>
                <td><strong>${esc(p.symbol)}</strong></td>
                <td>${chip(p.direction, p.direction === "BUY" ? "success" : "danger")}</td>
                <td class="mono">${p.volume}</td>
                <td class="mono">${p.entry_price}<br/><small style="color:var(--text-muted)">${esc(p.open_time_arg || fmtTsArg(p.open_time_utc))}</small></td>
                <td class="mono">SL ${p.sl_current}<br/>TP ${p.tp_current}</td>
                <td class="mono ${p.net_pnl >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(p.net_pnl)}</td>
                <td class="mono">${fmtUsd(p.risk_usd)}<br/>${Number(p.fill_rr).toFixed(2)}R</td>
                <td class="mono">${fmtUsd(p.mfe_usd)} / ${fmtUsd(p.mae_usd)}<br/><small>${esc(p.excursion_quality)}</small></td>
                <td class="mono">${fmtDur(p.duration_live_seconds)}</td>
                <td style="max-width:220px;font-size:12px;">${esc(p.entry_reason)}</td>
                ${allowClose ? `<td><button class="bh-btn bh-btn-danger bh-btn-small nl-close-one" data-pid="${p.position_id}">Cerrar</button></td>` : ""}
              </tr>`
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  function renderPositions() {
    const lv = state.live;
    const rows = lv ? lv.open_positions || [] : [];
    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div>
            <h1>Posiciones Abiertas</h1>
            <p>Exclusivo NanoLiquidity (Magic 26120101–26120103). Cierre manual con confirmación explícita.</p>
          </div>
        </div>
        <div class="nl-card">${renderOpenPositionsTable(rows, true)}</div>
      </div>
    `;
  }

  function renderHistory() {
    const hp = state.historyParams;
    const hd = state.historyData;
    const s = hd ? hd.summary : null;
    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div>
            <h1>Historial y Rendimiento</h1>
            <p>Contabilidad exclusiva NanoLiquidity (corte diario 00:00 America/Argentina/Buenos_Aires).</p>
          </div>
        </div>
        <div class="nl-card">
          <div class="nl-toolbar">
            <select id="hs-preset" class="nl-select">
              <option value="today" ${hp.preset === "today" ? "selected" : ""}>Hoy</option>
              <option value="yesterday" ${hp.preset === "yesterday" ? "selected" : ""}>Ayer</option>
              <option value="7d" ${hp.preset === "7d" ? "selected" : ""}>Últimos 7 días</option>
              <option value="30d" ${hp.preset === "30d" ? "selected" : ""}>Últimos 30 días</option>
              <option value="month" ${hp.preset === "month" ? "selected" : ""}>Mes actual</option>
              <option value="all" ${hp.preset === "all" ? "selected" : ""}>Desde el inicio</option>
              <option value="custom" ${hp.preset === "custom" ? "selected" : ""}>Rango personalizado</option>
            </select>
            ${hp.preset === "custom" ? `<input id="hs-from" type="date" class="nl-input" value="${esc(hp.from)}"/><input id="hs-to" type="date" class="nl-input" value="${esc(hp.to)}"/>` : ""}
            <select id="hs-sym" class="nl-select"><option value="">Todos los símbolos</option><option value="XAUUSD" ${hp.symbol === "XAUUSD" ? "selected" : ""}>XAUUSD</option><option value="NAS100" ${hp.symbol === "NAS100" ? "selected" : ""}>NAS100</option></select>
            <select id="hs-mod" class="nl-select"><option value="">Todas las modalidades</option>${Object.entries(MODALITY_LABELS).map(([k, l]) => `<option value="${k}" ${hp.modality === k ? "selected" : ""}>${l}</option>`).join("")}</select>
            <select id="hs-dir" class="nl-select"><option value="">BUY y SELL</option><option value="BUY" ${hp.direction === "BUY" ? "selected" : ""}>BUY</option><option value="SELL" ${hp.direction === "SELL" ? "selected" : ""}>SELL</option></select>
            <select id="hs-res" class="nl-select"><option value="">Todos los resultados</option><option value="WIN" ${hp.result_filter === "WIN" ? "selected" : ""}>Ganadoras</option><option value="LOSS" ${hp.result_filter === "LOSS" ? "selected" : ""}>Perdedoras</option></select>
            <button id="hs-apply" class="bh-btn bh-btn-primary bh-btn-small">Consultar</button>
          </div>
        </div>
        ${
          s
            ? `
          <div class="nl-kpi-grid">
            <div class="nl-kpi"><div class="nl-kpi-label">Neto Posiciones Cerradas</div><div class="nl-kpi-value mono ${s.net_positions_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(s.net_positions_usd)}</div><div class="nl-kpi-sub">Flujo de caja período (deals): ${fmtUsd(s.net_cashflow_period_usd)}</div></div>
            <div class="nl-kpi"><div class="nl-kpi-label">Ganancia / Pérdida Bruta</div><div class="nl-kpi-value mono">${fmtUsd(s.gross_profit_usd)} / -${fmtUsd(s.gross_loss_usd)}</div><div class="nl-kpi-sub">Costos (comisión/swap/fee): ${fmtUsd(s.costs_usd)}</div></div>
            <div class="nl-kpi"><div class="nl-kpi-label">Cerradas (TP / SL / Otros)</div><div class="nl-kpi-value mono">${s.closed_count}</div><div class="nl-kpi-sub">TP: ${s.tp_count} · SL: ${s.sl_count} · Sem: ${s.weekly_close_count} · Man: ${s.manual_close_count} · Corr: ${s.corrective_count}</div></div>
            <div class="nl-kpi"><div class="nl-kpi-label">Win Rate / Profit Factor</div><div class="nl-kpi-value mono">${s.win_rate_pct != null ? s.win_rate_pct + "%" : "N/D"} · ${s.profit_factor != null ? s.profit_factor : "N/D"}</div><div class="nl-kpi-sub">Expectativa: ${s.expectancy_usd != null ? fmtUsd(s.expectancy_usd) : "N/D"} · RR ef.: ${s.effective_rr != null ? s.effective_rr + "R" : "N/D"}</div></div>
            <div class="nl-kpi"><div class="nl-kpi-label">R Acumuladas / Drawdown Máx.</div><div class="nl-kpi-value mono">${s.cumulative_r}R / ${fmtUsd(s.max_drawdown_usd)}</div><div class="nl-kpi-sub">Duración prom.: ${fmtDur(s.avg_duration_seconds)} · Prom G/P: ${s.avg_win_usd != null ? fmtUsd(s.avg_win_usd) : "N/D"} / ${s.avg_loss_usd != null ? fmtUsd(s.avg_loss_usd) : "N/D"}</div></div>
          </div>
          <div class="nl-card"><h3>Curva de Resultado Acumulado</h3><div id="nl-equity-curve" class="nl-curve-box"></div></div>
          <div class="nl-card">
            <h3>Resultado por Jornada (ARG)</h3>
            <div class="overflow-x-auto custom-scrollbar">
              <table class="nl-table">
                <thead><tr><th>Fecha ARG</th><th>Cerradas</th><th>Resultado Posiciones</th><th>Flujo Caja Período</th></tr></thead>
                <tbody>${(hd.daily || []).map((d) => `<tr><td class="mono">${d.date}</td><td class="mono">${d.closed_count}</td><td class="mono ${d.positions_net_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(d.positions_net_usd)}</td><td class="mono">${fmtUsd(d.cashflow_net_usd)}</td></tr>`).join("") || '<tr><td colspan="4">Sin datos en el período</td></tr>'}</tbody>
              </table>
            </div>
          </div>
          <div class="nl-card">
            <h3>Operaciones Cerradas (${hd.positions.length})</h3>
            <div class="overflow-x-auto custom-scrollbar">
              <table class="nl-table min-w-1000">
                <thead><tr><th>ID</th><th>Modalidad</th><th>Símbolo</th><th>Dir</th><th>Entrada</th><th>Cierre</th><th>Vol</th><th>Riesgo / RR</th><th>Neto</th><th>Motivo Cierre</th><th>MFE / MAE</th></tr></thead>
                <tbody>${hd.positions.map((p) => `<tr><td class="mono">#${p.position_id}</td><td>${esc(MODALITY_LABELS[p.modality] || p.modality)}</td><td>${esc(p.symbol)}</td><td>${chip(p.direction, p.direction === "BUY" ? "success" : "danger")}</td><td class="mono">${p.entry_price}<br/><small>${fmtTsArg(p.open_time_utc)}</small></td><td class="mono">${p.exit_price || "—"}<br/><small>${fmtTsArg(p.close_time_utc)}</small></td><td class="mono">${p.volume}</td><td class="mono">${fmtUsd(p.risk_usd)} / ${Number(p.fill_rr).toFixed(2)}R</td><td class="mono ${p.net_pnl >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(p.net_pnl)}</td><td>${chip(p.close_reason, p.close_reason === "TP" ? "success" : p.close_reason === "SL" ? "danger" : "warning")}</td><td class="mono">${fmtUsd(p.mfe_usd)} / ${fmtUsd(p.mae_usd)}</td></tr>`).join("") || '<tr><td colspan="11">Sin operaciones cerradas en este período.</td></tr>'}</tbody>
              </table>
            </div>
          </div>`
            : '<div class="nl-card">Cargando historial...</div>'
        }
      </div>
    `;
  }

  function renderComparisons() {
    const cd = state.compData;
    const renderTable = (rows, labelCol) => `
      <div class="overflow-x-auto custom-scrollbar">
        <table class="nl-table">
          <thead><tr><th>${labelCol}</th><th>Muestra (n)</th><th>Win Rate</th><th>Profit Factor</th><th>Neto USD</th><th>R Acum.</th></tr></thead>
          <tbody>${(rows || []).map((r) => `<tr><td><strong>${esc(r.key || MODALITY_LABELS[r.modality] || r.modality)}</strong></td><td class="mono">${r.closed_count}</td><td class="mono">${r.win_rate_pct != null ? r.win_rate_pct + "%" : "N/D"}</td><td class="mono">${r.profit_factor != null ? r.profit_factor : "N/D"}</td><td class="mono ${r.net_positions_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(r.net_positions_usd)}</td><td class="mono">${r.cumulative_r}R</td></tr>`).join("") || '<tr><td colspan="6">Sin muestra</td></tr>'}</tbody>
        </table>
      </div>`;

    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div><h1>Comparativas Experimentales y Analíticas</h1><p>Señales detectadas vs operaciones realmente ejecutadas, con tamaño de muestra visible.</p></div>
          <div class="nl-toolbar">
            <select id="cp-preset" class="nl-select">
              <option value="all" ${state.compPreset === "all" ? "selected" : ""}>Desde el inicio</option>
              <option value="today" ${state.compPreset === "today" ? "selected" : ""}>Hoy</option>
              <option value="7d" ${state.compPreset === "7d" ? "selected" : ""}>Últimos 7 días</option>
              <option value="30d" ${state.compPreset === "30d" ? "selected" : ""}>Últimos 30 días</option>
            </select>
            <button id="cp-reload" class="bh-btn bh-btn-primary bh-btn-small">Actualizar</button>
          </div>
        </div>
        ${
          cd
            ? `
          <div class="nl-card">
            <h3>Por Modalidad (Señales vs Operaciones Reales)</h3>
            <div class="overflow-x-auto custom-scrollbar">
              <table class="nl-table min-w-900">
                <thead><tr><th>Modalidad</th><th>Señales Detectadas</th><th>Señales Aceptadas</th><th>Rechazadas</th><th>Operaciones Cerradas (n)</th><th>Win Rate</th><th>Profit Factor</th><th>Neto USD</th><th>R Acum.</th></tr></thead>
                <tbody>${cd.by_modality.map((m) => `<tr><td><strong>${esc(MODALITY_LABELS[m.modality] || m.modality)}</strong></td><td class="mono">${m.signals_detected}</td><td class="mono">${m.signals_accepted}</td><td class="mono">${m.signals_rejected}</td><td class="mono">${m.closed_count}</td><td class="mono">${m.win_rate_pct != null ? m.win_rate_pct + "%" : "N/D"}</td><td class="mono">${m.profit_factor != null ? m.profit_factor : "N/D"}</td><td class="mono ${m.net_positions_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(m.net_positions_usd)}</td><td class="mono">${m.cumulative_r}R</td></tr>`).join("")}</tbody>
              </table>
            </div>
          </div>
          <div class="nl-card">
            <h3>Comparativa V1 vs V2 (Señales Comunes y Filtro H1)</h3>
            <div class="nl-kpi-grid">
              <div class="nl-kpi"><div class="nl-kpi-label">Señales Comunes V1 / V2</div><div class="nl-kpi-value mono">${cd.v1_v2_common_signals.common_count}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Aceptadas en V1 / V2</div><div class="nl-kpi-value mono">${cd.v1_v2_common_signals.v1_accepted_common} / ${cd.v1_v2_common_signals.v2_accepted_common}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Rechazadas Solo por Sesgo H1</div><div class="nl-kpi-value mono">${cd.v1_v2_common_signals.rejected_only_by_h1_count}</div></div>
            </div>
          </div>
          <div class="nl-grid-2">
            <div class="nl-card"><h3>BUY vs SELL</h3>${renderTable(cd.by_direction, "Dirección")}</div>
            <div class="nl-card"><h3>Por Sesión</h3>${renderTable(cd.by_session, "Sesión")}</div>
            <div class="nl-card"><h3>Por Día de Semana</h3>${renderTable(cd.by_weekday, "Día")}</div>
            <div class="nl-card"><h3>Por Nivel de Liquidez</h3>${renderTable(cd.by_liquidity_level, "Nivel")}</div>
          </div>`
            : '<div class="nl-card">Cargando comparativas...</div>'
        }
      </div>
    `;
  }

  function renderSettings() {
    const cd = state.configData;
    if (!cd) return '<div class="nl-card">Cargando configuración...</div>';
    const c = cd.config;
    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div>
            <h1>Configuración y Control</h1>
            <p>Validación en backend y guardado atómico. Los cambios no modifican SL, TP ni riesgo de posiciones abiertas.</p>
          </div>
        </div>
        <form id="cfg-form" class="nl-card">
          <h3>Modalidades Operativas</h3>
          <div class="nl-toolbar" style="margin-bottom:18px;flex-wrap:wrap;">
            ${Object.entries(MODALITY_LABELS).filter(([k]) => Boolean(c.modalities[k])).map(([k, l]) => `<label><input type="checkbox" id="cfg-mod-${k}" ${c.modalities[k].enabled ? "checked" : ""}/> ${l} (Magic ${c.modalities[k].magic})</label>`).join("")}
          </div>
          <h3>Gestión de Riesgo</h3>
          <div class="nl-form-grid" style="margin-bottom:18px;">
            <div class="nl-form-group"><label>Riesgo por operación (USD)</label><input id="cfg-risk-trade" type="number" step="0.5" class="nl-input" value="${c.risk.max_risk_per_trade_usd}"/></div>
            <div class="nl-form-group"><label>Presupuesto diario global (USD)</label><input id="cfg-risk-daily" type="number" step="1" class="nl-input" value="${c.risk.daily_loss_budget_usd}"/></div>
            <div class="nl-form-group"><label>Exposición simultánea máx. (USD)</label><input id="cfg-risk-exp" type="number" step="1" class="nl-input" value="${c.risk.max_simultaneous_exposure_usd}"/></div>
            <div class="nl-form-group"><label>Objetivo promedio diario (USD)</label><input id="cfg-risk-target" type="number" step="1" class="nl-input" value="${c.risk.daily_target_usd}"/></div>
          </div>
          <h3>Noticias, Cierre Semanal y Ejecución</h3>
          <div class="nl-form-grid" style="margin-bottom:18px;">
            <div class="nl-form-group"><label>Bloqueo antes noticia (min >=15)</label><input id="cfg-news-before" type="number" class="nl-input" value="${c.news.block_before_minutes}"/></div>
            <div class="nl-form-group"><label>Bloqueo después noticia (min >=15)</label><input id="cfg-news-after" type="number" class="nl-input" value="${c.news.block_after_minutes}"/></div>
            <div class="nl-form-group"><label>Bloqueo entradas antes cierre sem. (min)</label><input id="cfg-wc-block" type="number" class="nl-input" value="${c.weekly_close.block_entries_before_minutes}"/></div>
            <div class="nl-form-group"><label>Cierre obligatorio antes cierre sem. (min)</label><input id="cfg-wc-force" type="number" class="nl-input" value="${c.weekly_close.force_close_before_minutes}"/></div>
            <div class="nl-form-group"><label>Comisión RT XAUUSD (USD/lot)</label><input id="cfg-comm-xau" type="number" step="0.01" class="nl-input" value="${c.execution.commission_round_trip_per_lot.XAUUSD}"/></div>
            <div class="nl-form-group"><label>Comisión RT NAS100 (USD/lot)</label><input id="cfg-comm-nas" type="number" step="0.01" class="nl-input" value="${c.execution.commission_round_trip_per_lot.NAS100}"/></div>
            <div class="nl-form-group"><label>Reserva slippage XAUUSD (ticks)</label><input id="cfg-slip-xau" type="number" class="nl-input" value="${c.execution.slippage_buffer_ticks.XAUUSD}"/></div>
            <div class="nl-form-group"><label>Reserva slippage NAS100 (ticks)</label><input id="cfg-slip-nas" type="number" class="nl-input" value="${c.execution.slippage_buffer_ticks.NAS100}"/></div>
            <div class="nl-form-group"><label>Tolerancia retesteo (ticks)</label><input id="cfg-ret-tol" type="number" class="nl-input" value="${c.execution.retest_tolerance_ticks}"/></div>
            <div class="nl-form-group"><label>Máx. edad cotización (seg)</label><input id="cfg-quote-age" type="number" step="0.5" class="nl-input" value="${c.execution.max_quote_age_seconds}"/></div>
          </div>
          <button type="submit" class="bh-btn bh-btn-primary">Guardar configuración atómicamente</button>
        </form>
        <div class="nl-card">
          <h3>Historial de Cambios de Configuración</h3>
          <div class="overflow-x-auto custom-scrollbar">
            <table class="nl-table">
              <thead><tr><th>Fecha ARG</th><th>Actor</th><th>Nota</th></tr></thead>
              <tbody>${(cd.history || []).map((h) => `<tr><td class="mono">${fmtIsoArg(h.ts_utc)}</td><td>${esc(h.actor)}</td><td>${esc(h.note)}</td></tr>`).join("") || '<tr><td colspan="3">Sin modificaciones registradas</td></tr>'}</tbody>
            </table>
          </div>
        </div>
      </div>
    `;
  }

  function renderAudit() {
    const ap = state.auditParams;
    const ad = state.auditData;
    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div><h1>Auditoría y Logs</h1><p>Registro determinista de señales, confirmaciones, invalidaciones, errores MT5, reconciliaciones y cambios.</p></div>
          <div class="nl-toolbar">
            <select id="au-level" class="nl-select"><option value="">Todos los niveles</option><option value="INFO" ${ap.level === "INFO" ? "selected" : ""}>INFO</option><option value="WARN" ${ap.level === "WARN" ? "selected" : ""}>WARN</option><option value="ERROR" ${ap.level === "ERROR" ? "selected" : ""}>ERROR</option><option value="CRITICAL" ${ap.level === "CRITICAL" ? "selected" : ""}>CRITICAL</option></select>
            <input id="au-q" type="text" class="nl-input" placeholder="Buscar texto..." value="${esc(ap.q)}"/>
            <button id="au-filter" class="bh-btn bh-btn-primary bh-btn-small">Filtrar</button>
          </div>
        </div>
        <div class="nl-card">
          <div class="overflow-x-auto custom-scrollbar">
            <table class="nl-table min-w-900">
              <thead><tr><th>Fecha ARG</th><th>Nivel</th><th>Categoría</th><th>Modalidad</th><th>Símbolo</th><th>Mensaje</th></tr></thead>
              <tbody>
                ${(ad?.events || []).map((ev) => `<tr><td class="mono">${fmtIsoArg(ev.ts_utc)}</td><td>${chip(ev.level, ev.level === "CRITICAL" || ev.level === "ERROR" ? "danger" : ev.level === "WARN" ? "warning" : "info")}</td><td class="mono">${esc(ev.category)}</td><td>${esc(ev.modality || "—")}</td><td>${esc(ev.symbol || "—")}</td><td>${esc(ev.message)}</td></tr>`).join("") || '<tr><td colspan="6">Sin eventos registrados</td></tr>'}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    `;
  }

  function renderExports() {
    const ep = state.exportPeriod;
    const qs = "preset=" + encodeURIComponent(ep.preset) + "&from=" + encodeURIComponent(ep.from) + "&to=" + encodeURIComponent(ep.to);
    const items = [
      { kind: "trades.csv", title: "Historial de Operaciones (CSV)", desc: "Posiciones cerradas con entrada, salida, costos, MFE/MAE y motivo." },
      { kind: "deals.csv", title: "Deals MT5 (CSV)", desc: "Ejecuciones individuales de entrada/salida y comisiones." },
      { kind: "signals.csv", title: "Señales Evaluadas (CSV)", desc: "Señales aceptadas y descartadas con motivo exacto." },
      { kind: "setups.json", title: "Setups y Transiciones (JSON)", desc: "Máquina de estados completa y reconstrucción retrospectiva." },
      { kind: "stats.json", title: "Estadísticas y Comparativas (JSON)", desc: "Métricas matemáticas completas por modalidad, sesión y horario." },
      { kind: "config.json", title: "Configuración y Versiones (JSON)", desc: "Parámetros activos e historial de modificaciones." },
      { kind: "audit.json", title: "Informe de Auditoría (JSON)", desc: "Estado del motor, salud de noticias, intentos de ejecución y logs." },
      { kind: "diagnostic.zip", title: "Paquete Completo de Diagnóstico (ZIP)", desc: "Evidencia integral reproducible sin contraseñas, tokens ni credenciales." },
    ];
    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div><h1>Exportaciones y Diagnóstico</h1><p>Descargue evidencia auditable por período sin exponer credenciales.</p></div>
          <div class="nl-toolbar">
            <select id="ex-preset" class="nl-select">
              <option value="all" ${ep.preset === "all" ? "selected" : ""}>Desde el inicio</option>
              <option value="today" ${ep.preset === "today" ? "selected" : ""}>Hoy</option>
              <option value="yesterday" ${ep.preset === "yesterday" ? "selected" : ""}>Ayer</option>
              <option value="7d" ${ep.preset === "7d" ? "selected" : ""}>Últimos 7 días</option>
              <option value="30d" ${ep.preset === "30d" ? "selected" : ""}>Últimos 30 días</option>
            </select>
          </div>
        </div>
        <div class="nl-grid-3">
          ${items.map((it) => `<div class="nl-card"><h3>${it.title}</h3><p style="font-size:13px;color:var(--text-subtle);margin:0 0 14px">${it.desc}</p><a class="bh-btn bh-btn-primary bh-btn-small" style="text-decoration:none" href="/api/export/${it.kind}?${qs}">Descargar ${it.kind}</a></div>`).join("")}
        </div>
      </div>
    `;
  }

  function renderBacktesting() {
    const covWrap = state.btCoverage;
    const cov = covWrap?.coverage;
    const dl = covWrap?.download_state;
    const f = state.btForm;
    const runs = state.btRuns || [];
    const rep = state.btReport;
    const sum = rep?.summary || {};
    const jhf = cov?.joint_high_fidelity_period || {};
    const jm1 = cov?.joint_m1_bar_period || {};

    return `
      <div class="nl-page">
        <div class="nl-page-head">
          <div>
            <h1>Backtesting con Motor Único</h1>
            <p>Simulación histórica cronológica ejecutando exactamente <strong>NanoLiquidityEngine</strong> sobre Broker Virtual y datos Parquet aislados.</p>
          </div>
          <div class="nl-toolbar">
            <button id="bt-refresh-all" class="bh-btn bh-btn-secondary bh-btn-small">Actualizar estado</button>
          </div>
        </div>

        <div class="nl-card">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:12px;">
            <div>
              <h3>Almacén Histórico, Cobertura Nominal y Verificabilidad Efectiva</h3>
              <p style="font-size:13px;color:var(--text-subtle);">
                Alta fidelidad conjunta (nominal): ${jhf.available ? `<strong>${esc(jhf.start_iso)} → ${esc(jhf.end_iso)} (${jhf.days} días)</strong> ${chip(jhf.effectively_verifiable ? "Continua Verificada" : "Nominal con Discontinuidades", jhf.effectively_verifiable ? "success" : "warning")}` : chip(esc(jhf.reason || "Sin descarga aún"), "warning")}
                &nbsp;|&nbsp; M1 conjunto: ${jm1.available ? `<strong>${esc(jm1.start_iso)} → ${esc(jm1.end_iso)} (${jm1.days} días)</strong> ${chip(jm1.effectively_verifiable ? "Continua Verificada" : "Nominal con Huecos", jm1.effectively_verifiable ? "success" : "warning")}` : chip(esc(jm1.reason || "Sin descarga aún"), "neutral")}
              </p>
              ${jhf.available && !jhf.effectively_verifiable ? `<p style="font-size:12px;color:var(--warning);margin-top:4px;">${esc(jhf.reason)}</p>` : ""}
            </div>
            <div class="nl-toolbar">
              <button id="bt-dl-start" class="bh-btn bh-btn-primary bh-btn-small" ${dl?.running ? "disabled" : ""}>${dl?.running ? "Descargando..." : "Descargar / Actualizar historial MT5"}</button>
              ${dl?.running ? `<button id="bt-dl-cancel" class="bh-btn bh-btn-danger bh-btn-small">Cancelar descarga</button>` : ""}
            </div>
          </div>
          ${dl && (dl.running || dl.error || dl.stage !== "INACTIVO") ? `<div class="bh-alert ${dl.error ? "bh-alert--danger" : "bh-alert--info"}" style="margin-bottom:12px;">Estado descarga: <strong>${esc(dl.stage)}</strong> ${dl.detail ? "· " + esc(dl.detail) : ""} ${dl.error ? "· Error: " + esc(dl.error) : ""}</div>` : ""}
          <div class="overflow-x-auto custom-scrollbar">
            <table class="nl-table min-w-800">
              <thead><tr><th>Activo</th><th>Tipo</th><th>Desde (ART)</th><th>Hasta (ART)</th><th>Filas</th><th>Huecos</th><th>Estado</th><th>Detalle</th></tr></thead>
              <tbody>
                ${(cov?.items || []).map((it) => `<tr><td><strong>${esc(it.asset)}</strong></td><td>${esc(it.kind)}</td><td class="mono">${esc(it.earliest_arg)}</td><td class="mono">${esc(it.latest_arg)}</td><td class="mono">${it.total_rows}</td><td class="mono">${it.gap_count}</td><td>${chip(it.status, it.status === "OK" ? "success" : it.status === "CON_HUECOS" ? "warning" : "danger")}</td><td>${esc(it.notes)}</td></tr>`).join("") || '<tr><td colspan="8">Ejecute "Descargar / Actualizar historial MT5" para poblar el almacén Parquet.</td></tr>'}
              </tbody>
            </table>
          </div>
        </div>

        <form id="bt-launch-form" class="nl-card">
          <h3>Lanzar Nuevo Backtest</h3>
          <div class="nl-form-grid" style="margin-bottom:14px;">
            <div class="nl-form-group">
              <label>Período</label>
              <select id="bt-preset" class="nl-select">
                <option value="max_high_fidelity" ${f.period_preset === "max_high_fidelity" ? "selected" : ""}>Máximo verificable alta fidelidad (velas + ticks + noticias)</option>
                <option value="max_m1" ${f.period_preset === "max_m1" ? "selected" : ""}>Máximo conjunto M1</option>
                <option value="custom" ${f.period_preset === "custom" ? "selected" : ""}>Personalizado</option>
              </select>
            </div>
            ${f.period_preset === "custom" ? `
              <div class="nl-form-group"><label>Desde (ART)</label><input id="bt-from" type="date" class="nl-input" value="${esc(f.from_date)}"/></div>
              <div class="nl-form-group"><label>Hasta (ART)</label><input id="bt-to" type="date" class="nl-input" value="${esc(f.to_date)}"/></div>
            ` : ""}
            <div class="nl-form-group"><label>Calentamiento previo (días)</label><input id="bt-warmup" type="number" min="0" max="90" class="nl-input" value="${f.warmup_days}"/></div>
            <div class="nl-form-group"><label>Capital inicial (USD)</label><input id="bt-cap" type="number" step="100" class="nl-input" value="${f.initial_capital_usd}"/></div>
            <div class="nl-form-group"><label>Riesgo por operación (USD)</label><input id="bt-risk" type="number" step="1" class="nl-input" value="${f.risk_per_trade_usd}"/></div>
            <div class="nl-form-group"><label>Presupuesto diario (USD)</label><input id="bt-budget" type="number" step="1" class="nl-input" value="${f.daily_budget_usd}"/></div>
            <div class="nl-form-group"><label>RR mínimo neto (SMC>=2 / V1.2>=4)</label><input id="bt-rr" type="number" step="0.5" min="${f.v1 || f.v2 || f.v3 ? 4 : 2}" required class="nl-input" value="${f.min_rr}"/></div>
            <div class="nl-form-group"><label>Latencia extra (ms)</label><input id="bt-lat" type="number" min="0" class="nl-input" value="${f.latency_ms}"/></div>
            <div class="nl-form-group"><label>Slippage adicional (ticks)</label><input id="bt-slip" type="number" min="0" class="nl-input" value="${f.extra_slippage_ticks}"/></div>
            <div class="nl-form-group"><label>Nota de auditoría</label><input id="bt-note" type="text" class="nl-input" value="${esc(f.note)}" placeholder="Ej: Corrida V1.3 SMC/ICT o V1.2"/></div>
          </div>
          <div class="nl-toolbar" style="margin-bottom:8px;flex-wrap:wrap;">
            <label><input type="checkbox" id="bt-m-v1" ${f.v1 ? "checked" : ""}/> V1 Gold Trend</label>
            <label><input type="checkbox" id="bt-m-v2" ${f.v2 ? "checked" : ""}/> V2 Gold Free</label>
            <label><input type="checkbox" id="bt-m-v3" ${f.v3 ? "checked" : ""}/> V3 NAS100 ORB</label>
            <label><input type="checkbox" id="bt-m-smc-xau-rev" ${f.smc_xau_rev ? "checked" : ""}/> SMC XAU Reversal (ICT 2022)</label>
            <label><input type="checkbox" id="bt-m-smc-xau-cont" ${f.smc_xau_cont ? "checked" : ""}/> SMC XAU Continuation (BOS+OB+FVG)</label>
            <label><input type="checkbox" id="bt-m-smc-nas-rev" ${f.smc_nas_rev ? "checked" : ""}/> SMC NAS Reversal (ICT 2022)</label>
            <label><input type="checkbox" id="bt-m-smc-nas-cont" ${f.smc_nas_cont ? "checked" : ""}/> SMC NAS Continuation (BOS+OB+FVG)</label>
          </div>
          <div class="nl-toolbar" style="margin-bottom:14px;">
            <label><input type="checkbox" id="bt-ticks" ${f.use_ticks_if_available ? "checked" : ""}/> Usar ticks Bid/Ask reales</label>
            <label><input type="checkbox" id="bt-news" ${f.apply_news_filter ? "checked" : ""}/> Filtro calendario económico</label>
          </div>
          <button type="submit" class="bh-btn bh-btn-primary">Ejecutar Backtest</button>
        </form>

        <div class="nl-card">
          <h3>Corridas de Backtest y Progreso Real</h3>
          <div class="overflow-x-auto custom-scrollbar">
            <table class="nl-table min-w-1000">
              <thead><tr><th>ID Corrida</th><th>Motor</th><th>Estado / Fase</th><th>Progreso Real</th><th>Fecha Simulada</th><th>Ops</th><th>Neto USD</th><th>Duración / Vel.</th><th>Acciones</th></tr></thead>
              <tbody>
                ${runs.map((r) => {
                  const s = r.metrics || {};
                  const ver = r.engine_version || "1.0.0";
                  const verTone = String(ver).startsWith("1.1") ? "info" : "neutral";
                  const tone = r.status === "COMPLETED" ? "success" : r.status === "RUNNING" || r.status === "QUEUED" ? "info" : r.status === "PAUSED" ? "warning" : "danger";
                  const errMsg = String(r.error_message || "").trim();
                  return `
                    <tr>
                      <td class="mono"><strong>${esc(r.run_id)}</strong></td>
                      <td>${chip("V" + ver, verTone)}</td>
                      <td>
                        ${chip(r.status + " · " + r.phase, tone)}
                        ${errMsg ? `<div class="num-neg" style="font-size:11.5px;margin-top:4px;max-width:290px;white-space:normal;word-break:break-word;">${esc(errMsg)}</div>` : ""}
                      </td>
                      <td class="mono">${r.progress_pct}% (${r.processed_events} / ${r.total_events})</td>
                      <td class="mono">${esc(r.current_arg || "—")}</td>
                      <td class="mono">${r.closed_trades}</td>
                      <td class="mono ${(s.net_usd || 0) >= 0 ? "num-pos" : "num-neg"}">${s.net_usd != null ? fmtUsd(s.net_usd) : "—"}</td>
                      <td class="mono">${Number(r.elapsed_seconds || 0).toFixed(1)}s (${r.events_per_second || 0} ev/s)</td>
                      <td>
                        <div style="display:flex;gap:6px;flex-wrap:wrap;">
                          <button class="bh-btn bh-btn-secondary bh-btn-small bt-view-run" data-rid="${esc(r.run_id)}">Ver</button>
                          ${r.status === "FAILED" || errMsg ? `<button class="bh-btn bh-btn-danger bh-btn-small bt-view-error" data-rid="${esc(r.run_id)}">Ver error</button>` : ""}
                          ${r.status === "RUNNING" ? `<button class="bh-btn bh-btn-warning bh-btn-small bt-pause-run" data-rid="${esc(r.run_id)}">Pausar</button>` : ""}
                          ${r.status === "PAUSED" ? `<button class="bh-btn bh-btn-primary bh-btn-small bt-resume-run" data-rid="${esc(r.run_id)}">Reanudar</button>` : ""}
                          ${r.status === "RUNNING" || r.status === "PAUSED" || r.status === "QUEUED" ? `<button class="bh-btn bh-btn-danger bh-btn-small bt-cancel-run" data-rid="${esc(r.run_id)}">Cancelar</button>` : ""}
                        </div>
                      </td>
                    </tr>`;
                }).join("") || '<tr><td colspan="9">No hay corridas de backtest registradas todavía.</td></tr>'}
              </tbody>
            </table>
          </div>
        </div>

        ${rep && sum.run_id ? (() => {
          const engVer = String(rep.engine_version || sum.engine_version || "1.0.0");
          const excAudit = rep.excursion_audit || {};
          const extBd = rep.extended_breakdowns || {};
          const funnel = state.btFunnel || rep.funnel || {};
          const uFunnel = funnel.unique_setups_funnel || {};
          const eFunnel = funnel.events_funnel || {};
          const gFunnel = funnel.gold_funnel || {};
          const nFunnel = funnel.nasdaq_funnel || {};
          const smcFunnel = funnel.smc_funnel || {};
          const ordersSum = rep.orders_summary || {};
          const ff = state.btFunnelFilter || {};
          const renderBdRows = (obj) => Object.entries(obj || {}).map(([k, v]) => `<tr><td><strong>${esc(k)}</strong></td><td class="mono">${v.closed_count}</td><td class="mono">${v.win_rate_pct != null ? v.win_rate_pct + "%" : "N/D"}</td><td class="mono">${v.profit_factor != null ? v.profit_factor : "N/D"}</td><td class="mono ${v.net_positions_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(v.net_positions_usd)}</td><td class="mono">${v.cumulative_r}R</td></tr>`).join("") || '<tr><td colspan="6">Sin operaciones en esta dimensión.</td></tr>';
          return `
          <div class="nl-card">
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
              <div>
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                  <h3 style="margin:0;">Informe Detallado: ${esc(sum.run_id)}</h3>
                  ${chip("Motor V" + engVer, engVer.startsWith("1.3") ? "brand" : engVer.startsWith("1.2") ? "info" : "neutral")}
                  ${sum.tp_method ? chip(sum.tp_method === "FIXED_4R" ? "TP Fijo 4R Neto" : sum.tp_method, "success") : ""}
                  ${sum.simulation_fidelity ? chip(sum.simulation_fidelity, "info") : ""}
                </div>
                <p style="font-size:13px;color:var(--text-subtle);margin-top:4px;">Período: ${esc(sum.start_arg)} → ${esc(sum.end_arg)} · Verificadas ticks: <strong>${sum.verified_trades}</strong> · No verificables: <strong>${sum.unverifiable_trades}</strong> · Discontinuidades: ${sum.discontinuity_count}</p>
                ${sum.data_exposure_note ? `<p style="font-size:12px;color:var(--text-subtle);margin-top:2px;">${esc(sum.data_exposure_note)} · Órdenes pendientes: emitidas=${ordersSum.total_limit_orders || 0}, ejecutadas=${ordersSum.filled || 0}, expiradas=${ordersSum.expired || 0}, canceladas=${ordersSum.cancelled || 0}</p>` : ""}
              </div>
              <div class="nl-toolbar">
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/trades">CSV Ops</a>
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/orders">CSV Órdenes</a>
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/smc_zones">CSV Zonas SMC</a>
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/daily">CSV Días</a>
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/monthly">CSV Meses</a>
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/transitions">CSV Transiciones</a>
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/funnel">JSON Embudo</a>
                <a class="bh-btn bh-btn-secondary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/json">Exportar JSON</a>
                <a id="bt-export-visual-zip" class="bh-btn bh-btn-primary bh-btn-small" href="/api/backtest/runs/${esc(sum.run_id)}/export/visual-audit.zip">Exportar auditoría visual (ZIP)</a>
              </div>
            </div>

            <div class="nl-kpi-grid" style="margin-bottom:16px;">
              <div class="nl-kpi"><div class="nl-kpi-label">Neto / Retorno</div><div class="nl-kpi-value mono ${sum.net_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(sum.net_usd)} (${sum.return_pct}%)</div><div class="nl-kpi-sub">Final: ${fmtUsd(sum.final_capital_usd)}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Ops / Win Rate / PF</div><div class="nl-kpi-value mono">${sum.closed_count} · ${sum.win_rate_pct != null ? sum.win_rate_pct + "%" : "N/D"} · PF ${sum.profit_factor != null ? sum.profit_factor : "N/D"}</div><div class="nl-kpi-sub">RR efectivo: ${sum.effective_rr != null ? sum.effective_rr + "R" : "N/D"} · R acum.: ${sum.cumulative_r}R</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Drawdown Máximo</div><div class="nl-kpi-value mono num-neg">${fmtUsd(sum.max_drawdown_usd)} (${sum.max_drawdown_pct}%)</div><div class="nl-kpi-sub">Estancamiento máx.: ${sum.max_stagnation_days} días · Costos: ${fmtUsd(sum.costs_usd)}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Prom. Neto Diario (Días Válidos)</div><div class="nl-kpi-value mono ${sum.avg_daily_net_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(sum.avg_daily_net_usd)}</div><div class="nl-kpi-sub">Válidos: ${sum.valid_operational_days} (0-ops: ${sum.zero_trade_days}, >=$100: ${sum.days_ge_100_usd}) · Excluidos: ${sum.excluded_insufficient_data_days}</div></div>
            </div>

            <div class="nl-grid-2" style="margin-bottom:16px;">
              <div><h4>Curva de Equity Acumulada</h4><div id="bt-equity-curve" style="width:100%;height:260px;"></div></div>
              <div><h4>Curva de Drawdown (USD)</h4><div id="bt-dd-curve" style="width:100%;height:260px;"></div></div>
            </div>

            <div class="nl-grid-2" style="margin-bottom:16px;">
              <div>
                <h4>Desglose Mensual</h4>
                <div class="overflow-x-auto custom-scrollbar">
                  <table class="nl-table">
                    <thead><tr><th>Mes</th><th>Días Vál.</th><th>Ops</th><th>WR</th><th>PF</th><th>Neto USD</th><th>>= $100</th></tr></thead>
                    <tbody>${(rep.monthly_breakdown || []).map((m) => `<tr><td class="mono">${esc(m.month)}</td><td class="mono">${m.valid_days}</td><td class="mono">${m.closed_count}</td><td class="mono">${m.win_rate_pct != null ? m.win_rate_pct + "%" : "N/D"}</td><td class="mono">${m.profit_factor != null ? m.profit_factor : "N/D"}</td><td class="mono ${m.net_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(m.net_usd)}</td><td class="mono">${m.days_ge_100_usd}</td></tr>`).join("")}</tbody>
                  </table>
                </div>
              </div>
              <div>
                <h4>Por Modalidad y Símbolo</h4>
                <div class="overflow-x-auto custom-scrollbar">
                  <table class="nl-table">
                    <thead><tr><th>Categoría</th><th>Ops</th><th>WR</th><th>PF</th><th>Neto USD</th><th>R Acum.</th></tr></thead>
                    <tbody>
                      ${Object.entries(rep.by_modality || {}).map(([k, v]) => `<tr><td><strong>${esc(MODALITY_LABELS[k] || k)}</strong></td><td class="mono">${v.closed_count}</td><td class="mono">${v.win_rate_pct != null ? v.win_rate_pct + "%" : "N/D"}</td><td class="mono">${v.profit_factor != null ? v.profit_factor : "N/D"}</td><td class="mono ${v.net_positions_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(v.net_positions_usd)}</td><td class="mono">${v.cumulative_r}R</td></tr>`).join("")}
                      ${Object.entries(rep.by_symbol || {}).map(([k, v]) => `<tr><td><em>${esc(k)}</em></td><td class="mono">${v.closed_count}</td><td class="mono">${v.win_rate_pct != null ? v.win_rate_pct + "%" : "N/D"}</td><td class="mono">${v.profit_factor != null ? v.profit_factor : "N/D"}</td><td class="mono ${v.net_positions_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(v.net_positions_usd)}</td><td class="mono">${v.cumulative_r}R</td></tr>`).join("")}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>

            <h4>Desglose Cuantitativo Extendido V1.2 (Dirección, Tipo Setup, Niveles, Sesión y Distancia SL)</h4>
            <div class="nl-grid-2" style="margin-bottom:16px;">
              <div>
                <h5>Dirección (BUY vs SELL) y Tipo de Setup</h5>
                <div class="overflow-x-auto custom-scrollbar">
                  <table class="nl-table">
                    <thead><tr><th>Segmento</th><th>Ops</th><th>WR</th><th>PF</th><th>Neto USD</th><th>R</th></tr></thead>
                    <tbody>
                      ${renderBdRows(extBd.by_direction)}
                      ${renderBdRows(extBd.by_setup_type)}
                    </tbody>
                  </table>
                </div>
              </div>
              <div>
                <h5>Sesión y Distancia de SL</h5>
                <div class="overflow-x-auto custom-scrollbar">
                  <table class="nl-table">
                    <thead><tr><th>Segmento</th><th>Ops</th><th>WR</th><th>PF</th><th>Neto USD</th><th>R</th></tr></thead>
                    <tbody>
                      ${renderBdRows(extBd.by_session)}
                      ${renderBdRows(extBd.by_sl_distance)}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
            <div class="nl-grid-2" style="margin-bottom:16px;">
              <div>
                <h5>Por Tipo de Nivel de Liquidez</h5>
                <div class="overflow-x-auto custom-scrollbar">
                  <table class="nl-table">
                    <thead><tr><th>Nivel Origen</th><th>Ops</th><th>WR</th><th>PF</th><th>Neto USD</th><th>R</th></tr></thead>
                    <tbody>${renderBdRows(extBd.by_level_type)}</tbody>
                  </table>
                </div>
              </div>
              <div>
                <h5>Por Día de la Semana</h5>
                <div class="overflow-x-auto custom-scrollbar">
                  <table class="nl-table">
                    <thead><tr><th>Día</th><th>Ops</th><th>WR</th><th>PF</th><th>Neto USD</th><th>R</th></tr></thead>
                    <tbody>${renderBdRows(extBd.by_weekday)}</tbody>
                  </table>
                </div>
              </div>
            </div>

            <h4>Operaciones Virtuales (${(rep.trades || []).length})</h4>
            <div class="overflow-x-auto custom-scrollbar" style="margin-bottom:16px;">
              <table class="nl-table min-w-1000">
                <thead><tr><th>#</th><th>Modalidad</th><th>Símbolo</th><th>Dir</th><th>Lotes</th><th>Entrada</th><th>Salida</th><th>Neto USD</th><th>Cierre</th><th>Verificación</th><th>Apertura ART</th><th>Acciones</th></tr></thead>
                <tbody>
                  ${(rep.trades || []).map((t) => `<tr><td class="mono">${t.position_id}</td><td>${esc(MODALITY_LABELS[t.modality] || t.modality)}</td><td><strong>${esc(t.symbol)}</strong></td><td>${chip(t.direction, t.direction === "BUY" ? "success" : "danger")}</td><td class="mono">${t.volume}</td><td class="mono">${t.entry_price}</td><td class="mono">${t.exit_price}</td><td class="mono ${t.net_pnl >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(t.net_pnl)}</td><td>${esc(t.close_reason)}</td><td>${chip(t.verification_status, t.verification_status === "VERIFIED" ? "success" : "warning")}</td><td class="mono">${esc(t.open_time_arg)}</td><td><div style="display:flex;gap:6px;flex-wrap:wrap;"><button class="bh-btn bh-btn-primary bh-btn-small bt-open-trade-chart" data-pid="${t.position_id}">Ver en gráfico</button><button class="bh-btn bh-btn-secondary bh-btn-small bt-dl-trade-img" data-pid="${t.position_id}">Descargar imagen</button></div></td></tr>`).join("") || '<tr><td colspan="12">Sin operaciones ejecutadas en este rango.</td></tr>'}
                </tbody>
              </table>
            </div>

            ${state.btTradeChart ? (() => {
              const tc = state.btTradeChart;
              const tr = tc.selected_trade || {};
              const aa = tc.annotation_audit || {};
              const effR = tr.effective_rr != null ? Number(tr.effective_rr).toFixed(2) : "—";
              const planR = tr.planned_rr != null ? Number(tr.planned_rr).toFixed(2) : Number(tr.expected_rr || 0).toFixed(2);
              const milestonesHit = Object.keys(tr.milestone_times || {}).join(", ") || "Ninguno";
              const slJust = tr.sl_audit?.sl_justification || "";
              return `
              <div class="nl-card" id="bt-trade-replay-card" style="margin-top:12px;">
                <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:10px;">
                  <div>
                    <h4 style="margin:0;">Reconstrucción Histórica — Operación #${esc(tr.position_id)} (${esc(tc.symbol)} ${esc(state.btTradeChartTf)}) · ${chip("V" + esc(tc.engine_version || engVer), String(tc.engine_version || engVer).startsWith("1.1") ? "info" : "neutral")} ${chip(tr.direction, tr.direction === "BUY" ? "success" : "danger")} ${chip((tr.net_pnl >= 0 ? "+" : "") + fmtUsd(tr.net_pnl), tr.net_pnl >= 0 ? "success" : "danger")}</h4>
                    <div style="font-size:12.5px;color:var(--text-subtle);margin-top:4px;">${esc(MODALITY_LABELS[tr.modality] || tr.modality)} · Operación ${tc.trade_index || 1} de ${tc.trade_total || 1} · Apertura: <span class="mono">${esc(tr.open_time_arg || "—")}</span> · Cierre: <span class="mono">${esc(tr.close_time_arg || "—")}</span></div>
                  </div>
                  <div class="nl-toolbar">
                    <button id="bt-nav-prev" class="bh-btn bh-btn-secondary bh-btn-small" ${tc.prev_position_id ? `data-pid="${tc.prev_position_id}"` : "disabled"}>← Anterior</button>
                    <button id="bt-nav-next" class="bh-btn bh-btn-secondary bh-btn-small" ${tc.next_position_id ? `data-pid="${tc.next_position_id}"` : "disabled"}>Siguiente →</button>
                    <select id="bt-chart-tf" class="nl-select">
                      ${["M1", "M5", "M15", "H1", "H4"].map((tf) => `<option value="${tf}" ${state.btTradeChartTf === tf ? "selected" : ""}>${tf}</option>`).join("")}
                    </select>
                    <button id="bt-replay-dl-img" class="bh-btn bh-btn-primary bh-btn-small" data-pid="${esc(tr.position_id)}">Descargar imagen (M15 + M1)</button>
                  </div>
                </div>
                <div class="nl-audit-strip">
                  <div class="nl-audit-item"><strong>Entrada / Salida</strong><span class="mono">${esc(tr.entry_price)} → ${esc(tr.exit_price)}</span></div>
                  <div class="nl-audit-item"><strong>SL / TP Originales</strong><span class="mono">${esc(tr.sl_initial)} / ${esc(tr.tp_initial)}</span></div>
                  <div class="nl-audit-item"><strong>RR Plan. / Efectivo</strong><span class="mono">${planR}R / ${effR}R</span></div>
                  <div class="nl-audit-item"><strong>MFE / MAE (${esc(tr.excursion_coverage || tr.excursion_quality || "—")})</strong><span class="mono">${fmtUsd(tr.mfe_usd)} (${Number(tr.mfe_r || 0).toFixed(2)}R) / ${fmtUsd(tr.mae_usd)} (${Number(tr.mae_r || 0).toFixed(2)}R)</span></div>
                  <div class="nl-audit-item"><strong>Hitos R alcanzados</strong><span class="mono">${esc(milestonesHit)}</span></div>
                  <div class="nl-audit-item"><strong>Nivel Liquidez</strong><span>${esc(aa.nivel_liquidez || "No disponible")}</span></div>
                  <div class="nl-audit-item"><strong>Tipo Setup</strong><span>${esc(aa.tipo_setup || "—")}</span></div>
                  <div class="nl-audit-item"><strong>Barrido / Rechazo · Recup.</strong><span>${esc(aa.barrido || "No disponible")} · ${esc(aa.recuperacion || "No disponible")}</span></div>
                  <div class="nl-audit-item"><strong>Conf. M1 o ORB · Regla SL</strong><span>${esc(aa.mss_o_ruptura || "No disponible")} · ${esc(aa.regla_sl || aa.retesteo || "No disponible")}</span></div>
                  <div class="nl-audit-item"><strong>Gatillo M1</strong><span>${esc(aa.gatillo || "No disponible")}</span></div>
                </div>
                <div class="nl-narrative-box" style="margin-bottom:12px;">
                  <strong>Motivo entrada:</strong> ${esc(tr.entry_reason || "No disponible")}<br/>
                  ${slJust ? `<strong>SL Estructural:</strong> ${esc(slJust)}<br/>` : ""}
                  <strong>Motivo cierre (${esc(tr.close_reason || "—")}):</strong> Salida ejecutada en ${esc(tr.exit_price)} (${fmtUsd(tr.net_pnl)}, riesgo reservado ${fmtUsd(tr.risk_usd)}).
                </div>
                <div id="bt-trade-chart" class="nl-chart-box"></div>
                <div class="overflow-x-auto custom-scrollbar" style="margin-top:12px;">
                  <table class="nl-table">
                    <thead><tr><th>Instante UTC</th><th>De estado</th><th>A estado</th><th>Motivo</th></tr></thead>
                    <tbody>${(tc.transitions || []).map((trRow) => `<tr><td class="mono">${esc(trRow.ts_utc)}</td><td>${esc(trRow.from_state)}</td><td><strong>${esc(trRow.to_state)}</strong></td><td>${esc(trRow.reason)}</td></tr>`).join("")}</tbody>
                  </table>
                </div>
              </div>`;
            })() : ""}

            <h4>Auditoría de Excursiones MFE / MAE e Hitos R (Muestra verificada: ${excAudit.verified_sample_count || 0} / ${excAudit.total_closed || 0})</h4>
            <p style="font-size:12.5px;color:var(--text-subtle);margin-top:-4px;">${esc(excAudit.denominator_note || "")} · Cierres &lt; 1 min: <strong>${excAudit.closed_under_60s_count || 0} (${excAudit.closed_under_60s_pct || 0}%)</strong> · MFE Prom/Med: <strong>${excAudit.mfe_r?.mean ?? "N/D"}R / ${excAudit.mfe_r?.median ?? "N/D"}R</strong> · MAE Prom/Med: <strong>${excAudit.mae_r?.mean ?? "N/D"}R / ${excAudit.mae_r?.median ?? "N/D"}R</strong></p>
            <div class="overflow-x-auto custom-scrollbar" style="margin-bottom:16px;">
              <table class="nl-table min-w-800">
                <thead><tr><th>Hito Neto</th><th>Operaciones</th><th>% s/ Verificadas</th><th>% s/ Total</th><th>Tiempo Prom.</th><th>Tiempo Mediana</th></tr></thead>
                <tbody>
                  ${(excAudit.milestones || []).map((m) => `<tr><td class="mono"><strong>${esc(m.milestone)}</strong></td><td class="mono">${m.reached_count}</td><td class="mono">${m.pct_of_verified != null ? m.pct_of_verified + "%" : "N/D"}</td><td class="mono">${m.pct_of_total != null ? m.pct_of_total + "%" : "N/D"}</td><td class="mono">${m.mean_time_seconds != null ? fmtDur(m.mean_time_seconds) : "—"}</td><td class="mono">${m.median_time_seconds != null ? fmtDur(m.median_time_seconds) : "—"}</td></tr>`).join("")}
                </tbody>
              </table>
            </div>

            <h4>Embudo Estratégico y Códigos de Rechazo</h4>
            <div class="nl-toolbar" style="margin-bottom:10px;flex-wrap:wrap;">
              <select id="bt-f-sym" class="nl-select"><option value="">Símbolo (Todos)</option><option value="XAUUSD" ${ff.symbol === "XAUUSD" ? "selected" : ""}>XAUUSD</option><option value="NAS100" ${ff.symbol === "NAS100" ? "selected" : ""}>NAS100</option></select>
              <select id="bt-f-mod" class="nl-select">
                <option value="">Modalidad (Todas)</option>
                <option value="XAUUSD_SMC_REVERSAL" ${ff.modality === "XAUUSD_SMC_REVERSAL" ? "selected" : ""}>SMC · XAU Reversal</option>
                <option value="XAUUSD_SMC_CONTINUATION" ${ff.modality === "XAUUSD_SMC_CONTINUATION" ? "selected" : ""}>SMC · XAU Continuation</option>
                <option value="NAS100_SMC_REVERSAL" ${ff.modality === "NAS100_SMC_REVERSAL" ? "selected" : ""}>SMC · NAS Reversal</option>
                <option value="NAS100_SMC_CONTINUATION" ${ff.modality === "NAS100_SMC_CONTINUATION" ? "selected" : ""}>SMC · NAS Continuation</option>
                <option value="GOLD_LIQUIDITY_TREND" ${ff.modality === "GOLD_LIQUIDITY_TREND" ? "selected" : ""}>V1 Gold Trend</option>
                <option value="GOLD_LIQUIDITY_FREE" ${ff.modality === "GOLD_LIQUIDITY_FREE" ? "selected" : ""}>V2 Gold Free</option>
                <option value="NASDAQ_OPENING_RANGE" ${ff.modality === "NASDAQ_OPENING_RANGE" ? "selected" : ""}>V3 NAS100 ORB</option>
              </select>
              <select id="bt-f-dir" class="nl-select"><option value="">Dirección</option><option value="BUY" ${ff.direction === "BUY" ? "selected" : ""}>BUY</option><option value="SELL" ${ff.direction === "SELL" ? "selected" : ""}>SELL</option></select>
              <select id="bt-f-stype" class="nl-select">
                <option value="">Tipo Setup (Todos)</option>
                <option value="SMC_REVERSAL_ICT2022" ${ff.setup_type === "SMC_REVERSAL_ICT2022" ? "selected" : ""}>SMC Reversal ICT 2022</option>
                <option value="SMC_CONTINUATION_BOS_OB_FVG" ${ff.setup_type === "SMC_CONTINUATION_BOS_OB_FVG" ? "selected" : ""}>SMC Continuation BOS+OB+FVG</option>
                <option value="LIQUIDITY_SWEEP" ${ff.setup_type === "LIQUIDITY_SWEEP" ? "selected" : ""}>Barrido M1</option>
                <option value="LIQUIDITY_REJECTION" ${ff.setup_type === "LIQUIDITY_REJECTION" ? "selected" : ""}>Rechazo M1</option>
                <option value="ORB_BREAKOUT" ${ff.setup_type === "ORB_BREAKOUT" ? "selected" : ""}>Ruptura ORB</option>
              </select>
              <input id="bt-f-rej" class="nl-input" style="max-width:200px;" placeholder="Código rechazo (ej. RR_BELOW_2)" value="${esc(ff.rejection_code || "")}"/>
              <label style="font-size:12.5px;"><input type="checkbox" id="bt-f-warmup" ${ff.include_warmup ? "checked" : ""}/> Incluir calentamiento</label>
              <button id="bt-f-apply" class="bh-btn bh-btn-secondary bh-btn-small">Filtrar embudo</button>
            </div>
            <div class="nl-kpi-grid" style="margin-bottom:12px;">
              <div class="nl-kpi"><div class="nl-kpi-label">Embudo SMC V1.3 (ICT 2022 + BOS/OB/FVG)</div><div class="nl-kpi-value mono">${smcFunnel.setups_unique || 0} setups → ${smcFunnel.orders_filled || 0} llenas / ${smcFunnel.orders_pending_total || 0} límit</div><div class="nl-kpi-sub">Barridos: ${smcFunnel.sweeps_detected || 0} · BOS: ${smcFunnel.bos_events || 0} · MSS: ${smcFunnel.mss_events || 0} · Despl.: ${smcFunnel.displacements || 0} · FVG/OB: ${smcFunnel.fvgs_valid || 0}/${smcFunnel.obs_valid || 0} · Act/Exp/Canc: ${smcFunnel.orders_active_now || 0}/${smcFunnel.orders_expired || 0}/${smcFunnel.orders_cancelled || 0} · TP/SL/Seg: ${smcFunnel.tp || 0}/${smcFunnel.sl || 0}/${smcFunnel.safety_closes || 0}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Embudo Oro (V1 + V2)</div><div class="nl-kpi-value mono">${gFunnel.confirmations_m1 || 0} conf. → ${gFunnel.trades_closed || 0} ops</div><div class="nl-kpi-sub">Niveles: ${gFunnel.levels_available || 0} · Barridos: ${gFunnel.sweeps_detected || 0} · Rechazos: ${gFunnel.rejections_detected || 0} · TP/SL: ${gFunnel.tp || 0}/${gFunnel.sl || 0}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Embudo NASDAQ ORB (V3)</div><div class="nl-kpi-value mono">${nFunnel.orb_breakouts || 0} rupt. → ${nFunnel.trades_closed || 0} ops</div><div class="nl-kpi-sub">OR Válidos: ${nFunnel.valid_or_days || 0} · Retests: ${nFunnel.retests_detected || 0} · Conf.: ${nFunnel.confirmations || 0} · TP/SL: ${nFunnel.tp || 0}/${nFunnel.sl || 0}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Setups Únicos &amp; Señales</div><div class="nl-kpi-value mono">${uFunnel.setups_total || 0} → ${uFunnel.setups_executed || 0} ejec.</div><div class="nl-kpi-sub">Aprobadas: ${eFunnel.signals_accepted || 0} · Rechazadas: ${eFunnel.signals_rejected || 0} · Calentamiento: ${funnel.warmup_excluded ? "Excluido" : "Incluido"}</div></div>
              <div class="nl-kpi"><div class="nl-kpi-label">Órdenes y Operaciones</div><div class="nl-kpi-value mono">${eFunnel.orders_filled || 0} / ${eFunnel.orders_attempted || 0}</div><div class="nl-kpi-sub">Cerradas: ${eFunnel.positions_closed || 0} · Ganadoras: ${eFunnel.positions_won || 0}</div></div>
            </div>
            <div style="margin-bottom:16px;">
              <h5>Distribución por Código de Rechazo</h5>
              <div class="overflow-x-auto custom-scrollbar">
                <table class="nl-table">
                  <thead><tr><th>Código</th><th>Total</th><th>Setups</th><th>Señales</th><th>Ejec.</th></tr></thead>
                  <tbody>${(funnel.rejection_breakdown || []).map((rb) => `<tr><td class="mono"><strong>${esc(rb.rejection_code)}</strong></td><td class="mono">${rb.total}</td><td class="mono">${rb.setups}</td><td class="mono">${rb.signals}</td><td class="mono">${rb.execution}</td></tr>`).join("") || '<tr><td colspan="5">Sin rechazos registrados para este filtro.</td></tr>'}</tbody>
                </table>
              </div>
            </div>
            <div style="margin-bottom:16px;">
              <h5>Setups Recientes Auditables</h5>
              <div class="overflow-x-auto custom-scrollbar">
                <table class="nl-table">
                  <thead><tr><th>Setup</th><th>Símbolo / Tipo</th><th>Estado</th><th>Motivo / Código</th><th>Auditoría</th></tr></thead>
                  <tbody>${(funnel.recent_setups || []).slice(0, 18).map((rs) => `<tr><td class="mono">${esc(rs.setup_id.slice(0, 24))}</td><td>${esc(rs.symbol)} (${esc(rs.direction || "-")}) <small>${esc(rs.setup_type || rs.engine_type || "")}</small></td><td>${chip(rs.state, rs.state === "SETUP_INVALIDATED" || rs.state === "SETUP_EXPIRED" ? "warning" : "info")}</td><td class="mono">${esc(rs.rejection_code || rs.source_level_type || "—")}</td><td><div style="display:flex;gap:6px;flex-wrap:wrap;"><button class="bh-btn bh-btn-secondary bh-btn-small bt-inspect-setup" data-sid="${esc(rs.setup_id)}">Inspeccionar</button><button class="bh-btn bh-btn-primary bh-btn-small bt-open-setup-chart" data-sid="${esc(rs.setup_id)}">Ver gráfico</button></div></td></tr>`).join("") || '<tr><td colspan="5">Sin setups en este filtro.</td></tr>'}</tbody>
                </table>
              </div>
            </div>
            ${state.btSetupChart ? (() => {
              const sc = state.btSetupChart;
              const ss = sc.selected_setup || {};
              return `<div class="nl-card" id="bt-setup-chart-card" style="margin-bottom:16px;">
                <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:8px;">
                  <div>
                    <h4 style="margin:0;">Reconstrucción Visual de Setup — ${esc(ss.setup_id)} (${esc(sc.symbol)} ${esc(state.btSetupChartTf)}) · ${chip(ss.state || "—", ss.state === "SETUP_EXECUTED" ? "success" : "warning")}</h4>
                    <div style="font-size:12.5px;color:var(--text-subtle);">Nivel: ${esc(ss.source_level_type || "—")} (${esc(ss.source_level_price ?? "—")}) · Código: <span class="mono">${esc(ss.rejection_code || "Ninguno")}</span> · ${esc(ss.reason || ss.rejection_reason || "Sin motivo de rechazo")}</div>
                  </div>
                  <div class="nl-toolbar">
                    <select id="bt-setup-chart-tf" class="nl-select">
                      ${["M1", "M5", "M15", "H1", "H4"].map((tf) => `<option value="${tf}" ${state.btSetupChartTf === tf ? "selected" : ""}>${tf}</option>`).join("")}
                    </select>
                    <button id="bt-close-setup-chart" class="bh-btn bh-btn-secondary bh-btn-small">Cerrar gráfico</button>
                  </div>
                </div>
                <div id="bt-setup-chart" class="nl-chart-box"></div>
              </div>`;
            })() : ""}
            ${state.btSetupInspect ? (() => {
              const sd = state.btSetupInspect;
              const st = sd.setup || {};
              let slAud = {};
              try { slAud = JSON.parse(st.sl_justification_json || "{}"); } catch (e) {}
              return `<div class="nl-narrative-box" style="margin-bottom:16px;">
                <div style="display:flex;justify-content:space-between;align-items:center;"><strong>Inspección Setup ${esc(st.setup_id)} (${esc(st.symbol)} · ${esc(st.state)})</strong><button id="bt-close-setup-inspect" class="bh-btn bh-btn-secondary bh-btn-small">Cerrar</button></div>
                <div style="margin-top:6px;font-size:12.5px;">Nivel origen: ${esc(st.source_level_type || "—")} (${esc(st.source_level_price ?? "—")}) · Código rechazo: <span class="mono">${esc(st.rejection_code || "Ninguno")}</span> · ${slAud.sl_justification ? `SL Auditoría: ${esc(slAud.sl_justification)}` : ""}</div>
                <div style="margin-top:6px;font-size:12px;color:var(--text-subtle);">Transiciones: ${(sd.transitions || []).map((t) => `${esc(t.to_state)} (${esc(t.reason)})`).join(" → ")}</div>
              </div>`;
            })() : ""}

            <h4>Jornadas del Período (${(rep.daily_breakdown || []).length})</h4>
            <div class="overflow-x-auto custom-scrollbar">
              <table class="nl-table min-w-800">
                <thead><tr><th>Fecha ART</th><th>Día</th><th>Estado Jornada</th><th>Integridad</th><th>Ops</th><th>Ganadoras</th><th>Perdedoras</th><th>Neto USD</th><th>Costos USD</th><th>Meta $100</th></tr></thead>
                <tbody>${(rep.daily_breakdown || []).map((d) => `<tr><td class="mono">${esc(d.date)}</td><td>${esc(d.weekday)}</td><td>${chip(d.status, d.status === "VALIDO" ? "success" : d.status === "EXCLUIDO_DATOS_INSUFICIENTES" ? "danger" : "neutral")}</td><td class="mono">${esc(d.integrity_status || "—")}</td><td class="mono">${d.trades}</td><td class="mono">${d.wins}</td><td class="mono">${d.losses}</td><td class="mono ${d.net_usd >= 0 ? "num-pos" : "num-neg"}">${fmtUsd(d.net_usd)}</td><td class="mono">${fmtUsd(d.costs_usd)}</td><td>${d.target_100_met ? chip("Sí", "success") : "—"}</td></tr>`).join("")}</tbody>
              </table>
            </div>
          </div>
        `; })() : ""}
      </div>
    `;
  }

  function renderModal() {
    if (!state.modal) return "";
    if (state.modal.kind === "bt-error") {
      const d = state.modal.diag || {};
      const le = d.last_event || {};
      const pe = d.pending_events || {};
      const cb = d.clock_and_broker || {};
      const po = d.positions_and_orders || {};
      const ra = d.recovery_audit || {};
      const perf = d.performance_breakdown || {};
      const rid = esc(d.run_id || state.modal.run_id || "");
      return `
        <div class="nl-modal-backdrop" id="nl-modal-bg">
          <div class="nl-modal" style="max-width:900px;width:95vw;max-height:88vh;overflow-y:auto;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px;">
              <h3 style="margin:0;">Diagnóstico de Error · <span class="mono">${rid}</span></h3>
              <div style="display:flex;gap:8px;">
                <a class="bh-btn bh-btn-primary bh-btn-small" href="/api/backtest/runs/${rid}/error/download">Descargar diagnóstico JSON</a>
                <button id="nl-modal-cancel" class="bh-btn bh-btn-secondary bh-btn-small">Cerrar</button>
              </div>
            </div>
            <div class="bh-alert bh-alert--danger" style="margin-bottom:12px;">
              <strong>Error:</strong> ${esc(d.error_message || "Sin detalle")}
            </div>
            <div class="nl-audit-strip" style="margin-bottom:12px;">
              <div class="nl-audit-item"><strong>Fallo (UTC / ART)</strong><span class="mono">${esc(d.failed_at_utc || "—")}<br/>${esc(d.failed_at_arg || "—")}</span></div>
              <div class="nl-audit-item"><strong>Último Evento Procesado</strong><span class="mono">${esc(d.processed_events ?? "—")} / ${esc(d.total_events ?? "—")}<br/>${esc(le.ts_arg || "—")} (${esc((le.kinds || []).join(", ") || "N/D")})</span></div>
              <div class="nl-audit-item"><strong>Eventos Pendientes</strong><span class="mono">${esc(pe.remaining_approx ?? "—")} en cola</span></div>
              <div class="nl-audit-item"><strong>Reloj Virtual / Broker</strong><span class="mono">clock=${esc(cb.virtual_clock_utc ?? "—")}<br/>vb=${esc(cb.vbroker_last_advance_utc ?? "—")}</span></div>
              <div class="nl-audit-item"><strong>Recuperación Segura</strong><span>${ra.recoverable ? chip("REANUDABLE", "success") : chip("REQUIERE REINICIO", "danger")}<br/><small>${esc((ra.reasons || []).join("; "))}</small></span></div>
            </div>
            ${(perf && Object.keys(perf).length) ? `<p style="font-size:12px;color:var(--text-subtle);margin-bottom:10px;"><strong>Rendimiento:</strong> SMC ${esc(perf.smc_engine_ms ?? "—")} ms · SQLite ${esc(perf.sqlite_queries_ms ?? "—")} ms (${esc(perf.sqlite_query_count ?? 0)} q / ${esc(perf.sqlite_tx_count ?? 0)} tx) · HTF ${esc(perf.htf_structures_ms ?? "—")} ms · Zonas ${esc(perf.zone_updates_ms ?? "—")} ms · Ticks ${esc(perf.tick_processing_ms ?? "—")} ms</p>` : ""}
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px;">
              <div>
                <h4 style="margin:0 0 6px;">Órdenes y Posiciones (Virtual + SQLite)</h4>
                <pre style="font-size:11px;max-height:170px;overflow:auto;padding:8px;border-radius:8px;background:var(--bg-surface-muted);margin:0;">${esc(JSON.stringify(po, null, 2))}</pre>
              </div>
              <div>
                <h4 style="margin:0 0 6px;">Próximos Eventos / Reloj y Broker</h4>
                <pre style="font-size:11px;max-height:170px;overflow:auto;padding:8px;border-radius:8px;background:var(--bg-surface-muted);margin:0;">${esc(JSON.stringify({ clock_and_broker: cb, pending_next: pe.next_events || [], recovery_audit: ra }, null, 2))}</pre>
              </div>
            </div>
            <h4 style="margin:0 0 6px;">Traceback Completo</h4>
            <pre style="font-size:11.5px;max-height:220px;overflow:auto;padding:10px;border-radius:8px;background:#0f172a;color:#f8fafc;margin:0;white-space:pre-wrap;">${esc(d.traceback || "")}</pre>
          </div>
        </div>
      `;
    }
    return `
      <div class="nl-modal-backdrop" id="nl-modal-bg">
        <div class="nl-modal">
          <h3>${esc(state.modal.title)}</h3>
          <p style="font-size:13.5px;line-height:1.5;color:var(--text-subtle)">${esc(state.modal.description)}</p>
          <div class="nl-form-group" style="margin:14px 0">
            <label>Escriba <strong>${esc(state.modal.keyword)}</strong> para confirmar:</label>
            <input id="nl-modal-input" type="text" class="nl-input" placeholder="${esc(state.modal.keyword)}"/>
          </div>
          <div style="display:flex;justify-content:flex-end;gap:8px;">
            <button id="nl-modal-cancel" class="bh-btn bh-btn-secondary">Cancelar</button>
            <button id="nl-modal-confirm" class="bh-btn bh-btn-danger">Confirmar</button>
          </div>
        </div>
      </div>
    `;
  }

  function bindShellHandlers() {
    document.querySelectorAll("[data-nav]").forEach((el) => {
      el.addEventListener("click", (e) => {
        e.preventDefault();
        state.screen = el.getAttribute("data-nav");
        render();
      });
    });

    const colBtn = document.getElementById("nl-collapse-btn");
    if (colBtn) {
      colBtn.addEventListener("click", () => {
        state.sidebarCollapsed = !state.sidebarCollapsed;
        localStorage.setItem("nl-sidebar-plegado", state.sidebarCollapsed ? "1" : "0");
        render();
      });
    }

    const themeBtn = document.getElementById("nl-theme-btn");
    if (themeBtn) {
      themeBtn.addEventListener("click", () => {
        state.theme = state.theme === "dark" ? "light" : "dark";
        localStorage.setItem("nl-theme", state.theme);
        applyThemeAndPalette();
        render();
      });
    }

    const palBtn = document.getElementById("nl-palette-btn");
    const palMenu = document.getElementById("nl-palette-menu");
    if (palBtn && palMenu) {
      palBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        palMenu.classList.toggle("hidden");
      });
      palMenu.querySelectorAll("[data-palette]").forEach((opt) => {
        opt.addEventListener("click", () => {
          state.palette = opt.getAttribute("data-palette");
          localStorage.setItem("nl-palette", state.palette);
          applyThemeAndPalette();
          palMenu.classList.add("hidden");
          toast("Paleta aplicada", "ok");
        });
      });
    }

    const pauseBtn = document.getElementById("nl-pause-btn");
    if (pauseBtn) {
      pauseBtn.addEventListener("click", async () => {
        const paused = state.live && (state.live.engine.pause_new_entries || state.live.engine.operational_mode === "PAUSED");
        try {
          await api(paused ? "/api/engine/resume" : "/api/engine/pause", { method: "POST", body: "{}" });
          state.live = await api("/api/overview");
          toast(paused ? "Entradas reanudadas" : "Nuevas entradas pausadas", "ok");
          updateLiveDom();
        } catch (err) {
          toast(err.message, "error");
        }
      });
    }

    const closeAllBtn = document.getElementById("nl-close-all-btn");
    if (closeAllBtn) {
      closeAllBtn.addEventListener("click", () => {
        state.modal = {
          title: "Cerrar todas las posiciones de NanoLiquidity",
          description: "Esta acción cerrará exclusivamente las posiciones abiertas por NanoLiquidity (nunca posiciones ajenas) y verificará el cierre en MT5.",
          keyword: "CERRAR TODAS",
          onConfirm: async (txt) => {
            const res = await api("/api/positions/close-all", { method: "POST", body: JSON.stringify({ confirm_text: txt }) });
            toast("Cierre total ejecutado (" + (res.results || []).length + " posiciones)", "ok");
            state.live = await api("/api/overview");
          },
        };
        render();
      });
    }

    const logoutBtn = document.getElementById("nl-logout-btn");
    if (logoutBtn) {
      logoutBtn.addEventListener("click", async () => {
        await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
        disconnectWS();
        state.auth.authenticated = false;
        render();
      });
    }

    if (state.modal) {
      document.getElementById("nl-modal-cancel")?.addEventListener("click", () => { state.modal = null; render(); });
      document.getElementById("nl-modal-confirm")?.addEventListener("click", async () => {
        const txt = document.getElementById("nl-modal-input").value;
        try {
          await state.modal.onConfirm(txt);
          state.modal = null;
          render();
        } catch (err) {
          toast(err.message, "error");
        }
      });
    }

    bindScreenHandlers();
  }

  function bindScreenHandlers() {
    document.querySelectorAll(".nl-close-one").forEach((btn) => {
      btn.addEventListener("click", () => {
        const pid = Number(btn.getAttribute("data-pid"));
        state.modal = {
          title: "Cerrar posición #" + pid,
          description: "Se enviará orden de cierre al mercado en MT5 exclusivamente para la posición #" + pid + " de NanoLiquidity.",
          keyword: "CERRAR",
          onConfirm: async (txt) => {
            const res = await api("/api/positions/close", { method: "POST", body: JSON.stringify({ position_id: pid, confirm_text: txt }) });
            toast(res.message, "ok");
            state.live = await api("/api/overview");
          },
        };
        render();
      });
    });

    if (state.screen === "charts") {
      const reloadChart = async () => {
        state.chartParams.symbol = document.getElementById("ch-symbol").value;
        state.chartParams.timeframe = document.getElementById("ch-tf").value;
        state.chartParams.modality = document.getElementById("ch-mod").value;
        state.chartParams.trade_id = document.getElementById("ch-trade").value;
        await fetchChartData();
      };
      document.getElementById("ch-reload")?.addEventListener("click", reloadChart);
      ["ch-symbol", "ch-tf", "ch-mod", "ch-trade"].forEach((id) => {
        document.getElementById(id)?.addEventListener("change", reloadChart);
      });
      document.querySelectorAll(".ch-ov").forEach((cb) => {
        cb.addEventListener("change", () => {
          state.chartOverlays[cb.getAttribute("data-ov")] = cb.checked;
          if (state.chartData && window.renderFinancialChart) {
            window.renderFinancialChart("nl-main-chart", state.chartData, state.chartOverlays);
          }
        });
      });
    }

    if (state.screen === "history") {
      document.getElementById("hs-preset")?.addEventListener("change", (e) => {
        state.historyParams.preset = e.target.value;
        render();
      });
      document.getElementById("hs-apply")?.addEventListener("click", async () => {
        state.historyParams.preset = document.getElementById("hs-preset").value;
        if (state.historyParams.preset === "custom") {
          state.historyParams.from = document.getElementById("hs-from").value;
          state.historyParams.to = document.getElementById("hs-to").value;
        }
        state.historyParams.symbol = document.getElementById("hs-sym").value;
        state.historyParams.modality = document.getElementById("hs-mod").value;
        state.historyParams.direction = document.getElementById("hs-dir").value;
        state.historyParams.result_filter = document.getElementById("hs-res").value;
        await fetchHistoryData();
      });
    }

    if (state.screen === "comparisons") {
      document.getElementById("cp-reload")?.addEventListener("click", async () => {
        state.compPreset = document.getElementById("cp-preset").value;
        await fetchComparisonsData();
      });
    }

    if (state.screen === "settings") {
      document.getElementById("cfg-form")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const modPatch = {};
        document.querySelectorAll('[id^="cfg-mod-"]').forEach((cb) => {
          const mk = cb.id.replace("cfg-mod-", "");
          if (mk) modPatch[mk] = { enabled: cb.checked };
        });
        const patch = {
          modalities: modPatch,
          risk: {
            max_risk_per_trade_usd: Number(document.getElementById("cfg-risk-trade").value),
            daily_loss_budget_usd: Number(document.getElementById("cfg-risk-daily").value),
            max_simultaneous_exposure_usd: Number(document.getElementById("cfg-risk-exp").value),
            daily_target_usd: Number(document.getElementById("cfg-risk-target").value),
          },
          news: {
            block_before_minutes: Number(document.getElementById("cfg-news-before").value),
            block_after_minutes: Number(document.getElementById("cfg-news-after").value),
          },
          weekly_close: {
            block_entries_before_minutes: Number(document.getElementById("cfg-wc-block").value),
            force_close_before_minutes: Number(document.getElementById("cfg-wc-force").value),
          },
          execution: {
            commission_round_trip_per_lot: {
              XAUUSD: Number(document.getElementById("cfg-comm-xau").value),
              NAS100: Number(document.getElementById("cfg-comm-nas").value),
            },
            slippage_buffer_ticks: {
              XAUUSD: Number(document.getElementById("cfg-slip-xau").value),
              NAS100: Number(document.getElementById("cfg-slip-nas").value),
            },
            retest_tolerance_ticks: Number(document.getElementById("cfg-ret-tol").value),
            max_quote_age_seconds: Number(document.getElementById("cfg-quote-age").value),
          },
        };
        try {
          await api("/api/config", { method: "POST", body: JSON.stringify(patch) });
          toast("Configuración guardada y auditada correctamente", "ok");
          state.configData = await api("/api/config");
          render();
        } catch (err) {
          toast(err.message, "error");
        }
      });
    }

    if (state.screen === "audit") {
      document.getElementById("au-filter")?.addEventListener("click", async () => {
        state.auditParams.level = document.getElementById("au-level").value;
        state.auditParams.q = document.getElementById("au-q").value;
        await fetchAuditData();
      });
    }

    if (state.screen === "exports") {
      document.getElementById("ex-preset")?.addEventListener("change", (e) => {
        state.exportPeriod.preset = e.target.value;
        render();
      });
    }

    if (state.screen === "backtest") {
      document.getElementById("bt-refresh-all")?.addEventListener("click", fetchBacktestOverview);
      document.getElementById("bt-dl-start")?.addEventListener("click", async () => {
        try {
          await api("/api/backtest/history/download", { method: "POST", body: JSON.stringify({ include_ticks: true, include_calendar: true }) });
          toast("Descarga histórica iniciada en segundo plano", "ok");
          await fetchBacktestOverview();
        } catch (err) { toast(err.message, "error"); }
      });
      document.getElementById("bt-dl-cancel")?.addEventListener("click", async () => {
        try {
          await api("/api/backtest/history/cancel", { method: "POST", body: "{}" });
          toast("Cancelación de descarga solicitada", "warning");
          await fetchBacktestOverview();
        } catch (err) { toast(err.message, "error"); }
      });
      // Keep the user's draft independent of automatic report refreshes and preset re-renders.
      const btFormEl = document.getElementById("bt-launch-form");
      const syncBtDraft = () => {
        const f = state.btForm;
        for (const [id, key] of Object.entries({
          "bt-preset": "period_preset", "bt-from": "from_date", "bt-to": "to_date",
          "bt-warmup": "warmup_days", "bt-cap": "initial_capital_usd",
          "bt-risk": "risk_per_trade_usd", "bt-budget": "daily_budget_usd",
          "bt-rr": "min_rr", "bt-lat": "latency_ms", "bt-slip": "extra_slippage_ticks",
          "bt-note": "note", "bt-m-v1": "v1", "bt-m-v2": "v2", "bt-m-v3": "v3",
          "bt-m-smc-xau-rev": "smc_xau_rev", "bt-m-smc-xau-cont": "smc_xau_cont",
          "bt-m-smc-nas-rev": "smc_nas_rev", "bt-m-smc-nas-cont": "smc_nas_cont",
          "bt-ticks": "use_ticks_if_available", "bt-news": "apply_news_filter",
        })) {
          const el = document.getElementById(id);
          if (el) f[key] = el.type === "checkbox" ? el.checked : el.value;
        }
        const rr = document.getElementById("bt-rr");
        if (rr) rr.min = f.v1 || f.v2 || f.v3 ? "4" : "2";
      };
      btFormEl?.addEventListener("input", syncBtDraft, true);
      btFormEl?.addEventListener("change", syncBtDraft, true);
      document.getElementById("bt-preset")?.addEventListener("change", (e) => {
        state.btForm.period_preset = e.target.value;
        render();
      });
      document.getElementById("bt-launch-form")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const f = state.btForm;
        f.period_preset = document.getElementById("bt-preset").value;
        if (f.period_preset === "custom") {
          f.from_date = document.getElementById("bt-from").value;
          f.to_date = document.getElementById("bt-to").value;
        }
        f.warmup_days = Number(document.getElementById("bt-warmup").value);
        f.initial_capital_usd = Number(document.getElementById("bt-cap").value);
        f.risk_per_trade_usd = Number(document.getElementById("bt-risk").value);
        f.daily_budget_usd = Number(document.getElementById("bt-budget").value);
        f.daily_target_usd = Number(document.getElementById("bt-budget").value);
        f.min_rr = Number(document.getElementById("bt-rr").value);
        f.latency_ms = Number(document.getElementById("bt-lat").value);
        f.extra_slippage_ticks = Number(document.getElementById("bt-slip").value);
        f.note = document.getElementById("bt-note").value;
        f.v1 = document.getElementById("bt-m-v1").checked;
        f.v2 = document.getElementById("bt-m-v2").checked;
        f.v3 = document.getElementById("bt-m-v3").checked;
        f.smc_xau_rev = Boolean(document.getElementById("bt-m-smc-xau-rev")?.checked);
        f.smc_xau_cont = Boolean(document.getElementById("bt-m-smc-xau-cont")?.checked);
        f.smc_nas_rev = Boolean(document.getElementById("bt-m-smc-nas-rev")?.checked);
        f.smc_nas_cont = Boolean(document.getElementById("bt-m-smc-nas-cont")?.checked);
        f.use_ticks_if_available = document.getElementById("bt-ticks").checked;
        f.apply_news_filter = document.getElementById("bt-news").checked;
        const modalities = [];
        if (f.v1) modalities.push("GOLD_LIQUIDITY_TREND");
        if (f.v2) modalities.push("GOLD_LIQUIDITY_FREE");
        if (f.v3) modalities.push("NASDAQ_OPENING_RANGE");
        if (f.smc_xau_rev) modalities.push("XAUUSD_SMC_REVERSAL");
        if (f.smc_xau_cont) modalities.push("XAUUSD_SMC_CONTINUATION");
        if (f.smc_nas_rev) modalities.push("NAS100_SMC_REVERSAL");
        if (f.smc_nas_cont) modalities.push("NAS100_SMC_CONTINUATION");
        try {
          const res = await api("/api/backtest/runs/start", {
            method: "POST",
            body: JSON.stringify({
              period_preset: f.period_preset,
              from_date: f.from_date,
              to_date: f.to_date,
              warmup_days: f.warmup_days,
              modalities,
              initial_capital_usd: f.initial_capital_usd,
              risk_per_trade_usd: f.risk_per_trade_usd,
              daily_budget_usd: f.daily_budget_usd,
              daily_target_usd: f.daily_target_usd,
              min_rr: f.min_rr,
              latency_ms: f.latency_ms,
              extra_slippage_ticks: f.extra_slippage_ticks,
              use_ticks_if_available: f.use_ticks_if_available,
              apply_news_filter: f.apply_news_filter,
              note: f.note,
            }),
          });
          state.btSelectedRunId = res.run_id;
          toast("Backtest iniciado: " + res.run_id, "ok");
          await fetchBacktestOverview();
        } catch (err) { toast(err.message, "error"); }
      });

      document.querySelectorAll(".bt-view-run").forEach((b) => b.addEventListener("click", () => fetchBacktestReport(b.getAttribute("data-rid"))));
      document.querySelectorAll(".bt-view-error").forEach((b) => b.addEventListener("click", async () => {
        const rid = b.getAttribute("data-rid");
        try {
          const diag = await api("/api/backtest/runs/" + encodeURIComponent(rid) + "/error");
          state.modal = { kind: "bt-error", run_id: rid, diag };
          render();
        } catch (err) { toast(err.message, "error"); }
      }));
      document.querySelectorAll(".bt-pause-run").forEach((b) => b.addEventListener("click", async () => {
        await api("/api/backtest/runs/" + encodeURIComponent(b.getAttribute("data-rid")) + "/pause", { method: "POST", body: "{}" });
        toast("Pausa solicitada", "warning");
        await fetchBacktestOverview();
      }));
      document.querySelectorAll(".bt-resume-run").forEach((b) => b.addEventListener("click", async () => {
        try {
          await api("/api/backtest/runs/" + encodeURIComponent(b.getAttribute("data-rid")) + "/resume", { method: "POST", body: "{}" });
          toast("Corrida reanudada desde checkpoint", "ok");
          await fetchBacktestOverview();
        } catch (err) { toast(err.message, "error"); }
      }));
      document.querySelectorAll(".bt-cancel-run").forEach((b) => b.addEventListener("click", async () => {
        await api("/api/backtest/runs/" + encodeURIComponent(b.getAttribute("data-rid")) + "/cancel", { method: "POST", body: "{}" });
        toast("Cancelación solicitada", "warning");
        await fetchBacktestOverview();
      }));
      document.querySelectorAll(".bt-open-trade-chart").forEach((b) => b.addEventListener("click", async () => {
        await fetchBacktestTradeChart(state.btSelectedRunId, Number(b.getAttribute("data-pid")), state.btTradeChartTf);
        document.getElementById("bt-trade-replay-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
      }));
      document.querySelectorAll(".bt-dl-trade-img").forEach((b) => b.addEventListener("click", () => {
        triggerTradePngDownloads(state.btSelectedRunId, Number(b.getAttribute("data-pid")));
      }));
      document.getElementById("bt-replay-dl-img")?.addEventListener("click", (e) => {
        const pid = Number(e.currentTarget.getAttribute("data-pid"));
        if (pid) triggerTradePngDownloads(state.btSelectedRunId, pid);
      });
      document.getElementById("bt-nav-prev")?.addEventListener("click", async (e) => {
        const pid = Number(e.currentTarget.getAttribute("data-pid"));
        if (pid) await fetchBacktestTradeChart(state.btSelectedRunId, pid, state.btTradeChartTf);
      });
      document.getElementById("bt-nav-next")?.addEventListener("click", async (e) => {
        const pid = Number(e.currentTarget.getAttribute("data-pid"));
        if (pid) await fetchBacktestTradeChart(state.btSelectedRunId, pid, state.btTradeChartTf);
      });
      document.getElementById("bt-chart-tf")?.addEventListener("change", async (e) => {
        state.btTradeChartTf = e.target.value;
        if (state.btTradeChart?.selected_trade?.position_id) {
          await fetchBacktestTradeChart(state.btSelectedRunId, state.btTradeChart.selected_trade.position_id, state.btTradeChartTf);
        }
      });
      document.getElementById("bt-f-apply")?.addEventListener("click", async () => {
        if (!state.btSelectedRunId) return;
        state.btFunnelFilter = {
          symbol: document.getElementById("bt-f-sym")?.value || "",
          modality: document.getElementById("bt-f-mod")?.value || "",
          direction: document.getElementById("bt-f-dir")?.value || "",
          session: "",
          setup_type: document.getElementById("bt-f-stype")?.value || "",
          rejection_code: document.getElementById("bt-f-rej")?.value || "",
          include_warmup: Boolean(document.getElementById("bt-f-warmup")?.checked),
        };
        const qs = new URLSearchParams(state.btFunnelFilter).toString();
        try {
          state.btFunnel = await api("/api/backtest/runs/" + encodeURIComponent(state.btSelectedRunId) + "/funnel?" + qs);
          const slot = document.getElementById("nl-screen-root");
          if (slot && state.screen === "backtest") { slot.innerHTML = renderBacktesting(); bindScreenHandlers(); mountBacktestCharts(); }
        } catch (err) { toast(err.message, "error"); }
      });
      document.querySelectorAll(".bt-inspect-setup").forEach((b) => b.addEventListener("click", async () => {
        const sid = b.getAttribute("data-sid");
        if (!sid || !state.btSelectedRunId) return;
        try {
          state.btSetupInspect = await api("/api/backtest/runs/" + encodeURIComponent(state.btSelectedRunId) + "/setups/" + encodeURIComponent(sid));
          const slot = document.getElementById("nl-screen-root");
          if (slot && state.screen === "backtest") { slot.innerHTML = renderBacktesting(); bindScreenHandlers(); mountBacktestCharts(); }
        } catch (err) { toast(err.message, "error"); }
      }));
      document.querySelectorAll(".bt-open-setup-chart").forEach((b) => b.addEventListener("click", async () => {
        const sid = b.getAttribute("data-sid");
        if (!sid || !state.btSelectedRunId) return;
        try {
          state.btSetupChart = await api("/api/backtest/runs/" + encodeURIComponent(state.btSelectedRunId) + "/setups/" + encodeURIComponent(sid) + "/chart?timeframe=" + encodeURIComponent(state.btSetupChartTf || "M1"));
          const slot = document.getElementById("nl-screen-root");
          if (slot && state.screen === "backtest") {
            slot.innerHTML = renderBacktesting(); bindScreenHandlers(); mountBacktestCharts();
            document.getElementById("bt-setup-chart-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
          }
        } catch (err) { toast(err.message, "error"); }
      }));
      document.getElementById("bt-setup-chart-tf")?.addEventListener("change", async (e) => {
        state.btSetupChartTf = e.target.value;
        const sid = state.btSetupChart?.setup_id;
        if (sid && state.btSelectedRunId) {
          try {
            state.btSetupChart = await api("/api/backtest/runs/" + encodeURIComponent(state.btSelectedRunId) + "/setups/" + encodeURIComponent(sid) + "/chart?timeframe=" + encodeURIComponent(state.btSetupChartTf));
            const slot = document.getElementById("nl-screen-root");
            if (slot && state.screen === "backtest") { slot.innerHTML = renderBacktesting(); bindScreenHandlers(); mountBacktestCharts(); }
          } catch (err) { toast(err.message, "error"); }
        }
      });
      document.getElementById("bt-close-setup-chart")?.addEventListener("click", () => {
        state.btSetupChart = null;
        const slot = document.getElementById("nl-screen-root");
        if (slot && state.screen === "backtest") { slot.innerHTML = renderBacktesting(); bindScreenHandlers(); mountBacktestCharts(); }
      });
      document.getElementById("bt-close-setup-inspect")?.addEventListener("click", () => {
        state.btSetupInspect = null;
        const slot = document.getElementById("nl-screen-root");
        if (slot && state.screen === "backtest") { slot.innerHTML = renderBacktesting(); bindScreenHandlers(); mountBacktestCharts(); }
      });
    }
  }

  function triggerTradePngDownloads(runId, positionId) {
    ["M15", "M1"].forEach((tf, idx) => {
      setTimeout(() => {
        const a = document.createElement("a");
        a.href = "/api/backtest/runs/" + encodeURIComponent(runId) + "/trade-image/" + encodeURIComponent(positionId) + "?tf=" + tf;
        a.download = "op_" + positionId + "_" + tf + ".png";
        document.body.appendChild(a);
        a.click();
        a.remove();
      }, idx * 250);
    });
    toast("Generando descargas PNG (M15 y M1) para operación #" + positionId, "ok");
  }

  async function loadScreenDataIfNeeded() {
    if (state.btPollTimer) { clearInterval(state.btPollTimer); state.btPollTimer = null; }
    if (state.chartPollTimer) { clearInterval(state.chartPollTimer); state.chartPollTimer = null; }
    if (state.screen === "charts") {
      await fetchChartData();
      state.chartPollTimer = setInterval(() => {
        if (state.screen === "charts" && !state.chartParams.trade_id) fetchChartData();
      }, 10000);
    }
    else if (state.screen === "history") await fetchHistoryData();
    else if (state.screen === "comparisons") await fetchComparisonsData();
    else if (state.screen === "backtest") {
      await fetchBacktestOverview();
      state.btPollTimer = setInterval(async () => {
        if (state.screen !== "backtest") return;
        const dlActive = Boolean(state.btCoverage?.download_state?.running);
        const runActive = (state.btRuns || []).some((r) => r.status === "RUNNING" || r.status === "QUEUED");
        if (dlActive || runActive) await fetchBacktestOverview(true);
      }, 1500);
    }
    else if (state.screen === "settings") {
      state.configData = await api("/api/config");
      const slot = document.getElementById("nl-screen-root");
      if (slot) { slot.innerHTML = renderSettings(); bindScreenHandlers(); }
    } else if (state.screen === "audit") await fetchAuditData();
  }

  function mountBacktestCharts() {
    if (state.btReport?.equity_curve?.length && window.renderEquityCurve) {
      window.renderEquityCurve("bt-equity-curve", state.btReport.equity_curve);
    }
    if (state.btReport?.drawdown_curve?.length && window.renderDrawdownCurve) {
      window.renderDrawdownCurve("bt-dd-curve", state.btReport.drawdown_curve);
    }
    if (state.btTradeChart && window.renderFinancialChart) {
      window.renderFinancialChart("bt-trade-chart", state.btTradeChart, { ...state.chartOverlays, consumedLevels: false });
    }
    if (state.btSetupChart && window.renderFinancialChart) {
      window.renderFinancialChart("bt-setup-chart", state.btSetupChart, { ...state.chartOverlays, consumedLevels: true });
    }
  }

  async function fetchBacktestOverview(quiet) {
    try {
      const [covRes, runsRes] = await Promise.all([api("/api/backtest/coverage"), api("/api/backtest/runs")]);
      state.btCoverage = covRes;
      state.btRuns = runsRes.runs || [];
      if (!state.btSelectedRunId && state.btRuns.length) state.btSelectedRunId = state.btRuns[0].run_id;
      if (state.btSelectedRunId) {
        const curMeta = state.btRuns.find((r) => r.run_id === state.btSelectedRunId);
        if (curMeta && curMeta.status === "COMPLETED" && (!state.btReport || state.btReport.summary?.run_id !== state.btSelectedRunId)) {
          state.btReport = await api("/api/backtest/runs/" + encodeURIComponent(state.btSelectedRunId));
        }
      }
      const slot = document.getElementById("nl-screen-root");
      if (slot && state.screen === "backtest") {
        slot.innerHTML = renderBacktesting();
        bindScreenHandlers();
        mountBacktestCharts();
      }
    } catch (err) { if (!quiet) toast(err.message, "error"); }
  }

  async function fetchBacktestReport(runId) {
    try {
      state.btSelectedRunId = runId;
      state.btTradeChart = null;
      state.btFunnel = null;
      state.btSetupInspect = null;
      state.btSetupChart = null;
      state.btReport = await api("/api/backtest/runs/" + encodeURIComponent(runId));
      const slot = document.getElementById("nl-screen-root");
      if (slot && state.screen === "backtest") {
        slot.innerHTML = renderBacktesting();
        bindScreenHandlers();
        mountBacktestCharts();
      }
    } catch (err) { toast(err.message, "error"); }
  }

  async function fetchBacktestTradeChart(runId, positionId, tf) {
    try {
      state.btTradeChart = await api("/api/backtest/runs/" + encodeURIComponent(runId) + "/chart/" + encodeURIComponent(positionId) + "?timeframe=" + encodeURIComponent(tf || "M5"));
      const slot = document.getElementById("nl-screen-root");
      if (slot && state.screen === "backtest") {
        slot.innerHTML = renderBacktesting();
        bindScreenHandlers();
        mountBacktestCharts();
      }
    } catch (err) { toast(err.message, "error"); }
  }

  async function fetchChartData() {
    const p = state.chartParams;
    const url = "/api/charts/data?symbol=" + encodeURIComponent(p.symbol) + "&timeframe=" + encodeURIComponent(p.timeframe) + "&modality=" + encodeURIComponent(p.modality) + (p.trade_id ? "&trade_id=" + encodeURIComponent(p.trade_id) : "");
    try {
      state.chartData = await api(url);
      const slot = document.getElementById("nl-screen-root");
      if (slot && state.screen === "charts") {
        slot.innerHTML = renderCharts();
        bindScreenHandlers();
        if (window.renderFinancialChart) window.renderFinancialChart("nl-main-chart", state.chartData, state.chartOverlays);
      }
    } catch (err) { toast(err.message, "error"); }
  }

  async function fetchHistoryData() {
    const h = state.historyParams;
    const qs = new URLSearchParams({ preset: h.preset, from: h.from, to: h.to, symbol: h.symbol, modality: h.modality, direction: h.direction, result_filter: h.result_filter });
    try {
      state.historyData = await api("/api/history?" + qs.toString());
      const slot = document.getElementById("nl-screen-root");
      if (slot && state.screen === "history") {
        slot.innerHTML = renderHistory();
        bindScreenHandlers();
        if (window.renderEquityCurve) window.renderEquityCurve("nl-equity-curve", state.historyData.curve);
      }
    } catch (err) { toast(err.message, "error"); }
  }

  async function fetchComparisonsData() {
    try {
      state.compData = await api("/api/comparisons?preset=" + encodeURIComponent(state.compPreset));
      const slot = document.getElementById("nl-screen-root");
      if (slot && state.screen === "comparisons") { slot.innerHTML = renderComparisons(); bindScreenHandlers(); }
    } catch (err) { toast(err.message, "error"); }
  }

  async function fetchAuditData() {
    const a = state.auditParams;
    const qs = new URLSearchParams({ level: a.level, q: a.q });
    try {
      state.auditData = await api("/api/audit?" + qs.toString());
      const slot = document.getElementById("nl-screen-root");
      if (slot && state.screen === "audit") { slot.innerHTML = renderAudit(); bindScreenHandlers(); }
    } catch (err) { toast(err.message, "error"); }
  }

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
