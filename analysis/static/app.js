/* 技术分析模块 · 前端逻辑（无第三方依赖，Canvas 自绘） */
(function () {
  "use strict";

  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  async function api(url, opt) {
    const r = await fetch(url, opt);
    let j = {};
    try { j = await r.json(); } catch (e) { /* ignore */ }
    if (!r.ok) throw new Error(j.detail || ("HTTP " + r.status));
    return j;
  }

  const S = {
    symbols: [],
    strategies: [],
    strategy: "main",
    sym: "RB0",
    period: "1d",
    data: null,
    ind: null,
    meta: null,
    symHealth: null,
    viewStart: 0,
    viewCount: 200,
    vs: 0, vc: 0, n: 0, step: 1, padL: 8, padR: 68,
    hover: -1, mx: 0, my: 0,
    dragging: false, dragX: 0, dragY: 0, dragStart: 0, dragMoved: false,
    sub: "macd", showMA: false, showBoll: false, log: false,
    health: null, healthFilter: "", healthPeriod: "",
    jobTimer: null, raf: 0, busy: false, pendingLoad: null,
    signals: [], context: null, signalNote: "", signalSel: -1, signalOpen: true, signalHits: [],
    signalTipDX: 14, signalTipDY: null, signalTipMoved: false, signalTipDrag: false,
    focusLatestAfterLoad: false,
    showSignals: true, showLevels: true, showAi: true,
    drawings: [], tool: "cursor", drawColor: "#facc15",
    draft: null, geom: null, drawTimer: null,
    ai: null, aiLines: [], aiBusy: false,
    alertState: null, alertKnown: new Set(), alertBusy: false, alertTimer: null,
    alertAuto: true, alertWatch: false, focusAlertDate: null,
  };

  const C = {
    up: "#f34e4e", down: "#22c55e",
    grid: "#1f2633", axis: "#8a93a6", text: "#d6dce5",
    ma: { 5: "#f5a623", 10: "#3b82f6", 20: "#a855f7", 60: "#14b8a6", 120: "#94a3b8" },
  };

  function tickDigits() {
    const it = S.symbols.find((x) => x.symbol === S.sym);
    const t = Number(it && it.tick);
    if (t > 0 && t < 1) return Math.min(4, Math.ceil(-Math.log10(t) + 1e-9));
    return 0;
  }

  function fmt(v, d) {
    if (v == null || !isFinite(v)) return "—";
    const n = d == null ? (Math.abs(v) >= 1000 ? 0 : 2) : d;
    return Number(v).toLocaleString("zh-CN", { minimumFractionDigits: n, maximumFractionDigits: n });
  }

  function fmtPrice(v) {
    const d = tickDigits();
    return Number(v).toLocaleString("zh-CN", { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function toast(msg, kind) {
    const d = document.createElement("div");
    d.className = "toast " + (kind || "");
    d.textContent = msg;
    document.body.appendChild(d);
    setTimeout(() => d.remove(), 4200);
  }

  /* ---------------------------------------------------------------- 初始化 */

  async function init() {
    bindEvents();
    // 打开/刷新默认裸 K：不让浏览器恢复上次的均线/布林勾选状态
    S.showMA = false;
    S.showBoll = false;
    const maToggle = $('input[data-ind="ma"]');
    const bollToggle = $('input[data-ind="boll"]');
    if (maToggle) maToggle.checked = false;
    if (bollToggle) bollToggle.checked = false;
    // 机会标记 / 点位线同样按默认开启：避免浏览器恢复上次的未勾选状态，
    // 让用户误以为“信号和点位线被改没了”。
    S.showSignals = true;
    S.showLevels = true;
    S.showAi = true;
    const sigToggle = $("#chkSignals");
    const lvToggle = $("#chkLevels");
    const aiToggle = $("#chkAi");
    if (sigToggle) sigToggle.checked = true;
    if (lvToggle) lvToggle.checked = true;
    if (aiToggle) aiToggle.checked = true;
    try {
      const [meta, sy, st] = await Promise.all([
        api("/api/analysis/meta"),
        api("/api/analysis/symbols"),
        api("/api/analysis/strategies").catch(() => ({ items: [] })),
      ]);
      S.symbols = sy.items || [];
      S.strategies = st.items || [];
      S.sym = localStorage.getItem("fa_analysis_sym") || (S.symbols.some((x) => x.symbol === "RB0") ? "RB0" : (S.symbols[0] ? S.symbols[0].symbol : "RB0"));
      S.period = localStorage.getItem("fa_analysis_period") || "1d";
      S.strategy = localStorage.getItem("fa_analysis_strategy") || "main";
      if (S.strategies.length && !S.strategies.some((x) => x.id === S.strategy)) S.strategy = "main";
      renderSymbols();
      renderStrategies();
      $("#periodSel").value = S.period;
      updateSignalCardTitle();
      $("#badgeServer").textContent = "服务 " + (meta.server_time || "—");
      if (meta.last_update && meta.last_update.last_success) {
        $("#badgeServer").title = "最近成功更新：" + meta.last_update.last_success.ts;
      }
    } catch (e) {
      toast("初始化失败：" + e.message, "err");
    }
    await load();
    loadHealth();
    loadLog();
    S.alertAuto = localStorage.getItem("fa_analysis_alert_auto") !== "0";
    S.alertWatch = localStorage.getItem("fa_analysis_alert_watch") === "1";
    const autoAlert = $("#chkAlertAuto");
    const watchAlert = $("#chkAlertWatch");
    if (autoAlert) autoAlert.checked = S.alertAuto;
    if (watchAlert) watchAlert.checked = S.alertWatch;
    updateAlertNotifyBtn();
    loadSignalAlerts({ initial: true });
    if (S.alertTimer) clearInterval(S.alertTimer);
    S.alertTimer = setInterval(() => {
      if (S.alertAuto && document.visibilityState !== "hidden") scanSignalAlerts(false);
    }, 300000);
    if (location.hash === "#signals") {
      const b = $$(".ptab").find((x) => x.dataset.panel === "signals");
      if (b) b.click();
    }
  }

  function renderSymbols() {
    const sel = $("#symbolSel");
    sel.innerHTML = S.symbols
      .map((x) => `<option value="${esc(x.symbol)}">${esc(x.symbol)}${x.name ? " · " + esc(x.name) : ""}</option>`)
      .join("");
    if (S.symbols.some((x) => x.symbol === S.sym)) sel.value = S.sym;
  }

  function renderStrategies() {
    const sel = $("#strategySel");
    if (!sel) return;
    const items = S.strategies && S.strategies.length
      ? S.strategies
      : [{ id: "main", name: "主程序日线博弈" }, { id: "zone", name: "趋势突破 · 量仓确认" }];
    sel.innerHTML = items.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("");
    sel.value = S.strategy;
  }

  function strategyName() {
    const it = (S.strategies || []).find((x) => x.id === S.strategy);
    return it ? it.name : (S.strategy === "zone" ? "趋势突破 · 量仓确认" : "主程序日线博弈");
  }

  function updateSignalCardTitle() {
    const el = $("#signalCardTitle");
    if (el) el.textContent = S.strategy === "zone" ? "趋势突破 · 交易机会" : "主程序视角 · 交易机会";
  }

  function signalPeriodHint() {
    if (S.strategy === "zone") {
      return "趋势突破策略只在日线 / 60分钟 / 15分钟显示；日线/60m 同向，15m 顺势回踩确认。";
    }
    return "主程序日线博弈机会只在日线显示；可切换策略看 60m/15m。";
  }

  function bindEvents() {
    $("#symbolSel").addEventListener("change", (e) => {
      S.sym = e.target.value;
      localStorage.setItem("fa_analysis_sym", S.sym);
      load();
    });
    $("#strategySel").addEventListener("change", (e) => {
      S.strategy = e.target.value;
      localStorage.setItem("fa_analysis_strategy", S.strategy);
      updateSignalCardTitle();
      S.signalTipMoved = false;
      S.signalTipDX = 14;
      S.signalTipDY = null;
      const st = $("#signalTip");
      if (st) { st.dataset.i = ""; st.classList.add("hidden"); }
      load();
    });
    $("#periodSel").addEventListener("change", (e) => {
      S.period = e.target.value;
      localStorage.setItem("fa_analysis_period", S.period);
      load();
    });
    $("#btnRefresh").addEventListener("click", () => load({ refresh: true }));
    $("#btnLatestSignal").addEventListener("click", showLatestSignal);
    $("#btnUpdate").addEventListener("click", openUpdate);

    $$(".indToggles input[data-ind]").forEach((el) => {
      el.addEventListener("change", () => {
        S.showMA = $('input[data-ind="ma"]').checked;
        S.showBoll = $('input[data-ind="boll"]').checked;
        scheduleDraw();
      });
    });
    $("#subInd").addEventListener("change", (e) => { S.sub = e.target.value; scheduleDraw(); });
    $("#chkLog").addEventListener("change", (e) => { S.log = e.target.checked; scheduleDraw(); });
    $("#chkSignals").addEventListener("change", (e) => {
      S.showSignals = e.target.checked;
      const supported = S.strategy === "zone"
        ? ["1d", "60m", "15m"].includes(S.period)
        : S.period === "1d";
      if (S.showSignals && !supported) {
        toast(signalPeriodHint() + " 已保留勾选，切换周期后可见。", "warn");
      }
      scheduleDraw();
    });
    $("#chkLevels").addEventListener("change", (e) => {
      S.showLevels = e.target.checked;
      const supported = S.strategy === "zone"
        ? ["1d", "60m", "15m"].includes(S.period)
        : S.period === "1d";
      if (S.showLevels && !supported) {
        toast(signalPeriodHint() + " 已保留勾选，切换周期后可见。", "warn");
      }
      scheduleDraw();
    });
    const aiToggle = $("#chkAi");
    if (aiToggle) {
      aiToggle.addEventListener("change", (e) => {
        S.showAi = e.target.checked;
        scheduleDraw();
      });
    }
    ["btnAiDraw", "btnAiRun"].forEach((id) => {
      const b = document.getElementById(id);
      if (b) b.addEventListener("click", runAiAnalysis);
    });
    const saveAi = document.getElementById("btnAiSave");
    if (saveAi) saveAi.addEventListener("click", saveAiLines);
    const clearAi = document.getElementById("btnAiClear");
    if (clearAi) clearAi.addEventListener("click", clearAiLines);

    const btnAlertScan = $("#btnAlertScan");
    if (btnAlertScan) btnAlertScan.addEventListener("click", () => scanSignalAlerts(true));
    const btnAlertNotify = $("#btnAlertNotify");
    if (btnAlertNotify) btnAlertNotify.addEventListener("click", requestAlertNotify);
    const btnAlertRead = $("#btnAlertRead");
    if (btnAlertRead) btnAlertRead.addEventListener("click", () => markAlertsRead());
    const btnAlertClear = $("#btnAlertClear");
    if (btnAlertClear) btnAlertClear.addEventListener("click", clearReadAlerts);
    const chkAlertAuto = $("#chkAlertAuto");
    if (chkAlertAuto) {
      chkAlertAuto.addEventListener("change", (e) => {
        S.alertAuto = !!e.target.checked;
        localStorage.setItem("fa_analysis_alert_auto", S.alertAuto ? "1" : "0");
      });
    }
    const chkAlertWatch = $("#chkAlertWatch");
    if (chkAlertWatch) {
      chkAlertWatch.addEventListener("change", (e) => {
        S.alertWatch = !!e.target.checked;
        localStorage.setItem("fa_analysis_alert_watch", S.alertWatch ? "1" : "0");
      });
    }
    const alertBox = $("#alertBox");
    if (alertBox) {
      alertBox.addEventListener("click", (e) => {
        const item = e.target.closest("[data-alert-key]");
        if (item) openAlertByKey(item.dataset.alertKey);
      });
    }

    const cv = $("#chart");
    cv.style.cursor = "grab";

    cv.addEventListener("mousedown", (e) => {
      if (!S.data || e.button !== 0) return;
      const r = cv.getBoundingClientRect();
      const x = e.clientX - r.left;
      const y = e.clientY - r.top;
      if (S.tool === "cursor") {
        S.dragging = true;
        S.dragX = e.clientX;
        S.dragY = e.clientY;
        S.dragStart = S.viewStart;
        S.dragMoved = false;
        cv.style.cursor = "grabbing";
        return;
      }
      if (!S.geom) return;
      e.preventDefault();
      if (S.tool === "erase") { eraseDrawingAt(x, y); return; }
      const p = drawingPointAt(x, y);
      if (!p) return;
      if (S.tool === "hline") {
        addDrawing({ type: "hline", p1: p, p2: null, color: S.drawColor, width: 1.6 });
        saveDrawings();
        scheduleDraw();
        return;
      }
      S.draft = {
        type: S.tool, p1: p, p2: p,
        color: S.drawColor, width: 1.6,
        _x1: x, _y1: y, _x2: x, _y2: y,
      };
      scheduleDraw();
    });

    cv.addEventListener("mousemove", (e) => {
      if (!S.data) return;
      if (S.signalTipDrag) return;
      const r = cv.getBoundingClientRect();
      S.mx = e.clientX - r.left;
      S.my = e.clientY - r.top;
      if (S.draft) {
        const p = drawingPointAt(S.mx, S.my);
        if (p) {
          S.draft.p2 = p;
          S.draft._x2 = S.mx;
          S.draft._y2 = S.my;
        }
        scheduleDraw();
        return;
      }
      if (S.dragging) {
        if (!S.dragMoved && Math.hypot(e.clientX - S.dragX, e.clientY - S.dragY) > 4) {
          S.dragMoved = true;
        }
        const dx = e.clientX - S.dragX;
        const next = clamp(S.dragStart - Math.round(dx / (S.step || 1)), 0, Math.max(0, S.n - S.vc));
        if (next !== S.viewStart) { S.viewStart = next; scheduleDraw(); }
        return;
      }
      const idx = S.vs + Math.floor((S.mx - S.padL) / (S.step || 1));
      S.hover = (idx >= S.vs && idx < S.vs + S.vc) ? idx : -1;
      if (S.tool === "cursor") {
        cv.style.cursor = signalMarkerAt(S.mx, S.my) >= 0 ? "pointer" : "grab";
      }
      scheduleDraw();
    });

    cv.addEventListener("mouseleave", () => {
      S.hover = -1;
      S.dragging = false;
      cv.style.cursor = S.tool === "cursor" ? "grab" : "crosshair";
      $("#tip").classList.add("hidden");
      scheduleDraw();
    });

    window.addEventListener("mouseup", (e) => {
      if (S.draft) {
        const d = S.draft;
        S.draft = null;
        const same = d.type !== "hline" && d.p1 && d.p2 && d.p1.t === d.p2.t
          && Math.abs(d.p1.p - d.p2.p) < 1e-9;
        const tiny = d.type !== "hline" && d._x1 != null
          && Math.hypot((d._x2 || d._x1) - d._x1, (d._y2 || d._y1) - d._y1) < 4;
        if (!same && !tiny) addDrawing(d);
        saveDrawings();
        scheduleDraw();
      }
      const wasCursor = S.tool === "cursor";
      const wasDragging = S.dragging;
      const moved = S.dragMoved;
      S.dragging = false;
      let hit = -1;
      if (wasCursor && wasDragging && !moved && S.data && S.geom) {
        const r = cv.getBoundingClientRect();
        const x = e.clientX - r.left;
        const y = e.clientY - r.top;
        if (x >= 0 && x <= r.width && y >= 0 && y <= r.height) {
          hit = signalMarkerAt(x, y);
          if (hit >= 0) {
            if (S.signalSel === hit && S.signalOpen) {
              // 再点同一个三角：收起四条点位线、图例和文字提示
              S.signalOpen = false;
              S.hover = -1;
            } else {
              S.signalSel = hit;
              S.signalOpen = true;
              S.hover = -1;
            }
            $("#tip").classList.add("hidden");
            renderSignals();
            scheduleDraw();
          }
        }
      }
      S.dragMoved = false;
      cv.style.cursor = wasCursor ? (hit >= 0 ? "pointer" : "grab") : "crosshair";
    });

    let tipDrag = null;
    const sigTip = $("#signalTip");
    if (sigTip) {
      sigTip.addEventListener("mousedown", (e) => {
        if (e.button !== 0 || !S.signalOpen) return;
        const hit = (S.signalHits || []).find((h) => h.i === S.signalSel);
        if (!hit) return;
        e.preventDefault();
        e.stopPropagation();
        const left = parseFloat(sigTip.style.left) || 0;
        const top = parseFloat(sigTip.style.top) || 0;
        tipDrag = {
          x: e.clientX, y: e.clientY,
          dx: left - hit.x, dy: top - hit.y,
        };
        S.signalTipDrag = true;
        S.signalTipMoved = true;
        sigTip.classList.add("dragging");
        $("#tip").classList.add("hidden");
      });
      sigTip.addEventListener("mouseenter", () => {
        $("#tip").classList.add("hidden");
      });
      window.addEventListener("mousemove", (e) => {
        if (!tipDrag) return;
        S.signalTipDX = tipDrag.dx + (e.clientX - tipDrag.x);
        S.signalTipDY = tipDrag.dy + (e.clientY - tipDrag.y);
        updateSignalTip();
      });
      window.addEventListener("mouseup", () => {
        if (!tipDrag) return;
        tipDrag = null;
        S.signalTipDrag = false;
        sigTip.classList.remove("dragging");
      });
    }

    cv.addEventListener("wheel", (e) => {
      if (!S.data) return;
      e.preventDefault();
      const r = cv.getBoundingClientRect();
      const mx = e.clientX - r.left;
      const idx = S.vs + Math.floor((mx - S.padL) / (S.step || 1));
      const factor = e.deltaY > 0 ? 1.18 : 0.85;
      const nvc = clamp(Math.round(S.vc * factor), 20, S.n);
      const ratio = (idx - S.vs) / (S.vc || 1);
      S.viewCount = nvc;
      S.viewStart = clamp(Math.round(idx - ratio * nvc), 0, Math.max(0, S.n - nvc));
      scheduleDraw();
    }, { passive: false });
    cv.addEventListener("dblclick", () => {
      if (!S.data) return;
      S.viewCount = Math.min(S.n, S.period === "1d" ? 200 : 240);
      S.viewStart = Math.max(0, S.n - S.viewCount);
      scheduleDraw();
    });
    window.addEventListener("resize", scheduleDraw);

    $$("#drawBar [data-tool]").forEach((b) => {
      b.addEventListener("click", () => setDrawTool(b.dataset.tool));
    });
    $$("#drawBar .swatch").forEach((b) => {
      b.addEventListener("click", () => {
        S.drawColor = b.dataset.color || "#facc15";
        $$("#drawBar .swatch").forEach((x) => x.classList.toggle("active", x === b));
      });
    });
    $("#btnUndoDraw").addEventListener("click", () => {
      if (!S.drawings.length) { toast("当前没有画线", "err"); return; }
      S.drawings.pop();
      saveDrawings();
      scheduleDraw();
    });
    $("#btnClearDraw").addEventListener("click", () => {
      if (!S.drawings.length) return;
      if (!confirm("清空当前品种 / 周期的所有画线？")) return;
      S.drawings = [];
      saveDrawings();
      scheduleDraw();
    });
    window.addEventListener("keydown", (e) => {
      const tag = (e.target && e.target.tagName ? e.target.tagName : "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select" || (e.target && e.target.isContentEditable)) {
        return;
      }
      if (e.key === "Escape") {
        S.draft = null;
        setDrawTool("cursor");
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z" && S.data) {
        if (S.drawings.length) {
          e.preventDefault();
          S.drawings.pop();
          saveDrawings();
          scheduleDraw();
        }
      }
    });

    $("#signalTable tbody").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-i]");
      if (!tr) return;
      focusSignal(Number(tr.dataset.i));
    });
    $("#signalBox").addEventListener("click", (e) => {
      const sp = e.target.closest("[data-switch-period]");
      if (sp) { switchToPeriod(sp.dataset.switchPeriod); return; }
      if (e.target.closest("[data-switch-daily]")) { switchToDaily(); return; }
      const b = e.target.closest("[data-focus]");
      if (b) focusSignal(Number(b.dataset.focus));
    });
    $("#signalNote").addEventListener("click", (e) => {
      const sp = e.target.closest("[data-switch-period]");
      if (sp) { switchToPeriod(sp.dataset.switchPeriod); return; }
      if (e.target.closest("[data-switch-daily]")) switchToDaily();
    });

    $$(".ptab").forEach((b) => b.addEventListener("click", () => {
      $$(".ptab").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      $$(".pbody").forEach((p) => p.classList.add("hidden"));
      $("#panel-" + b.dataset.panel).classList.remove("hidden");
    }));
    $("#healthFilter").addEventListener("input", (e) => { S.healthFilter = e.target.value.trim().toUpperCase(); renderHealthTable(); });
    $("#healthPeriod").addEventListener("change", (e) => { S.healthPeriod = e.target.value; renderHealthTable(); });
    $("#healthTable tbody").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-symbol]");
      if (!tr) return;
      S.sym = tr.dataset.symbol;
      S.period = tr.dataset.period || "1d";
      localStorage.setItem("fa_analysis_sym", S.sym);
      localStorage.setItem("fa_analysis_period", S.period);
      $("#symbolSel").value = S.sym;
      $("#periodSel").value = S.period;
      window.scrollTo({ top: 0, behavior: "smooth" });
      load();
    });

    $("#btnCloseUpdate").addEventListener("click", closeUpdate);
    $("#btnCancelUpdate").addEventListener("click", closeUpdate);
    $("#updateMask").addEventListener("click", (e) => { if (e.target.id === "updateMask") closeUpdate(); });
    $("#btnStartUpdate").addEventListener("click", startUpdate);

    setDrawTool("cursor");
  }

  /* ---------------------------------------------------------------- 数据加载 */

  async function load(opts) {
    const refresh = !!(opts && opts.refresh);
    if (S.busy) {
      // 加载中又有新的刷新请求（切换品种/周期、更新完成等）：
      // 记下来，等当前请求结束后再跑一次，避免静默丢掉刷新。
      S.pendingLoad = opts || {};
      return;
    }
    S.busy = true;
    setButtons(false);
    const sym = S.sym, per = S.period, strategy = S.strategy;
    try {
      const url = `/api/analysis/bars/${encodeURIComponent(sym)}?period=${encodeURIComponent(per)}&strategy=${encodeURIComponent(strategy)}&limit=1200&fill=1&refresh=${refresh ? 1 : 0}`;
      const drawUrl = `/api/analysis/drawings/${encodeURIComponent(sym)}?period=${encodeURIComponent(per)}`;
      const [d, h, dr] = await Promise.all([
        api(url),
        api(`/api/analysis/health/${encodeURIComponent(sym)}`).catch(() => null),
        api(drawUrl).catch(() => ({ items: [] })),
      ]);
      if (sym !== S.sym || per !== S.period || strategy !== S.strategy) {
        // 请求期间用户切了品种/周期/策略：丢弃这份旧结果，并安排一次新加载。
        S.pendingLoad = S.pendingLoad || {};
        return;
      }
      S.data = d;
      S.ind = d.indicators || {};
      S.meta = d.meta || {};
      S.symHealth = h;
      S.drawings = (dr && dr.items) || [];
      S.ai = null;
      S.aiLines = [];
      S.signals = d.signals || [];
      S.context = d.context || null;
      S.signalNote = d.signal_note || "";
      S.signalSel = S.signals.length ? S.signals[S.signals.length - 1].i : -1;
      S.signalOpen = S.signals.length > 0;
      const st = $("#signalTip");
      if (st) { st.dataset.i = ""; st.classList.add("hidden"); }
      S.draft = null;
      const n = d.bars.length;
      S.viewCount = Math.min(n, per === "1d" ? 200 : 240);
      S.viewStart = Math.max(0, n - S.viewCount);
      S.hover = -1;
      renderHead();
      renderSide();
      renderSignals();
      renderAi();
      renderBadges();
      draw();
      if (S.focusAlertDate) {
        const targetDate = S.focusAlertDate;
        S.focusAlertDate = null;
        const hit = (S.signals || []).find((x) => x.d === targetDate);
        if (hit) {
          focusSignal(hit.i);
        } else {
          toast(`已切到 ${S.sym} ${S.period}，但当前窗口没有找到 ${targetDate} 的信号`, "warn");
        }
      } else if (S.focusLatestAfterLoad) {
        S.focusLatestAfterLoad = false;
        const latest = S.signals[S.signals.length - 1];
        if (latest) focusSignal(latest.i);
      }
    } catch (e) {
      S.data = null; S.ind = null; S.meta = null;
      S.signals = []; S.context = null; S.drawings = []; S.signalNote = ""; S.signalSel = -1; S.signalOpen = false;
      S.ai = null; S.aiLines = []; renderAi();
      $("#hLast").textContent = "—";
      $("#hChg").textContent = "";
      $("#hSym").textContent = sym;
      $("#indTable").innerHTML = `<div class="k">错误</div><div class="v">${esc(e.message)}</div>`;
      $("#badgeData").textContent = "数据 —";
      $("#badgeData").className = "badge err";
      $("#badgeStale").textContent = "—";
      $("#badgeStale").className = "badge";
      $("#badgeFill").textContent = "—";
      $("#badgeFill").className = "badge";
      renderSignals();
      draw();
      toast(e.message, "err");
    } finally {
      S.busy = false;
      setButtons(true);
      if (S.pendingLoad) {
        const pending = S.pendingLoad;
        S.pendingLoad = null;
        load(pending);
      }
    }
  }

  function setButtons(on) {
    $("#btnRefresh").disabled = !on;
    $("#btnUpdate").disabled = !on;
  }

  /* ---------------------------------------------------------------- 信号提醒 */

  function parseStampMs(s) {
    if (!s) return 0;
    const t = Date.parse(String(s).replace(" ", "T"));
    return isFinite(t) ? t : 0;
  }

  function updateAlertNotifyBtn() {
    const b = $("#btnAlertNotify");
    if (!b) return;
    if (!("Notification" in window)) {
      b.textContent = "浏览器不支持通知";
      b.disabled = true;
      return;
    }
    const p = Notification.permission;
    b.textContent = p === "granted" ? "通知已开启" : (p === "denied" ? "通知被拒绝" : "开启通知");
    b.disabled = p === "denied";
  }

  async function requestAlertNotify() {
    if (!("Notification" in window)) { toast("当前浏览器不支持系统通知", "warn"); return; }
    if (Notification.permission === "granted") { toast("浏览器通知已开启", "ok"); return; }
    if (Notification.permission === "denied") {
      toast("浏览器已拒绝通知，请在站点设置中允许后再试", "warn");
      return;
    }
    try {
      const p = await Notification.requestPermission();
      updateAlertNotifyBtn();
      if (p === "granted") {
        toast("已开启浏览器通知；有新信号时会弹出提示", "ok");
        try {
          new Notification("技术分析信号提醒", { body: "通知已开启，发现新信号时会在这里提醒。" });
        } catch (e) { /* ignore */ }
      } else {
        toast("未授权浏览器通知，仍会在页面内显示提醒", "warn");
      }
    } catch (e) {
      toast("开启通知失败：" + e.message, "err");
    }
  }

  function alertPayloadText(a) {
    const dir = a.dir === "long" ? "多" : "空";
    return `${a.symbol}${a.name ? " " + a.name : ""} · ${a.period_label || a.period} · ${dir} · ${a.label || ""} · 入场 ${fmt(a.entry)} / 止损 ${fmt(a.stop)}`;
  }

  function notifyNewAlerts(keys) {
    const state = S.alertState;
    if (!state || !keys || !keys.length) return;
    const byKey = new Map((state.alerts || []).map((a) => [a.key, a]));
    const fresh = keys.map((k) => byKey.get(k)).filter(Boolean);
    if (!fresh.length) return;
    toast(`发现 ${fresh.length} 条新信号提醒：${fresh.slice(0, 2).map((a) => `${a.symbol} ${a.dir === "long" ? "多" : "空"}`).join("、")}`, "ok");
    if ("Notification" in window && Notification.permission === "granted") {
      fresh.slice(0, 3).forEach((a) => {
        try {
          new Notification("技术分析信号提醒", {
            body: alertPayloadText(a),
            tag: "fa-alert-" + a.key,
            silent: false,
          });
        } catch (e) { /* ignore */ }
      });
    }
  }

  function renderAlertBox() {
    const box = $("#alertBox");
    if (!box) return;
    const state = S.alertState;
    const alerts = (state && state.alerts) || [];
    const unread = alerts.filter((a) => !a.read).length;
    const badge = $("#alertUnread");
    if (badge) {
      badge.textContent = String(unread);
      badge.classList.toggle("hidden", unread <= 0);
    }
    const meta = $("#alertMeta");
    if (meta) {
      if (!state || !state.updated_at) {
        meta.textContent = "尚未扫描；点“扫描最新信号”开始。";
      } else {
        const bits = [
          "更新 " + state.updated_at,
          "数据至 " + (state.data_end || "—"),
          `扫描 ${state.scanned || 0}`,
          `命中 ${state.found || 0}`,
          `新增 ${state.new || 0}`,
        ];
        if (state.skipped_stale) bits.push(`跳过陈旧 ${state.skipped_stale}`);
        meta.innerHTML = esc(bits.join(" · ")) +
          ((state.errors && state.errors.length)
            ? `<br><span class="up">部分失败 ${state.errors.length} 条：${esc(state.errors[0])}</span>`
            : "");
      }
    }
    if (!alerts.length) {
      box.innerHTML = `<div class="hint">暂无提醒。只提醒日线/15m 最近 N 根内、尚未走完且通过质量闸门的机会；可在上方勾选“含观察”。</div>`;
      return;
    }
    const sorted = alerts.slice().sort((a, b) => {
      if (!!a.read !== !!b.read) return a.read ? 1 : -1;
      return String(b.first_seen || "").localeCompare(String(a.first_seen || ""));
    });
    const shown = sorted.slice(0, 12);
    box.innerHTML = shown.map((a) => {
      const dir = a.dir === "long" ? "long" : "short";
      const unreadCls = a.read ? "" : " unread";
      const gradeCls = a.grade === "A" ? "gA" : "gB";
      const note = a.executable
        ? `质量闸门通过${a.quality_note ? "：" + a.quality_note : ""}`
        : (a.watch_reason || a.quality_note || "观察");
      return `<div class="alertItem${unreadCls}" data-alert-key="${esc(a.key)}" title="点击切换并定位到该信号">
        <div class="alertTop">
          <span class="sigTag ${dir}">${a.dir === "long" ? "多" : "空"}</span>
          <b>${esc(a.symbol)}${a.name ? " · " + esc(a.name) : ""}</b>
          <span class="muted">${esc(a.period_label || a.period || "")}</span>
          <span class="sigTag ${gradeCls}">${esc(a.grade || "")}级</span>
          ${a.executable ? "" : `<span class="sigTag">观察</span>`}
          ${a.read ? "" : `<span class="alertDot"></span>`}
        </div>
        <div class="alertSub">${esc(a.date || "")} · ${esc(a.label || "")} · 入场 <b>${fmt(a.entry)}</b> · 止损 <b>${fmt(a.stop)}</b> · TP1 <b>${fmt(a.tp1)}</b></div>
        <div class="alertSub">${esc(note)}</div>
      </div>`;
    }).join("") + (sorted.length > shown.length
      ? `<div class="hint">还有 ${sorted.length - shown.length} 条，点“全部已读”或“清除已读”整理。</div>`
      : "");
  }

  async function loadSignalAlerts(opts) {
    try {
      const state = await api("/api/analysis/signal-alerts");
      S.alertState = state;
      if (opts && opts.initial) {
        S.alertKnown = new Set((state.alerts || []).map((a) => a.key));
      }
      renderAlertBox();
      if (opts && opts.initial) {
        const unread = (state.alerts || []).filter((a) => !a.read).length;
        if (unread) toast(`有 ${unread} 条未读信号提醒`, "warn");
      }
      const stale = !state.updated_at || (Date.now() - parseStampMs(state.updated_at) > 300000);
      if (opts && opts.initial && stale && !S.alertBusy) {
        scanSignalAlerts(false, true);
      }
    } catch (e) {
      const box = $("#alertBox");
      if (box) box.innerHTML = `<div class="hint">读取提醒失败：${esc(e.message)}</div>`;
    }
  }

  async function scanSignalAlerts(manual, silent) {
    if (S.alertBusy) return;
    S.alertBusy = true;
    const btn = $("#btnAlertScan");
    const oldTxt = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "扫描中…"; }
    try {
      const state = await api("/api/analysis/signal-alerts/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ include_watch: !!S.alertWatch }),
      });
      S.alertState = state;
      const keys = Array.isArray(state.new_keys) ? state.new_keys : [];
      S.alertKnown = new Set([...(S.alertKnown || []), ...(state.alerts || []).map((a) => a.key)]);
      renderAlertBox();
      if (!silent) notifyNewAlerts(keys);
      if (manual && !keys.length) {
        toast(`扫描完成：命中 ${state.found || 0} 条，暂无新信号`, "ok");
      }
    } catch (e) {
      toast("扫描信号失败：" + e.message, "err");
    } finally {
      S.alertBusy = false;
      if (btn) { btn.disabled = false; btn.textContent = oldTxt || "扫描最新信号"; }
    }
  }

  async function markAlertsRead(keys) {
    try {
      const body = keys && keys.length ? { keys } : {};
      const state = await api("/api/analysis/signal-alerts/read", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      S.alertState = state;
      renderAlertBox();
    } catch (e) {
      toast("标记已读失败：" + e.message, "err");
    }
  }

  async function clearReadAlerts() {
    try {
      const state = await api("/api/analysis/signal-alerts/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ all: false }),
      });
      S.alertState = state;
      renderAlertBox();
    } catch (e) {
      toast("清除已读失败：" + e.message, "err");
    }
  }

  function openAlertByKey(key) {
    const state = S.alertState;
    const a = state && (state.alerts || []).find((x) => x.key === key);
    if (!a) return;
    if (!a.read) {
      a.read = true;
      renderAlertBox();
      markAlertsRead([key]);
    }
    S.strategy = "zone";
    localStorage.setItem("fa_analysis_strategy", S.strategy);
    const stSel = $("#strategySel");
    if (stSel) stSel.value = S.strategy;
    updateSignalCardTitle();
    S.sym = a.symbol;
    S.period = a.period;
    localStorage.setItem("fa_analysis_sym", S.sym);
    localStorage.setItem("fa_analysis_period", S.period);
    const symSel = $("#symbolSel");
    if (symSel) symSel.value = S.sym;
    const perSel = $("#periodSel");
    if (perSel) perSel.value = S.period;
    S.focusAlertDate = a.date;
    S.focusLatestAfterLoad = false;
    load();
  }

  /* ---------------------------------------------------------------- 侧栏 */

  function renderHead() {
    if (!S.data) return;
    const bars = S.data.bars;
    const b = bars[bars.length - 1];
    const p = bars[bars.length - 2] || b;
    const chg = p.c ? (b.c / p.c - 1) * 100 : null;
    $("#hSym").textContent = S.sym + (S.data.name ? " · " + S.data.name : "");
    $("#hLast").textContent = fmtPrice(b.c);
    $("#hLast").className = "last " + (chg > 0 ? "up" : chg < 0 ? "down" : "");
    $("#hChg").textContent = chg == null ? "" : (chg >= 0 ? "+" : "") + chg.toFixed(2) + "%";
    $("#hChg").className = "chg " + (chg > 0 ? "up" : chg < 0 ? "down" : "");
  }

  function renderSide() {
    if (!S.data) return;
    const i = S.data.bars.length - 1;
    const g = (k) => (S.ind[k] ? S.ind[k][i] : null);
    const rows = [
      ["MA5", g("ma5")], ["MA10", g("ma10")], ["MA20", g("ma20")], ["MA60", g("ma60")],
      ["BOLL 上", g("boll_up")], ["BOLL 中", g("boll_mid")], ["BOLL 下", g("boll_low")],
      ["MACD DIF", g("macd_dif")], ["MACD DEA", g("macd_dea")], ["MACD 柱", g("macd_hist")],
      ["RSI6", g("rsi6")], ["RSI12", g("rsi12")], ["RSI24", g("rsi24")],
      ["KDJ K", g("kdj_k")], ["KDJ D", g("kdj_d")], ["KDJ J", g("kdj_j")],
      ["ATR14", g("atr14")], ["量 MA5", g("vma5")], ["量 MA10", g("vma10")],
      ["持仓量", g("oi")], ["持仓变化", g("oi_chg")],
    ];
    $("#indTable").innerHTML = rows.map(([k, v]) => {
      const d = /MA|BOLL|ATR/.test(k) ? tickDigits() : (Math.abs(v || 0) >= 1000 ? 0 : 2);
      return `<div class="k">${k}</div><div class="v">${fmt(v, d)}</div>`;
    }).join("");

    const m = S.data.meta || {};
    const f = m.fetch || {};
    const spec = S.symbols.find((x) => x.symbol === S.sym) || {};
    const fillTxt = f.appended ? `+${f.appended} 根` : (f.skipped ? (f.reason || "已最新") : "—");
    const info = [
      ["总根数", Number(m.total_rows || 0).toLocaleString()],
      ["区间", `${m.start || "—"} ~ ${m.end || "—"}`],
      ["落后市场", m.stale_days == null ? "—" : m.stale_days + " 天"],
      ["本次补齐", fillTxt],
      ["抓取耗时", f.duration_ms ? f.duration_ms + " ms" : "—"],
      ["合约乘数", spec.multiplier == null ? "—" : spec.multiplier],
      ["最小变动", spec.tick == null ? "—" : spec.tick],
      ["保证金率", spec.margin == null ? "—" : (Number(spec.margin) * 100).toFixed(1) + "%"],
      ["生成时间", m.generated_at || "—"],
    ];
    if (f.error) info.push(["补齐错误", f.error]);
    $("#dataInfo").innerHTML = info.map(([k, v]) =>
      `<div class="k">${k}</div><div class="v ${k === "补齐错误" ? "down" : ""}">${esc(v)}</div>`
    ).join("");

    const q = S.data.quality || {};
    const h = S.symHealth || {};
    const lastGap = (h.gaps && h.gaps.length) ? h.gaps[h.gaps.length - 1] : null;
    const qrows = [
      ["重复时间戳", q.dup],
      ["零成交量", q.zero_volume],
      ["跳空≥2%", q.gap_events],
      ["价格异常", q.outliers],
      ["缺失交易日", h.ok ? h.missing_count : "—"],
      ["最近跳空", lastGap ? `${lastGap.date} (${lastGap.gap_pct}%)` : "—"],
      ["5m 日均根数", h.bars_per_day_5m ? median(Object.values(h.bars_per_day_5m)) : "—"],
    ];
    $("#quality").innerHTML = qrows.map(([k, v]) =>
      `<div class="k">${k}</div><div class="v">${esc(v)}</div>`
    ).join("");
  }

  function median(arr) {
    if (!arr.length) return "—";
    const a = arr.slice().sort((x, y) => x - y);
    return a[Math.floor(a.length / 2)];
  }

  function renderBadges() {
    const m = (S.data && S.data.meta) || {};
    const f = m.fetch || {};
    $("#badgeData").textContent = `数据 ${m.start || "—"} ~ ${m.end || "—"}`;
    $("#badgeData").className = "badge";
    if (m.stale_days > 0) {
      $("#badgeStale").textContent = `落后市场 ${m.stale_days} 天`;
      $("#badgeStale").className = "badge warn";
    } else {
      $("#badgeStale").textContent = "已是最新";
      $("#badgeStale").className = "badge ok";
    }
    if (f.error) {
      $("#badgeFill").textContent = "补齐失败：" + f.error.slice(0, 40);
      $("#badgeFill").className = "badge err";
    } else if (f.appended) {
      $("#badgeFill").textContent = `本次补齐 +${f.appended} 根`;
      $("#badgeFill").className = "badge ok";
    } else {
      $("#badgeFill").textContent = "无需补齐";
      $("#badgeFill").className = "badge";
    }
  }

  /* ---------------------------------------------------------------- 绘图 */

  function scheduleDraw() {
    if (S.raf) return;
    S.raf = requestAnimationFrame(() => { S.raf = 0; draw(); });
  }

  function draw() {
    const cv = $("#chart");
    if (!cv) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = cv.getBoundingClientRect();
    const W = Math.max(320, rect.width);
    const H = Math.max(320, rect.height);
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) {
      cv.width = Math.round(W * dpr);
      cv.height = Math.round(H * dpr);
    }
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);

    if (!S.data || !S.data.bars || !S.data.bars.length) {
      S.geom = null;
      S.signalHits = [];
      updateSignalTip();
      ctx.fillStyle = C.axis;
      ctx.font = "13px 'Microsoft YaHei', sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.fillText("暂无数据（可点右上角“更新数据”抓取）", 18, 22);
      $("#tip").classList.add("hidden");
      return;
    }

    const bars = S.data.bars;
    const ind = S.ind || {};
    const n = bars.length;
    const vc = clamp(Math.round(S.viewCount || 200), 20, n);
    const vs = clamp(Math.round(S.viewStart || 0), 0, Math.max(0, n - vc));
    S.vs = vs; S.vc = vc; S.n = n;
    S.viewStart = vs; S.viewCount = vc;

    const padL = 8, padR = 68, padT = 10, axisH = 20, gap = 10;
    S.padL = padL; S.padR = padR;
    const plotW = W - padL - padR;
    const usableH = H - padT - axisH - gap * 2;
    const priceH = usableH * 0.60;
    const volH = usableH * 0.15;
    const subH = usableH * 0.25;
    const pTop = padT, pBot = pTop + priceH;
    const vTop = pBot + gap, vBot = vTop + volH;
    const sTop = vBot + gap, sBot = sTop + subH;

    const view = bars.slice(vs, vs + vc);
    const step = plotW / vc;
    S.step = step;
    const xAt = (i) => padL + (i - vs + 0.5) * step;

    // ---- 价格范围
    let lo = Infinity, hi = -Infinity;
    for (const b of view) {
      if (b.l != null) lo = Math.min(lo, b.l);
      if (b.h != null) hi = Math.max(hi, b.h);
    }
    if (S.showMA) {
      for (const k of [5, 10, 20, 60, 120]) {
        const a = ind["ma" + k];
        if (!a) continue;
        for (let i = vs; i < vs + vc; i++) {
          const v = a[i];
          if (v != null && isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
        }
      }
    }
    if (S.showBoll) {
      for (const k of ["boll_up", "boll_low"]) {
        const a = ind[k];
        if (!a) continue;
        for (let i = vs; i < vs + vc; i++) {
          const v = a[i];
          if (v != null && isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
        }
      }
    }
    // 让当前选中信号的入场/止损/止盈都落在可视价格区内
    if (S.showLevels && S.signalOpen && S.signals && S.signals.length) {
      const ls = S.signals.find((x) => x.i === S.signalSel) || S.signals[S.signals.length - 1];
      if (ls && ls.i >= vs && ls.i < vs + vc) {
        for (const v of [ls.entry, ls.stop, ls.tp1, ls.tp2]) {
          if (v != null && isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
        }
      }
    }
    if (!isFinite(lo) || !isFinite(hi)) { lo = 0; hi = 1; }
    if (hi <= lo) hi = lo + 1;
    const pPad = (hi - lo) * 0.055 || 1;
    lo -= pPad; hi += pPad;
    const useLog = S.log && lo > 0;

    const yPrice = (v) => {
      if (useLog) {
        const a = Math.log(lo), b = Math.log(hi);
        return pBot - (Math.log(Math.max(v, 1e-9)) - a) / (b - a) * (pBot - pTop);
      }
      return pBot - (v - lo) / (hi - lo) * (pBot - pTop);
    };
    const invPrice = (py) => {
      const t = (pBot - py) / (pBot - pTop);
      if (useLog) return Math.exp(Math.log(lo) + t * (Math.log(hi) - Math.log(lo)));
      return lo + t * (hi - lo);
    };

    // 供画线 / 信号图层复用同一套坐标变换
    S.geom = { padL, plotW, pTop, pBot, vs, vc, step, xAt, yPrice, invPrice, useLog };

    // ---- 网格 + 价格轴
    ctx.font = "11px 'Microsoft YaHei', sans-serif";
    ctx.textBaseline = "middle";
    for (let g = 0; g <= 4; g++) {
      const t = g / 4;
      const y = pBot - t * (pBot - pTop);
      const v = useLog
        ? Math.exp(Math.log(lo) + t * (Math.log(hi) - Math.log(lo)))
        : lo + t * (hi - lo);
      ctx.strokeStyle = C.grid;
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + plotW, y); ctx.stroke();
      ctx.fillStyle = C.axis;
      ctx.textAlign = "left";
      ctx.fillText(fmtPrice(v), padL + plotW + 6, y);
    }

    // ---- K 线
    const bw = Math.max(1, Math.min(13, step * 0.64));
    for (let k = 0; k < view.length; k++) {
      const b = view[k];
      if (b.o == null || b.c == null) continue;
      const x = xAt(vs + k);
      const up = b.c >= b.o;
      const color = up ? C.up : C.down;
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = 1;
      if (b.h != null && b.l != null && step > 2) {
        ctx.beginPath();
        ctx.moveTo(x, yPrice(b.h));
        ctx.lineTo(x, yPrice(b.l));
        ctx.stroke();
      }
      const yo = yPrice(b.o), yc = yPrice(b.c);
      const top = Math.min(yo, yc);
      const hgt = Math.max(1, Math.abs(yc - yo));
      ctx.fillRect(x - bw / 2, top, bw, hgt);
    }

    const drawLine = (arr, color, width, dash) => {
      if (!arr) return;
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = width || 1.2;
      if (dash) ctx.setLineDash(dash);
      ctx.beginPath();
      let started = false;
      for (let i = vs; i < vs + vc; i++) {
        const v = arr[i];
        if (v == null || !isFinite(v)) { started = false; continue; }
        const px = xAt(i), py = yPrice(v);
        if (!started) { ctx.moveTo(px, py); started = true; }
        else ctx.lineTo(px, py);
      }
      ctx.stroke();
      ctx.restore();
    };

    // ---- 均线 / 布林
    if (S.showMA) {
      for (const k of [5, 10, 20, 60, 120]) drawLine(ind["ma" + k], C.ma[k], k >= 60 ? 1.1 : 1.3);
    }
    if (S.showBoll) {
      drawLine(ind.boll_up, "#64748b", 1, [4, 3]);
      drawLine(ind.boll_mid, "#64748b", 1.1);
      drawLine(ind.boll_low, "#64748b", 1, [4, 3]);
    }

    // ---- AI 线、用户画线 + 主程序机会标记（都裁剪在价格区内）
    drawAiLayer(ctx);
    drawUserLayer(ctx);
    drawSignalLayer(ctx);
    updateSignalTip();

    // ---- 成交量
    let vmax = 0;
    for (const b of view) vmax = Math.max(vmax, b.v || 0);
    if (vmax <= 0) vmax = 1;
    for (let k = 0; k < view.length; k++) {
      const b = view[k];
      const x = xAt(vs + k);
      const hgt = ((b.v || 0) / vmax) * (volH - 4);
      ctx.fillStyle = (b.c >= b.o ? "rgba(243,78,78,.62)" : "rgba(34,197,94,.62)");
      ctx.fillRect(x - bw / 2, vBot - hgt, bw, hgt);
    }
    ctx.fillStyle = C.axis;
    ctx.textAlign = "left";
    ctx.fillText("VOL", padL + 2, vTop + 6);
    ctx.textAlign = "right";
    ctx.fillText(fmt(vmax, 0), padL + plotW, vTop + 6);

    // ---- 副图
    ctx.textAlign = "left";
    if (S.sub === "macd") {
      const dif = ind.macd_dif || [], dea = ind.macd_dea || [], hist = ind.macd_hist || [];
      let m = 0;
      for (let i = vs; i < vs + vc; i++) {
        m = Math.max(m, Math.abs(dif[i] || 0), Math.abs(dea[i] || 0), Math.abs(hist[i] || 0));
      }
      if (m <= 0) m = 1;
      const zero = (sTop + sBot) / 2;
      const amp = (sBot - sTop) / 2 * 0.88;
      const yM = (v) => zero - (v / m) * amp;
      ctx.strokeStyle = C.grid;
      ctx.beginPath(); ctx.moveTo(padL, zero); ctx.lineTo(padL + plotW, zero); ctx.stroke();
      for (let i = vs; i < vs + vc; i++) {
        const v = hist[i];
        if (v == null) continue;
        const x = xAt(i);
        const y = yM(v);
        ctx.fillStyle = v >= 0 ? "rgba(243,78,78,.72)" : "rgba(34,197,94,.72)";
        ctx.fillRect(x - bw / 2, Math.min(zero, y), bw, Math.max(1, Math.abs(y - zero)));
      }
      ctx.save(); ctx.strokeStyle = "#f5a623"; ctx.lineWidth = 1.2; ctx.beginPath();
      let st = false;
      for (let i = vs; i < vs + vc; i++) {
        const v = dif[i]; if (v == null) { st = false; continue; }
        const px = xAt(i), py = yM(v);
        if (!st) { ctx.moveTo(px, py); st = true; } else ctx.lineTo(px, py);
      }
      ctx.stroke();
      ctx.strokeStyle = "#3b82f6"; ctx.beginPath(); st = false;
      for (let i = vs; i < vs + vc; i++) {
        const v = dea[i]; if (v == null) { st = false; continue; }
        const px = xAt(i), py = yM(v);
        if (!st) { ctx.moveTo(px, py); st = true; } else ctx.lineTo(px, py);
      }
      ctx.stroke(); ctx.restore();
      ctx.fillStyle = C.axis;
      ctx.fillText("MACD(12,26,9)", padL + 2, sTop + 6);
      ctx.fillText(fmt(m, 2), padL + plotW + 6, sTop + 6);
      ctx.fillText(fmt(-m, 2), padL + plotW + 6, sBot - 6);
    } else if (S.sub === "rsi") {
      const yR = (v) => sBot - (clamp(v, 0, 100) / 100) * (sBot - sTop);
      ctx.strokeStyle = C.grid;
      [30, 50, 70].forEach((lv) => {
        ctx.save();
        if (lv !== 50) ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(padL, yR(lv)); ctx.lineTo(padL + plotW, yR(lv)); ctx.stroke();
        ctx.restore();
      });
      ctx.fillStyle = C.axis;
      ctx.fillText("30", padL + plotW + 6, yR(30));
      ctx.fillText("70", padL + plotW + 6, yR(70));
      const lines = [["rsi6", "#f5a623"], ["rsi12", "#3b82f6"], ["rsi24", "#a855f7"]];
      for (const [k, col] of lines) {
        const a = ind[k]; if (!a) continue;
        ctx.strokeStyle = col; ctx.lineWidth = 1.2; ctx.beginPath();
        let st = false;
        for (let i = vs; i < vs + vc; i++) {
          const v = a[i]; if (v == null) { st = false; continue; }
          const px = xAt(i), py = yR(v);
          if (!st) { ctx.moveTo(px, py); st = true; } else ctx.lineTo(px, py);
        }
        ctx.stroke();
      }
      ctx.fillStyle = C.axis;
      ctx.textAlign = "left";
      ctx.fillText("RSI(6,12,24)", padL + 2, sTop + 6);
    } else {
      const K = ind.kdj_k || [], D = ind.kdj_d || [], J = ind.kdj_j || [];
      let mn = Infinity, mx = -Infinity;
      for (let i = vs; i < vs + vc; i++) {
        [K[i], D[i], J[i]].forEach((v) => {
          if (v != null && isFinite(v)) { mn = Math.min(mn, v); mx = Math.max(mx, v); }
        });
      }
      if (!isFinite(mn) || !isFinite(mx)) { mn = 0; mx = 100; }
      if (mx <= mn) mx = mn + 1;
      const yK = (v) => sBot - (v - mn) / (mx - mn) * (sBot - sTop);
      ctx.strokeStyle = C.grid;
      [20, 80].forEach((lv) => {
        if (lv < mn || lv > mx) return;
        ctx.save(); ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(padL, yK(lv)); ctx.lineTo(padL + plotW, yK(lv)); ctx.stroke();
        ctx.restore();
      });
      const lines = [[K, "#f5a623"], [D, "#3b82f6"], [J, "#a855f7"]];
      for (const [a, col] of lines) {
        ctx.strokeStyle = col; ctx.lineWidth = 1.2; ctx.beginPath();
        let st = false;
        for (let i = vs; i < vs + vc; i++) {
          const v = a[i]; if (v == null) { st = false; continue; }
          const px = xAt(i), py = yK(v);
          if (!st) { ctx.moveTo(px, py); st = true; } else ctx.lineTo(px, py);
        }
        ctx.stroke();
      }
      ctx.fillStyle = C.axis;
      ctx.textAlign = "left";
      ctx.fillText("KDJ(9,3,3)", padL + 2, sTop + 6);
      ctx.textAlign = "right";
      ctx.fillText(fmt(mx, 0), padL + plotW, sTop + 6);
      ctx.fillText(fmt(mn, 0), padL + plotW, sBot - 6);
    }

    // ---- 时间轴
    ctx.fillStyle = C.axis;
    ctx.textBaseline = "top";
    for (let k = 0; k < 5; k++) {
      const idx = vs + Math.round((vc - 1) * k / 4);
      const b = bars[idx];
      if (!b) continue;
      const label = S.period === "1d" ? b.d.slice(5) : b.d.slice(5, 16);
      ctx.textAlign = k === 0 ? "left" : k === 4 ? "right" : "center";
      const px = k === 0 ? padL : k === 4 ? padL + plotW : xAt(idx);
      ctx.fillText(label, px, sBot + 4);
    }

    // ---- 十字光标 + tooltip
    if (S.hover >= vs && S.hover < vs + vc) {
      const x = xAt(S.hover);
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = "#5b6478";
      ctx.beginPath(); ctx.moveTo(x, pTop); ctx.lineTo(x, sBot); ctx.stroke();
      if (S.my >= pTop && S.my <= pBot) {
        ctx.beginPath(); ctx.moveTo(padL, S.my); ctx.lineTo(padL + plotW, S.my); ctx.stroke();
        const v = invPrice(S.my);
        const txt = fmtPrice(v);
        ctx.setLineDash([]);
        ctx.fillStyle = "#2b3245";
        ctx.fillRect(padL + plotW + 2, S.my - 9, padR - 4, 18);
        ctx.fillStyle = "#fff";
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(txt, padL + plotW + 6, S.my);
      }
      ctx.restore();
      renderTip();
    } else {
      $("#tip").classList.add("hidden");
    }
  }

  function renderTip() {
    const tip = $("#tip");
    if (!S.data || S.hover < 0) { tip.classList.add("hidden"); return; }
    const bars = S.data.bars;
    const b = bars[S.hover];
    if (!b) { tip.classList.add("hidden"); return; }
    const p = bars[S.hover - 1];
    const chg = p && p.c ? (b.c / p.c - 1) * 100 : null;
    const d = tickDigits();
    const rows = [
      ["开", fmt(b.o, d)], ["高", fmt(b.h, d)], ["低", fmt(b.l, d)], ["收", fmt(b.c, d)],
      ["涨跌", chg == null ? "—" : (chg >= 0 ? "+" : "") + chg.toFixed(2) + "%"],
      ["量", fmt(b.v, 0)], ["持仓", fmt(b.oi, 0)],
    ];
    if (b.st != null) rows.push(["结算", fmt(b.st, d)]);
    tip.innerHTML = `<div class="tipDate">${esc(b.d)}</div>` +
      rows.map(([k, v]) => `<div class="tipRow"><span>${k}</span><b>${esc(v)}</b></div>`).join("");
    tip.classList.remove("hidden");
    const wrap = $("#canvasWrap");
    const tw = tip.offsetWidth || 160;
    const th = tip.offsetHeight || 160;
    tip.style.left = clamp(S.mx + 16, 4, Math.max(4, wrap.clientWidth - tw - 6)) + "px";
    tip.style.top = clamp(S.my + 12, 4, Math.max(4, wrap.clientHeight - th - 6)) + "px";
  }

  function signalTipHtml(s) {
    const levels = [
      ["入场", s.entry, "#f8fafc"],
      ["止损", s.stop, "#f87171"],
      ["止盈1", s.tp1, "#4ade80"],
      ["止盈2", s.tp2, "#22c55e"],
    ].filter(([, v]) => v != null && isFinite(v));
    if (!levels.length) return "";
    const cls = s.dir === "long" ? "long" : "short";
    return `<div class="sigTipHead"><span class="sigTipGrip" aria-hidden="true">⋮⋮</span>` +
      `<span class="sigTipTag ${cls}">${s.dir === "long" ? "多" : "空"} · ${esc(s.label)}</span></div>` +
      levels.map(([k, v, color]) =>
        `<div class="tipRow"><span>${k}</span><b style="color:${color}">${fmtPrice(v)}</b></div>`
      ).join("");
  }

  function updateSignalTip() {
    const el = $("#signalTip");
    if (!el) return;
    if (!S.data || !S.data.bars || !S.showSignals || !S.signalOpen) {
      el.classList.add("hidden");
      return;
    }
    const s = (S.signals || []).find((x) => x.i === S.signalSel);
    if (!s) { el.classList.add("hidden"); return; }
    const hit = (S.signalHits || []).find((h) => h.i === s.i);
    if (!hit) { el.classList.add("hidden"); return; }

    if (el.dataset.i !== String(s.i)) {
      const html = signalTipHtml(s);
      if (!html) { el.dataset.i = ""; el.classList.add("hidden"); return; }
      el.dataset.i = String(s.i);
      el.innerHTML = html;
    }

    el.classList.remove("hidden");
    const wrap = $("#canvasWrap");
    if (!wrap) { el.classList.add("hidden"); return; }
    const w = el.offsetWidth || 180;
    const h = el.offsetHeight || 140;
    let left, top;
    if (!S.signalTipMoved) {
      left = hit.x + 14;
      if (left + w > wrap.clientWidth - 6) left = hit.x - w - 14;
      top = hit.y - h / 2;
    } else {
      left = hit.x + (S.signalTipDX == null ? 14 : S.signalTipDX);
      top = hit.y + (S.signalTipDY == null ? 0 : S.signalTipDY);
    }
    left = clamp(left, 4, Math.max(4, wrap.clientWidth - w - 6));
    top = clamp(top, 4, Math.max(4, wrap.clientHeight - h - 6));
    el.style.left = left + "px";
    el.style.top = top + "px";
  }

  /* ---------------------------------------------------------------- 画线 / 信号图层 */

  function setDrawTool(tool) {
    S.tool = tool || "cursor";
    S.draft = null;
    const cv = $("#chart");
    if (cv) cv.style.cursor = S.tool === "cursor" ? "grab" : "crosshair";
    $$("#drawBar .dbtn[data-tool]").forEach((b) => {
      b.classList.toggle("active", b.dataset.tool === S.tool);
    });
    const hint = $("#drawHint");
    if (hint) {
      hint.textContent = {
        cursor: "拖拽平移 · 滚轮缩放 · 点三角开关点位",
        hline: "点击价位画水平线",
        trend: "按住拖出趋势线",
        rect: "按住拖出矩形",
        erase: "点击线条删除",
      }[S.tool] || "";
    }
    scheduleDraw();
  }

  function tickSize() {
    const it = S.symbols.find((x) => x.symbol === S.sym);
    const t = Number(it && it.tick);
    return t > 0 ? t : 0;
  }

  function snapPrice(p) {
    const t = tickSize();
    return t > 0 ? Math.round(p / t) * t : Math.round(p * 10000) / 10000;
  }

  function barIndexByTime(t) {
    const bars = S.data ? S.data.bars : [];
    if (!bars.length || !t) return -1;
    let lo = 0, hi = bars.length - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      const d = bars[mid].d;
      if (d === t) return mid;
      if (d < t) lo = mid + 1;
      else hi = mid - 1;
    }
    if (lo >= bars.length) return bars.length - 1;
    if (hi < 0) return 0;
    return (t - bars[hi].d) <= (bars[lo].d - t) ? hi : lo;
  }

  function drawingPointAt(x, y) {
    const g = S.geom;
    if (!g || !S.data || !S.data.bars.length) return null;
    const n = S.data.bars.length;
    const i = clamp(Math.round((x - g.padL) / (g.step || 1) - 0.5 + g.vs), 0, n - 1);
    const py = clamp(y, g.pTop, g.pBot);
    return { t: S.data.bars[i].d, p: snapPrice(g.invPrice(py)) };
  }

  function addDrawing(d) {
    if (!d || !d.type || !d.p1) return;
    const out = {
      id: d.id || ("d" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6)),
      type: d.type,
      p1: { t: String(d.p1.t), p: Number(d.p1.p) },
      color: d.color || S.drawColor,
      width: Number(d.width) || 1.6,
    };
    if (d.p2) out.p2 = { t: String(d.p2.t), p: Number(d.p2.p) };
    if (d.label) out.label = String(d.label).slice(0, 40);
    S.drawings.push(out);
    if (S.drawings.length > 2000) S.drawings.shift();
  }

  function saveDrawings() {
    const sym = S.sym, per = S.period;
    const items = (S.drawings || []).map((d) => {
      const x = { type: d.type, p1: d.p1, color: d.color, width: d.width };
      if (d.id) x.id = d.id;
      if (d.p2) x.p2 = d.p2;
      if (d.label) x.label = d.label;
      return x;
    });
    if (S.drawTimer) clearTimeout(S.drawTimer);
    S.drawTimer = setTimeout(async () => {
      S.drawTimer = null;
      try {
        await api(`/api/analysis/drawings/${encodeURIComponent(sym)}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ period: per, items }),
        });
      } catch (e) {
        toast("画线保存失败：" + e.message, "err");
      }
    }, 300);
  }

  /* ---------------------------------------------------------------- AI 画线 */

  function setAiBusy(on) {
    S.aiBusy = !!on;
    const run1 = document.getElementById("btnAiDraw");
    const run2 = document.getElementById("btnAiRun");
    const save = document.getElementById("btnAiSave");
    const clear = document.getElementById("btnAiClear");
    if (run1) { run1.disabled = !!on; run1.textContent = on ? "AI 分析中…" : "AI 画线"; }
    if (run2) { run2.disabled = !!on; run2.textContent = on ? "分析中…" : "AI 画线分析"; }
    if (save) save.disabled = !!on || !(S.aiLines && S.aiLines.length);
    if (clear) clear.disabled = !!on || !(S.aiLines && S.aiLines.length);
  }

  async function runAiAnalysis() {
    if (S.aiBusy || !S.data) {
      if (!S.data) toast("先加载 K 线，再让 AI 读图。", "warn");
      return;
    }
    if (!["1d", "60m", "15m"].includes(S.period)) {
      toast("AI 画线只支持日线 / 60分钟 / 15分钟，请先切换周期。", "warn");
      return;
    }
    const sym = S.sym, per = S.period;
    setAiBusy(true);
    S.ai = null;
    S.aiLines = [];
    renderAi();
    scheduleDraw();
    try {
      const d = await api("/api/analysis/ai/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol: sym, period: per, limit: 240 }),
      });
      if (sym !== S.sym || per !== S.period) return;
      S.ai = d;
      S.aiLines = (d.lines || []).filter((x) => x && x.kind && x.p1 && x.p1.t && isFinite(Number(x.p1.p)));
      S.showAi = true;
      const chk = $("#chkAi");
      if (chk) chk.checked = true;
      renderAi();
      scheduleDraw();
      if (d.ai_used) toast("AI 画线完成。", "ok");
      else toast(d.ai_error ? "AI 不可用，已给出规则线。" : "已给出规则线。", "warn");
    } catch (e) {
      toast("AI 分析失败：" + e.message, "err");
      renderAi();
    } finally {
      setAiBusy(false);
      renderAi();
    }
  }

  function saveAiLines() {
    if (!S.aiLines || !S.aiLines.length) { toast("当前没有 AI 线。", "warn"); return; }
    let n = 0;
    for (const l of S.aiLines) {
      if (!l.p1 || !l.p1.t || !isFinite(Number(l.p1.p))) continue;
      const type = l.kind === "trend" ? "trend" : "hline";
      if (type === "trend" && (!l.p2 || !l.p2.t || !isFinite(Number(l.p2.p)))) continue;
      addDrawing({
        type,
        p1: l.p1,
        p2: type === "trend" ? l.p2 : null,
        color: l.color || (l.kind === "support" ? "#22c55e" : l.kind === "resistance" ? "#ef4444" : "#38bdf8"),
        width: l.width || 1.5,
        label: l.label || "",
      });
      n += 1;
    }
    if (!n) { toast("没有可保存的 AI 线。", "err"); return; }
    saveDrawings();
    scheduleDraw();
    toast(`已保存 ${n} 条 AI 线；可用橡皮擦删除。`, "ok");
  }

  function clearAiLines() {
    S.ai = null;
    S.aiLines = [];
    renderAi();
    scheduleDraw();
    toast("已清除 AI 线（用户画线不受影响）。", "ok");
  }

  function fmtZone(a) {
    if (!a) return "—";
    const lo = a.entry_low, hi = a.entry_high;
    if (lo == null && hi == null) return "—";
    if (lo != null && hi != null && Math.abs(hi - lo) > 1e-9) {
      return fmtPrice(Math.min(lo, hi)) + "～" + fmtPrice(Math.max(lo, hi));
    }
    return fmtPrice(lo != null ? lo : hi);
  }

  function aiSideLabel(side) {
    return side === "long" ? "计划多" : side === "short" ? "计划空" : "观望";
  }

  function aiPrice(v) {
    return v == null || !isFinite(Number(v)) ? "—" : fmtPrice(v);
  }

  function renderAi() {
    const box = $("#aiBox");
    if (!box) return;
    if (S.aiBusy && !S.ai) {
      box.innerHTML = `<div class="hint"><span class="aiBusy"></span>AI 正在读图：先看日线/60m 结构，再找当前周期的触发。通常需要几秒到几十秒。</div>`;
      return;
    }
    const a = S.ai;
    if (!a) {
      box.innerHTML = `<div class="hint">点“AI 画线分析”，按日线方向 + 60m 区域 + 当前周期触发读取图表；不猜数据，不输出仓位。</div>`;
      setAiBusy(false);
      return;
    }
    const tr = a.trade || {};
    const bias = a.bias || tr.bias || "neutral";
    const biasCls = bias === "long" ? "long" : bias === "short" ? "short" : "";
    const side = tr.side || "wait";
    const sideCls = side === "long" ? "long" : side === "short" ? "short" : "";
    const structure = ({ up: "上涨", down: "下跌", range: "震荡", transition: "转换" }[a.structure] || a.structure || "—");
    const used = a.ai_used ? "AI 读图" : "规则兜底";
    const err = a.ai_error ? `<div class="aiMeta" style="color:#fcd34d">${esc(a.ai_error)}</div>` : "";
    const facts = (a.facts || []).slice(0, 3).map((x) => `<div>· ${esc(x)}</div>`).join("");
    const infs = (a.inferences || []).slice(0, 3).map((x) => `<div>· ${esc(x)}</div>`).join("");
    const noTrade = (a.no_trade || []).slice(0, 3).map((x) => `<div>· ${esc(x)}</div>`).join("");
    const lines = (a.lines || []).map((x) => `<span class="aiTag ${x.kind === "support" ? "long" : x.kind === "resistance" ? "short" : "blue"}">${esc(x.label || x.kind)}</span>`).join("");
    const entry = fmtZone(tr);
    const rr = tr.rr == null ? "—" : Number(tr.rr).toFixed(2) + "R";
    const tags = [
      `<span class="aiTag ${a.ai_used ? "blue" : "warn"}">${used}</span>`,
      `<span class="aiTag ${biasCls}">${bias === "long" ? "偏多" : bias === "short" ? "偏空" : "中性"}</span>`,
      `<span class="aiTag">${esc(structure)}</span>`,
      a.confidence != null ? `<span class="aiTag">置信 ${esc(a.confidence)}%</span>` : "",
    ].filter(Boolean).join("");
    box.innerHTML = `
      <div class="aiTop">${tags}</div>
      <div class="aiSummary">${esc(a.summary || "—")}</div>
      <div class="aiMeta">${esc(a.period || S.period)} · ${esc(a.generated_at || "")}${a.cached ? " · 缓存" : ""}</div>
      ${err}
      <div class="aiPlan">
        <div class="row"><span class="k">当前动作</span><span class="v"><span class="aiTag ${sideCls}">${aiSideLabel(side)}</span></span></div>
        <div class="row"><span class="k">入场区</span><span class="v">${entry}</span></div>
        <div class="row"><span class="k">失效/止损</span><span class="v" style="color:#f87171">${aiPrice(tr.stop)}</span></div>
        <div class="row"><span class="k">目标</span><span class="v"><span style="color:#4ade80">${aiPrice(tr.target1)}</span> / <span style="color:#22c55e">${aiPrice(tr.target2)}</span> · ${rr}</span></div>
        <div class="row"><span class="k">触发</span><span class="v">${esc(tr.trigger || "—")}</span></div>
      </div>
      ${tr.why ? `<div class="aiList"><b>理由：</b>${esc(tr.why)}</div>` : ""}
      ${facts ? `<div class="aiList"><b>事实</b>${facts}</div>` : ""}
      ${infs ? `<div class="aiList"><b>推断</b>${infs}</div>` : ""}
      ${noTrade ? `<div class="aiList"><b>不做的理由</b>${noTrade}</div>` : ""}
      ${lines ? `<div class="aiList"><b>已画：</b>${lines}</div>` : ""}
      <div class="aiDisclaimer">${esc(a.disclaimer || "规则回放，不构成投资建议。")}</div>
    `;
    setAiBusy(false);
  }

  function hexA(hex, alpha) {
    const m = /^#([0-9a-f]{6})$/i.exec(hex || "");
    if (!m) return `rgba(250,204,21,${alpha})`;
    const n = parseInt(m[1], 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
  }

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function drawingScreen(it) {
    const g = S.geom;
    if (!g || !it || !it.p1) return null;
    const i1 = barIndexByTime(it.p1.t);
    if (i1 < 0) return null;
    const x1 = g.xAt(i1), y1 = g.yPrice(Number(it.p1.p));
    let x2 = x1, y2 = y1;
    if (it.p2) {
      const i2 = barIndexByTime(it.p2.t);
      if (i2 >= 0) { x2 = g.xAt(i2); y2 = g.yPrice(Number(it.p2.p)); }
    }
    return { x1, y1, x2, y2 };
  }

  function drawOne(ctx, it, draft) {
    const g = S.geom;
    const s = drawingScreen(it);
    if (!g || !s) return;
    const color = it.color || S.drawColor;
    const width = Number(it.width) || 1.6;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = draft ? Math.max(1.6, width) : width;
    ctx.globalAlpha = draft ? 0.8 : 1;
    if (draft) ctx.setLineDash([5, 4]);
    if (it.type === "hline") {
      ctx.beginPath();
      ctx.moveTo(g.padL, s.y1);
      ctx.lineTo(g.padL + g.plotW, s.y1);
      ctx.stroke();
    } else if (it.type === "trend") {
      ctx.beginPath();
      ctx.moveTo(s.x1, s.y1);
      ctx.lineTo(s.x2, s.y2);
      ctx.stroke();
      ctx.setLineDash([]);
      [[s.x1, s.y1], [s.x2, s.y2]].forEach(([x, y]) => {
        ctx.beginPath();
        ctx.arc(x, y, 2.6, 0, Math.PI * 2);
        ctx.fill();
      });
    } else if (it.type === "rect") {
      const x = Math.min(s.x1, s.x2), y = Math.min(s.y1, s.y2);
      const w = Math.abs(s.x2 - s.x1), h = Math.abs(s.y2 - s.y1);
      ctx.fillStyle = hexA(color, 0.09);
      ctx.fillRect(x, y, w, h);
      ctx.strokeRect(x, y, w, h);
    }
    if (it.label) drawDrawingLabel(ctx, it, s, color);
    ctx.restore();
  }

  function drawDrawingLabel(ctx, it, s, color, slot, usedYs) {
    const g = S.geom;
    if (!g) return;
    const type = it.type || (it.kind === "trend" ? "trend" : "hline");
    let x = g.padL + 4, y = (type === "hline" ? s.y1 : Math.min(s.y1, s.y2)) - 3;
    if (type === "trend") {
      x = (s.x1 + s.x2) / 2 + 5;
      y = (s.y1 + s.y2) / 2 - 3;
    }
    if (y < g.pTop + 2) y = (type === "hline" ? s.y1 : Math.max(s.y1, s.y2)) + 12;
    const txt = String(it.label).slice(0, 40);
    ctx.save();
    ctx.font = "10px 'Microsoft YaHei', sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "bottom";
    const w = ctx.measureText(txt).width + 6;
    // 同一水平区域的多条 AI 线：标签向右错开，避免叠在左侧同一列。
    if (type === "hline" && usedYs) {
      const shift = usedYs.filter((u) => Math.abs(u - y) < 13).length;
      usedYs.push(y);
      x += Math.min(shift, 4) * (Math.min(w, 110) + 8);
      if (x + w > g.padL + g.plotW - 2) x = g.padL + 4;
    }
    ctx.fillStyle = "rgba(13,17,23,.82)";
    ctx.fillRect(x - 2, y - 11, w, 13);
    ctx.fillStyle = color || "#facc15";
    ctx.fillText(txt, x + 1, y);
    ctx.restore();
  }

  function drawUserLayer(ctx) {
    const g = S.geom;
    if (!g) return;
    const items = S.drawings || [];
    if (!items.length && !S.draft) return;

    ctx.save();
    ctx.beginPath();
    ctx.rect(g.padL, g.pTop, g.plotW, g.pBot - g.pTop);
    ctx.clip();
    for (const it of items) drawOne(ctx, it, false);
    if (S.draft) drawOne(ctx, S.draft, true);
    ctx.restore();

    // 水平线价格标签画在右侧轴上
    const labels = items.filter((x) => x.type === "hline" && x.p1);
    if (S.draft && S.draft.type === "hline") labels.push(S.draft);
    ctx.save();
    ctx.font = "10px 'Microsoft YaHei', sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    for (const it of labels) {
      const y = g.yPrice(Number(it.p1.p));
      if (y < g.pTop - 2 || y > g.pBot + 2) continue;
      const txt = fmtPrice(it.p1.p);
      const w = ctx.measureText(txt).width + 8;
      ctx.fillStyle = "rgba(13,17,23,.92)";
      ctx.fillRect(g.padL + g.plotW + 1, y - 8, w, 16);
      ctx.fillStyle = it.color || S.drawColor;
      ctx.fillText(txt, g.padL + g.plotW + 5, y);
    }
    ctx.restore();
  }

  function drawAiLayer(ctx) {
    const g = S.geom;
    if (!g || !S.showAi || !S.aiLines || !S.aiLines.length) return;
    const labelYs = [];
    ctx.save();
    ctx.beginPath();
    ctx.rect(g.padL, g.pTop, g.plotW, g.pBot - g.pTop);
    ctx.clip();
    for (let idx = 0; idx < S.aiLines.length; idx++) {
      const it = S.aiLines[idx];
      const s = drawingScreen(it);
      if (!s) continue;
      const color = it.color || "#38bdf8";
      const width = Number(it.width) || 1.5;
      ctx.save();
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = width;
      if (it.kind === "support" || it.kind === "resistance") {
        ctx.setLineDash([6, 4]);
        ctx.beginPath();
        ctx.moveTo(g.padL, s.y1);
        ctx.lineTo(g.padL + g.plotW, s.y1);
        ctx.stroke();
      } else {
        ctx.beginPath();
        ctx.moveTo(s.x1, s.y1);
        ctx.lineTo(s.x2, s.y2);
        ctx.stroke();
        ctx.setLineDash([]);
        [[s.x1, s.y1], [s.x2, s.y2]].forEach(([x, y]) => {
          ctx.beginPath();
          ctx.arc(x, y, 2.4, 0, Math.PI * 2);
          ctx.fill();
        });
      }
      ctx.restore();
      drawDrawingLabel(ctx, it, s, color, idx, labelYs);
    }
    ctx.restore();
  }

  function distToSegment(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1, dy = y2 - y1;
    const len = dx * dx + dy * dy;
    let t = len ? ((px - x1) * dx + (py - y1) * dy) / len : 0;
    t = clamp(t, 0, 1);
    return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
  }

  function eraseDrawingAt(x, y) {
    let hit = -1;
    for (let k = S.drawings.length - 1; k >= 0; k--) {
      const it = S.drawings[k];
      const s = drawingScreen(it);
      if (!s) continue;
      let near = false;
      if (it.type === "hline") near = Math.abs(y - s.y1) <= 6;
      else if (it.type === "trend") near = distToSegment(x, y, s.x1, s.y1, s.x2, s.y2) <= 6;
      else if (it.type === "rect") {
        const x1 = Math.min(s.x1, s.x2), x2 = Math.max(s.x1, s.x2);
        const y1 = Math.min(s.y1, s.y2), y2 = Math.max(s.y1, s.y2);
        near = x >= x1 - 4 && x <= x2 + 4 && y >= y1 - 4 && y <= y2 + 4;
      }
      if (near) { hit = k; break; }
    }
    if (hit < 0) { toast("没点中画线", "err"); return; }
    S.drawings.splice(hit, 1);
    saveDrawings();
    scheduleDraw();
    toast("已删除一条画线");
  }

  function signalMarkerAt(x, y) {
    const hits = S.signalHits || [];
    let best = -1, bestD = 12;
    for (const h of hits) {
      const d = Math.hypot(x - h.x, y - h.y);
      if (d <= bestD) { bestD = d; best = h.i; }
    }
    return best;
  }

  function drawSignalLayer(ctx) {
    const g = S.geom;
    if (!g || !S.data) { S.signalHits = []; return; }
    const bars = S.data.bars;
    const sigs = S.signals || [];
    S.signalHits = [];

    if (S.showSignals && sigs.length) {
      const hits = [];
      ctx.save();
      ctx.beginPath();
      ctx.rect(g.padL, g.pTop, g.plotW, g.pBot - g.pTop);
      ctx.clip();
      for (const s of sigs) {
        if (s.i < g.vs || s.i >= g.vs + g.vc) continue;
        const b = bars[s.i];
        if (!b) continue;
        const x = g.xAt(s.i);
        const long = s.dir === "long";
        const base = long ? g.yPrice(b.l) : g.yPrice(b.h);
        const y = long ? base + 10 : base - 10;
        if (y < g.pTop + 4 || y > g.pBot - 4) continue;
        hits.push({ i: s.i, x, y });
        ctx.fillStyle = long ? C.up : C.down;
        ctx.beginPath();
        if (long) {
          ctx.moveTo(x, y - 6);
          ctx.lineTo(x - 5, y + 2);
          ctx.lineTo(x + 5, y + 2);
        } else {
          ctx.moveTo(x, y + 6);
          ctx.lineTo(x - 5, y - 2);
          ctx.lineTo(x + 5, y - 2);
        }
        ctx.closePath();
        ctx.fill();
        if (S.signalSel === s.i) {
          ctx.strokeStyle = "#fff";
          ctx.lineWidth = 1.2;
          ctx.beginPath();
          ctx.arc(x, y, 8, 0, Math.PI * 2);
          ctx.stroke();
        }
      }
      ctx.restore();
      S.signalHits = hits;
    }

    if (!S.showLevels || !S.signalOpen) return;
    let s = sigs.find((x) => x.i === S.signalSel);
    if (!s) s = sigs[sigs.length - 1];
    if (!s || s.i < g.vs || s.i >= g.vs + g.vc) return;

    const x0 = g.xAt(s.i);
    const levels = [
      { p: s.entry, label: "入场", color: "#e2e8f0" },
      { p: s.stop, label: "止损", color: "#f87171" },
      { p: s.tp1, label: "止盈1", color: "#4ade80" },
      { p: s.tp2, label: "止盈2", color: "#22c55e" },
    ].filter((x) => x.p != null && isFinite(x.p));
    if (!levels.length) return;

    ctx.save();
    ctx.beginPath();
    ctx.rect(g.padL, g.pTop, g.plotW, g.pBot - g.pTop);
    ctx.clip();
    ctx.strokeStyle = "rgba(148,163,184,.5)";
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 4]);
    ctx.beginPath();
    ctx.moveTo(x0, g.pTop);
    ctx.lineTo(x0, g.pBot);
    ctx.stroke();
    for (const lv of levels) {
      const y = g.yPrice(lv.p);
      if (y < g.pTop || y > g.pBot) continue;
      ctx.strokeStyle = lv.color;
      ctx.lineWidth = lv.label === "入场" ? 1.4 : 1.1;
      ctx.setLineDash(lv.label === "止损" ? [5, 4] : [3, 4]);
      ctx.beginPath();
      ctx.moveTo(x0, y);
      ctx.lineTo(g.padL + g.plotW, y);
      ctx.stroke();
    }
    ctx.restore();
  }

  /* ---------------------------------------------------------------- 交易机会面板 */

  function fmtPct(v) {
    if (v == null || !isFinite(v)) return "—";
    return (v >= 0 ? "+" : "") + Number(v).toFixed(2) + "%";
  }

  function fmtR(v) {
    if (v == null || !isFinite(v)) return "—";
    return (v >= 0 ? "+" : "") + Number(v).toFixed(2) + "R";
  }

  function fmtX(v) {
    if (v == null || !isFinite(v)) return "—";
    return Number(v).toFixed(2) + "×";
  }

  function switchToPeriod(period) {
    S.period = period;
    localStorage.setItem("fa_analysis_period", period);
    const sel = $("#periodSel");
    if (sel) sel.value = period;
    load();
  }

  function switchToDaily() {
    switchToPeriod("1d");
  }

  function showLatestSignal() {
    S.showSignals = true;
    S.showLevels = true;
    const sigToggle = $("#chkSignals");
    const lvToggle = $("#chkLevels");
    if (sigToggle) sigToggle.checked = true;
    if (lvToggle) lvToggle.checked = true;

    if (S.strategy === "zone") {
      if (!["1d", "60m", "15m"].includes(S.period)) {
        S.period = "15m";
        localStorage.setItem("fa_analysis_period", "15m");
        const sel = $("#periodSel");
        if (sel) sel.value = "15m";
        S.focusLatestAfterLoad = true;
        load();
        return;
      }
      if (!S.data) {
        S.focusLatestAfterLoad = true;
        load();
        return;
      }
      const latest = (S.signals || [])[(S.signals || []).length - 1];
      if (!latest) {
        toast(`当前品种 ${S.period} 没有趋势突破/回踩确认信号；可换周期或稍后再看。`, "warn");
        return;
      }
      focusSignal(latest.i);
      toast(`已定位最新机会：${latest.d} ${latest.dir === "long" ? "多" : "空"}`, "ok");
      return;
    }

    if (S.period !== "1d") {
      S.period = "1d";
      localStorage.setItem("fa_analysis_period", "1d");
      const sel = $("#periodSel");
      if (sel) sel.value = "1d";
      S.focusLatestAfterLoad = true;
      load();
      return;
    }
    if (!S.data) {
      S.focusLatestAfterLoad = true;
      load();
      return;
    }
    const latest = (S.signals || [])[(S.signals || []).length - 1];
    if (!latest) {
      toast("当前品种日线没有通过闸门的信号；可换品种或稍后再看。", "warn");
      return;
    }
    focusSignal(latest.i);
    toast(`已定位最新机会：${latest.d} ${latest.dir === "long" ? "多" : "空"}`, "ok");
  }

  function periodText(p) {
    return ({ "1d": "日线", "60m": "60分钟", "15m": "15分钟", "30m": "30分钟", "120m": "120分钟" }[p] || p);
  }

  function renderZoneSignals() {
    const box = $("#signalBox");
    if (!box) return;
    if (!S.data) {
      box.innerHTML = `<div class="sigMuted">暂无数据。</div>`;
      renderSignalTable();
      return;
    }
    const ctx = S.context;
    const supported = ["1d", "60m", "15m"].includes(S.period);
    if (!ctx) {
      box.innerHTML =
        `<div class="sigMuted">${esc(S.signalNote || "趋势突破策略只支持日线 / 60分钟 / 15分钟。")}</div>` +
        (!supported
          ? `<div class="sigMuted">当前为 ${esc(periodText(S.period))}；可切到 15 分钟或 60 分钟查看。</div>` +
            `<div><button type="button" class="dbtn" data-switch-period="15m">切到 15 分钟</button> ` +
            `<button type="button" class="dbtn" data-switch-period="60m">切到 60 分钟</button></div>`
          : "");
      renderSignalTable();
      return;
    }

    const ds = ctx.daily_state || {};
    const ms = ctx.mid_state || {};
    const es = ctx.entry_state || null;
    const z = ctx.zone || null;
    let s = (S.signals || []).find((x) => x.i === S.signalSel);
    if (!s) s = (S.signals || [])[(S.signals || []).length - 1];
    const latest = (S.signals || [])[(S.signals || []).length - 1];
    const visibleCount = (S.signals || []).filter(
      (x) => x.i >= S.viewStart && x.i < S.viewStart + S.viewCount
    ).length;
    const visible = visibleCount > 0;

    let sHtml;
    if (s) {
      const cls = s.dir === "long" ? "long" : "short";
      const resCls = s.result === "止损" ? "res-l"
        : (s.result && (s.result.startsWith("止盈") || s.result === "保本") ? "res-w" : "res-p");
      const reasons = (s.reasons || []).map((x) => `<div class="sigMuted">· ${esc(x)}</div>`).join("");
      const sr = (s.sr || []).map((x) => {
        const tag = x.type && x.type.includes("支撑") ? "long" : "short";
        return `<div class="sigSRow"><span class="sigTag ${tag}">${esc(x.type || "")}</span>` +
          `<b>${fmtPrice(x.center)}</b><span class="muted">${esc(x.sources || "")} · ${x.score}分</span></div>`;
      }).join("");
      sHtml = `
        <div class="sigLine"><span class="k">选中机会</span><span><span class="sigTag ${cls}">${s.dir === "long" ? "多" : "空"}</span> ${esc(s.d)}</span></div>
        <div class="sigLine"><span class="k">类型</span><span>${esc(s.label)} · ${esc(s.quality || "")} 级 · ${s.executable ? "可执行" : "观察"}</span></div>
        <div class="sigLine"><span class="k">执行资格</span><span>${s.executable ? "可执行候选" : "观察" + (s.watch_reason ? "：" + esc(s.watch_reason) : "")}</span></div>
        <div class="sigLine"><span class="k">信号收盘 / 执行</span><span>${s.signal_close == null ? "—" : fmtPrice(s.signal_close)} · ${esc(s.exec_note || "—")}</span></div>
        <div class="sigLevels">
          <div class="k">入场</div><div class="v">${fmtPrice(s.entry)}</div>
          <div class="k">止损</div><div class="v" style="color:#f87171">${fmtPrice(s.stop)}</div>
          <div class="k">止盈1</div><div class="v" style="color:#4ade80">${fmtPrice(s.tp1)}</div>
          <div class="k">止盈2</div><div class="v" style="color:#22c55e">${fmtPrice(s.tp2)}</div>
        </div>
        <div class="sigLine"><span class="k">止损距离 / 盈亏比</span><span>${s.risk_pct == null ? "—" : Number(s.risk_pct).toFixed(2) + "%"} · RR ${s.rr1 == null ? "—" : Number(s.rr1).toFixed(2)} / ${s.rr2 == null ? "—" : Number(s.rr2).toFixed(2)}</span></div>
        <div class="sigLine"><span class="k">回放</span><span class="${resCls}">${esc(s.result || "")} · 毛 ${fmtR(s.gross_r == null ? s.result_r : s.gross_r)} · 净 ${fmtR(s.net_r)} · 成本 ${fmtR(s.cost_r)}</span></div>
        ${S.signalOpen ? "" : `<div class="sigMuted">点位线和图例已收起：再点该三角显示。</div>`}
        ${!visible && latest ? `<div class="sigMuted">当前窗口没有机会标记；最近信号在 ${esc(latest.d)}。</div>` : ""}
        <div class="sigSR">${sr}</div>
        ${reasons}
        <div><button type="button" class="dbtn" data-focus="${s.i}">定位到该信号</button></div>
      `;
    } else {
      const sr = (ctx.sr || []).map((x) => {
        const tag = x.type && x.type.includes("支撑") ? "long" : "short";
        return `<div class="sigSRow"><span class="sigTag ${tag}">${esc(x.type || "")}</span>` +
          `<b>${fmtPrice(x.center)}</b><span class="muted">${esc(x.sources || "")} · ${x.score}分</span></div>`;
      }).join("");
      sHtml = `<div class="sigMuted">当前窗口没有趋势突破/回踩确认信号。</div>` +
        (sr ? `<div class="sigSR">${sr}</div>` : "") +
        (latest ? `<div><button type="button" class="dbtn" data-focus="${latest.i}">定位最近信号</button></div>` : "");
    }

    const zoneTxt = z ? `${z.label} ${fmtPrice(z.low)}～${fmtPrice(z.high)}（${z.score}分）` : "—";
    const allowTxt = !ds.allowed || ds.allowed.length === 0
      ? "观望"
      : (ds.allowed.length > 1
        ? "双向"
        : (ds.allowed[0] === "long" ? "只多" : "只空"));
    const scoreTxt = ds.score == null ? "" : ` ${ds.score > 0 ? "+" : ""}${ds.score}`;
    box.innerHTML = `
      <div class="sigTop">
        <span class="sigRegime">日线 ${esc(ds.label || "—")}${scoreTxt} · ${allowTxt}</span>
        <span class="sigTag">${esc(ctx.period_label || periodText(S.period))}</span>
        <span class="sigTag ${String(ctx.execution_mode || "").includes("观察") ? "" : "long"}">${esc(ctx.execution_mode || "")}</span>
        ${ms.label ? `<span class="sigTag ${ms.key === "up" ? "long" : ms.key === "down" ? "short" : ""}">中级别 ${esc(ms.label)}${ms.score == null ? "" : ` ${ms.score > 0 ? "+" : ""}${ms.score}`}</span>` : ""}
        ${es && es.label ? `<span class="sigTag ${es.key === "up" ? "long" : es.key === "down" ? "short" : ""}">15m辅助 ${esc(es.label)}${es.score == null ? "" : ` ${es.score > 0 ? "+" : ""}${es.score}`}</span>` : ""}
      </div>
      <div class="sigMeta">${esc(ctx.daily_note || "")}</div>
      <div class="sigMeta">最近支撑/阻力：${esc(zoneTxt)}</div>
      <div class="sigMeta">${esc(ctx.note || "")}</div>
      <div class="sigMeta">趋势机会 ${S.signals.length} 个 · 当前窗口 ${visibleCount} 个 · 追价放弃 ${ctx.chase_skipped || 0} 个</div>
      ${sHtml}
      <div class="sigMuted">${esc(ctx.disclaimer || "规则回放，不构成投资建议。")}</div>
    `;
    renderSignalTable();
  }

  function renderSignals() {
    if (S.strategy === "zone") { renderZoneSignals(); return; }
    const box = $("#signalBox");
    if (!box) return;
    if (!S.data) {
      box.innerHTML = `<div class="sigMuted">暂无数据。</div>`;
      renderSignalTable();
      return;
    }
    const ctx = S.context;
    if (!ctx) {
      const dailyOnly = S.period !== "1d";
      box.innerHTML =
        `<div class="sigMuted">${esc(S.signalNote || "机会标记按主程序日线博弈逻辑计算，仅在日线显示。")}</div>` +
        (dailyOnly
          ? `<div class="sigMuted">当前为 ${esc(S.period)} 周期，机会标记/点位线只在日线显示。</div>` +
            `<div><button type="button" class="dbtn" data-switch-daily>切换到日线查看</button></div>`
          : "");
      renderSignalTable();
      return;
    }

    const r = ctx.regime || {};
    const t = ctx.trend || {};
    const cap = ctx.capital || {};
    const cy = ctx.cycle || {};
    const gate = ctx.gate || { long: [], short: [] };
    const gateLine = (label, arr) => {
      if (!arr || !arr.length) {
        return `<div class="sigLine"><span class="k">${label}</span><span class="ok">放行（无硬拦截）</span></div>`;
      }
      return `<div class="sigLine"><span class="k">${label}</span><span class="no">${arr.map((x) => esc(x.code + " " + x.name)).join("；")}</span></div>`;
    };

    let s = (S.signals || []).find((x) => x.i === S.signalSel);
    if (!s) s = (S.signals || [])[(S.signals || []).length - 1];
    const latest = (S.signals || [])[(S.signals || []).length - 1];
    const visibleCount = (S.signals || []).filter(
      (x) => x.i >= S.viewStart && x.i < S.viewStart + S.viewCount
    ).length;
    const visible = visibleCount > 0;
    let sHtml;
    if (s) {
      const cls = s.dir === "long" ? "long" : "short";
      const resCls = s.result === "止损" ? "res-l"
        : (s.result && s.result.startsWith("止盈") ? "res-w" : "res-p");
      sHtml = `
        <div class="sigLine"><span class="k">选中机会</span><span><span class="sigTag ${cls}">${s.dir === "long" ? "多" : "空"}</span> ${esc(s.d)}</span></div>
        <div class="sigLine"><span class="k">类型</span><span>${esc(s.label)} · ${esc(s.quality || "")} · ${esc(s.grade || "")} 级</span></div>
        <div class="sigLevels">
          <div class="k">入场</div><div class="v">${fmtPrice(s.entry)}</div>
          <div class="k">止损</div><div class="v" style="color:#f87171">${fmtPrice(s.stop)}</div>
          <div class="k">止盈1</div><div class="v" style="color:#4ade80">${fmtPrice(s.tp1)}</div>
          <div class="k">止盈2</div><div class="v" style="color:#22c55e">${fmtPrice(s.tp2)}</div>
        </div>
        <div class="sigLine"><span class="k">止损距离 / 仓位</span><span>${s.risk_pct == null ? "—" : Number(s.risk_pct).toFixed(2) + "%"} · ${esc(s.position || "")}</span></div>
        <div class="sigLine"><span class="k">回放</span><span class="${resCls}">${esc(s.result || "")} ${s.result_r == null ? "" : (s.result_r >= 0 ? "+" : "") + Number(s.result_r).toFixed(2) + "R"}</span></div>
        ${s.wide_stop ? `<div class="sigWarn">止损 &gt; 3 ATR：只观察 / 等回踩，不建议直接进。</div>` : ""}
        ${S.signalOpen ? "" : `<div class="sigMuted">点位线和图例已收起：再点该三角显示。</div>`}
        ${!visible && latest ? `<div class="sigMuted">当前窗口没有机会标记；最近信号在 ${esc(latest.d)}。</div>` : ""}
        <div><button type="button" class="dbtn" data-focus="${s.i}">定位到该信号</button></div>
      `;
    } else {
      sHtml = `<div class="sigMuted">当前窗口没有通过闸门的日线机会。</div>`;
    }

    box.innerHTML = `
      <div class="sigTop">
        <span class="sigRegime">${esc(r.label || r.key || "—")}</span>
        <span class="sigTag">${esc(cy.stage || "观察期")}</span>
        <span class="sigTag ${cap.score > 0 ? "long" : cap.score < 0 ? "short" : ""}">资金 ${cap.score == null ? "—" : (cap.score > 0 ? "+" : "") + cap.score}</span>
      </div>
      <div class="sigMeta">60 日分位 ${t.pct60 == null ? "—" : Number(t.pct60).toFixed(0) + "%"} · 5日 ${fmtPct(t.chg5)} · 20日 ${fmtPct(t.chg20)} · 量能 ${fmtX(cap.vol_ratio)}</div>
      <div class="sigMeta">日线机会 ${S.signals.length} 个 · 当前窗口 ${visibleCount} 个</div>
      <div class="sigGate">${gateLine("多头闸门", gate.long)}${gateLine("空头闸门", gate.short)}</div>
      ${sHtml}
      <div class="sigMuted">${esc(r.follow || "")}</div>
    `;
    renderSignalTable();
  }

  function renderZoneSignalTable() {
    const note = $("#signalNote");
    const body = $("#signalTable tbody");
    if (!note || !body) return;
    const supported = ["1d", "60m", "15m"].includes(S.period);
    if (!supported) {
      note.innerHTML = `${esc(S.signalNote || "趋势突破策略只支持日线 / 60分钟 / 15分钟。")} ` +
        `<button type="button" class="dbtn" data-switch-period="15m">切到 15 分钟</button> ` +
        `<button type="button" class="dbtn" data-switch-period="60m">切到 60 分钟</button>`;
      body.innerHTML = `<tr><td colspan="11" class="muted">当前周期不支持趋势突破策略。</td></tr>`;
      return;
    }
    note.textContent = S.signalNote
      || "趋势突破 v2.1：固定 D/H/M 评分；日线近端反向位>=2R且最近关键位评分<=2，15m 要求 D=6/H>=4 且偏离MA20<=2ATR；TP1=2R、TP2=3R；60m 观察；weak/churn 只观察；回放计手续费/滑点/换月，不构成投资建议。";
    const rows = (S.signals || []).slice().reverse();
    if (!rows.length) {
      body.innerHTML = `<tr><td colspan="11" class="muted">当前窗口没有趋势突破/回踩确认信号。</td></tr>`;
      return;
    }
    body.innerHTML = rows.map((s) => {
      const cls = s.dir === "long" ? "long" : "short";
      const resCls = s.result === "止损" ? "res-l"
        : (s.result && (s.result.startsWith("止盈") || s.result === "保本") ? "res-w" : "res-p");
      const sel = s.i === S.signalSel ? " sel" : "";
      return `<tr data-i="${s.i}" class="clickable${sel}">
        <td>${esc(s.d)}</td>
        <td><span class="sigTag ${cls}">${s.dir === "long" ? "多" : "空"}</span></td>
        <td>${esc(s.label)}</td>
        <td>${esc(s.quality || "")} · ${s.executable ? "可执行" : "观察"}</td>
        <td class="num">${fmtPrice(s.entry)}</td>
        <td class="num">${fmtPrice(s.stop)}</td>
        <td class="num">${fmtPrice(s.tp1)}</td>
        <td class="num">${fmtPrice(s.tp2)}</td>
        <td class="num">${s.risk_pct == null ? "—" : Number(s.risk_pct).toFixed(2) + "%"}</td>
        <td>${esc(s.position || "—")}</td>
        <td class="${resCls}">${esc(s.result || "")} 毛 ${fmtR(s.gross_r == null ? s.result_r : s.gross_r)} / 净 ${fmtR(s.net_r)}</td>
      </tr>`;
    }).join("");
  }

  function renderSignalTable() {
    if (S.strategy === "zone") { renderZoneSignalTable(); return; }
    const note = $("#signalNote");
    const body = $("#signalTable tbody");
    if (!note || !body) return;
    const daily = S.period === "1d";
    if (!daily) {
      note.innerHTML = `${esc(S.signalNote || "交易机会按主程序日线博弈逻辑计算，切换到日线查看。")} ` +
        `<button type="button" class="dbtn" data-switch-daily>切换到日线</button>`;
      body.innerHTML = `<tr><td colspan="11" class="muted">当前周期不套用日线博弈逻辑，请切到日线。</td></tr>`;
      return;
    }
    note.textContent = S.signalNote
      || "按主程序日线博弈逻辑（行情阶段 + 资金八状态 + G1/G1b/G2/G3/G4 闸门）回放；回放结果为信号后 30 根内先触止损/止盈（同根按止损），未决 R 为窗口末浮动；非收益承诺，不构成投资建议。";
    const rows = (S.signals || []).slice().reverse();
    if (!rows.length) {
      body.innerHTML = `<tr><td colspan="11" class="muted">当前窗口没有通过闸门的信号。</td></tr>`;
      return;
    }
    body.innerHTML = rows.map((s) => {
      const cls = s.dir === "long" ? "long" : "short";
      const resCls = s.result === "止损" ? "res-l"
        : (s.result && s.result.startsWith("止盈") ? "res-w" : "res-p");
      const sel = s.i === S.signalSel ? " sel" : "";
      return `<tr data-i="${s.i}" class="clickable${sel}">
        <td>${esc(s.d)}</td>
        <td><span class="sigTag ${cls}">${s.dir === "long" ? "多" : "空"}</span></td>
        <td>${esc(s.label)}</td>
        <td>${esc(s.quality || "")}</td>
        <td class="num">${fmtPrice(s.entry)}</td>
        <td class="num">${fmtPrice(s.stop)}</td>
        <td class="num">${fmtPrice(s.tp1)}</td>
        <td class="num">${fmtPrice(s.tp2)}</td>
        <td class="num">${s.risk_pct == null ? "—" : Number(s.risk_pct).toFixed(2) + "%"}</td>
        <td>${esc(s.position || "")}</td>
        <td class="${resCls}">${esc(s.result || "")} ${s.result_r == null ? "" : (s.result_r >= 0 ? "+" : "") + Number(s.result_r).toFixed(2) + "R"}</td>
      </tr>`;
    }).join("");
  }

  function focusSignal(i) {
    if (!S.data) return;
    const n = S.data.bars.length;
    if (i < 0 || i >= n) { toast("信号不在当前数据窗口", "err"); return; }
    const vc = Math.max(60, Math.min(220, S.viewCount || 120));
    S.viewCount = vc;
    S.viewStart = clamp(i - Math.floor(vc * 0.55), 0, Math.max(0, n - vc));
    S.signalSel = i;
    S.signalOpen = true;
    S.hover = -1;
    $("#tip").classList.add("hidden");
    renderSignals();
    scheduleDraw();
    const panel = $(".chartPanel");
    if (panel) panel.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  /* ---------------------------------------------------------------- 体检 */

  async function loadHealth() {
    try {
      const d = await api("/api/analysis/health?detail=1");
      S.health = d;
      renderHealth();
    } catch (e) {
      $("#healthCards").innerHTML = `<div class="hcard"><div class="hp">加载失败</div><div class="hm">${esc(e.message)}</div></div>`;
    }
  }

  function renderHealth() {
    const d = S.health;
    if (!d) return;
    const groups = [{ key: "1d", label: "日线", data: d.daily }]
      .concat(Object.keys(d.intraday).map((k) => ({ key: k, label: k, data: d.intraday[k] })));
    $("#healthCards").innerHTML = groups.map((g) => {
      const x = g.data || {};
      const stale = x.stale_files || 0;
      const label = g.key === "120m" && x.derived_from ? "120m（60m合成）" : g.label;
      return `<div class="hcard">
        <div class="hp">${label} <span class="muted">${x.files || 0} 文件</span></div>
        <div class="hm">${Number(x.rows || 0).toLocaleString()} 根<br>${esc(x.end || "—")}</div>
        <div class="hst ${stale ? "warn" : "ok"}">${stale ? stale + " 个文件落后" : (x.files ? "全部同步" : "暂无数据")}</div>
      </div>`;
    }).join("");
    renderHealthTable();
  }

  function renderHealthTable() {
    const d = S.health;
    if (!d) return;
    const all = [];
    const groups = [{ key: "1d", data: d.daily }]
      .concat(Object.keys(d.intraday).map((k) => ({ key: k, data: d.intraday[k] })));
    for (const g of groups) {
      if (S.healthPeriod && g.key !== S.healthPeriod) continue;
      if (g.key === "120m" && g.data.derived_from) continue;  // 由 60m 实时合成，不列本地快照
      for (const it of (g.data.items || [])) {
        all.push({ period: g.key, ...it });
      }
    }
    const rows = all.filter((x) => !S.healthFilter || String(x.symbol).toUpperCase().includes(S.healthFilter));
    $("#healthTable tbody").innerHTML = rows.slice(0, 500).map((x) => {
      const stale = x.stale_days || 0;
      const cls = stale > 0 ? "warn" : "ok";
      return `<tr class="clickable" data-symbol="${esc(x.symbol)}" data-period="${esc(x.period)}">
        <td>${esc(x.period)}</td>
        <td>${esc(x.symbol)}</td>
        <td class="num">${Number(x.rows || 0).toLocaleString()}</td>
        <td>${esc(x.start || "—")}</td>
        <td>${esc(x.end || "—")}</td>
        <td class="num"><span class="pill ${cls}">${stale}</span></td>
        <td class="num">${x.dup || 0}</td>
      </tr>`;
    }).join("") || `<tr><td colspan="7" class="muted">没有匹配的数据</td></tr>`;
  }

  async function loadLog() {
    try {
      const d = await api("/api/analysis/update/log?limit=200");
      const rows = (d.items || []).map((x) => `<tr>
        <td>${esc(x.ts)}</td><td>${esc(x.symbol)}</td><td>${esc(x.period)}</td>
        <td class="num">${x.appended || 0}</td><td class="num">${x.duration_ms || 0}</td>
        <td class="${x.error ? "down" : "muted"}">${esc(x.error || "")}</td>
      </tr>`).join("");
      $("#logTable tbody").innerHTML = rows || `<tr><td colspan="6" class="muted">暂无更新记录</td></tr>`;
    } catch (e) { /* ignore */ }
  }

  /* ---------------------------------------------------------------- 更新 */

  function openUpdate() {
    $("#updateMask").classList.remove("hidden");
    $("#updateTargetNote").textContent = `当前品种：${S.sym}（只更新这一品种，其他品种请选“全部品种”）`;
    $("#progressWrap").classList.add("hidden");
    $("#updateErrors").classList.add("hidden");
    $("#updateSummary").textContent = "";
    $("#btnStartUpdate").disabled = false;
    pollJobOnce();
  }

  function closeUpdate() {
    $("#updateMask").classList.add("hidden");
    if (S.jobTimer) { clearTimeout(S.jobTimer); S.jobTimer = null; }
  }

  async function pollJobOnce() {
    try {
      const r = await api("/api/analysis/update/status");
      if (r.job && r.job.running) {
        $("#progressWrap").classList.remove("hidden");
        $("#btnStartUpdate").disabled = true;
        renderJob(r.job);
        S.jobTimer = setTimeout(pollJob, 800);
      }
    } catch (e) { /* ignore */ }
  }

  async function startUpdate() {
    const scopeEl = $('input[name="scope"]:checked');
    const scope = scopeEl ? scopeEl.value : "current";
    const periods = $$("#updateMask .chk input:checked").map((x) => x.value);
    if (!periods.length) { toast("至少选择一个周期", "err"); return; }
    $("#btnStartUpdate").disabled = true;
    try {
      const r = await api("/api/analysis/update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope, symbol: S.sym, periods }),
      });
      if (!r.ok) {
        toast(r.message || "启动失败", "err");
        $("#btnStartUpdate").disabled = false;
        return;
      }
      $("#progressWrap").classList.remove("hidden");
      $("#updateErrors").classList.add("hidden");
      renderJob(r.job);
      pollJob();
    } catch (e) {
      toast(e.message, "err");
      $("#btnStartUpdate").disabled = false;
    }
  }

  async function pollJob() {
    if (S.jobTimer) { clearTimeout(S.jobTimer); S.jobTimer = null; }
    try {
      const r = await api("/api/analysis/update/status");
      const j = r.job || {};
      renderJob(j);
      if (j.running) {
        S.jobTimer = setTimeout(pollJob, 800);
      } else {
        $("#btnStartUpdate").disabled = false;
        if (j.total) {
          const added = j.appended || 0;
          const stale = j.stale || 0;
          const lastMap = j.last_by_period || {};
          const last = lastMap["1d"] || Object.values(lastMap)[0] || "";
          const detail = Object.keys(j.appended_by_period || {})
            .filter((p) => (j.appended_by_period[p] || 0) > 0)
            .map((p) => `${p} +${j.appended_by_period[p]}`)
            .join("，");
          if (j.failed) {
            toast(`更新完成：新增 ${added} 根，失败 ${j.failed} 项`, "err");
          } else if (added > 0) {
            toast(
              `更新完成：新增 ${added} 根${detail ? "（" + detail + "）" : ""}` +
                (stale ? `；${stale} 项数据源仍滞后` : ""),
              stale ? "warn" : "ok"
            );
          } else if (stale > 0) {
            toast(`更新完成：数据源尚未发布新数据${last ? "（最新 " + last + "）" : ""}`, "warn");
          } else {
            toast(`更新完成：无新增数据（本地已是最新${last ? "，最新 " + last : ""}）`, "warn");
          }
          load();
          loadHealth();
          loadLog();
          setTimeout(() => $("#progressWrap").classList.add("hidden"), 2500);
        }
      }
    } catch (e) {
      S.jobTimer = setTimeout(pollJob, 1500);
    }
  }

  function renderJob(j) {
    const pct = j.pct || 0;
    $("#progressBar").style.width = pct + "%";
    const parts = [
      `进度 ${j.done || 0}/${j.total || 0}（${pct}%）`,
      `成功 ${j.ok || 0}`,
      `失败 ${j.failed || 0}`,
      `新增 ${j.appended || 0} 根`,
    ];
    if (j.stale) parts.push(`数据源滞后 ${j.stale} 项`);
    if (j.elapsed) parts.push(`已用 ${j.elapsed}s`);
    if (j.eta != null) parts.push(`预计剩余 ${j.eta}s`);
    if (j.current) parts.push(`当前 ${j.current}`);
    $("#progressText").textContent = parts.join(" · ");
    const bp = j.appended_by_period || {};
    const perText = (j.periods || []).map((p) => `${p} ${bp[p] || 0}`).join(" / ");
    const lastMap = j.last_by_period || {};
    const isAll = String(j.scope || "").startsWith("全部");
    const lastText = isAll
      ? ""
      : (j.periods || [])
          .filter((p) => lastMap[p])
          .map((p) => `${p} ${lastMap[p]}`)
          .join(" / ");
    const summary = $("#updateSummary");
    if (summary) {
      summary.textContent = j.done
        ? `本次结果：新增合计 ${j.appended || 0} 根${perText ? "（" + perText + "）" : ""}` +
          (lastText ? `；本地最新 ${lastText}` : "")
        : "";
    }
    const errs = j.errors || [];
    if (errs.length) {
      const box = $("#updateErrors");
      box.classList.remove("hidden");
      box.textContent = errs.join("\n");
    }
  }

  init();
})();
