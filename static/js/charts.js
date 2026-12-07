/* Módulo de gráficos interactivos financieros usando Lightweight Charts v4.2.1 */
(function () {
  "use strict";

  const financialCharts = {};
  let curveChart = null;
  let curveResizeObs = null;
  let ddChart = null;
  let ddResizeObs = null;

  function argTimeFormatter(tsSec) {
    try {
      const d = new Date(tsSec * 1000);
      return d.toLocaleString("es-AR", {
        timeZone: "America/Argentina/Buenos_Aires",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
    } catch (e) {
      return String(tsSec);
    }
  }

  function themeColors() {
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    return {
      bg: isDark ? "#131722" : "#FFFFFF",
      text: isDark ? "#E2E8F0" : "#111827",
      grid: isDark ? "#1F2937" : "#F1F5F9",
      border: isDark ? "#2B3347" : "#CBD5E1",
    };
  }

  function safeWidth(el) {
    if (!el) return 800;
    const w = el.clientWidth || (el.parentElement ? el.parentElement.clientWidth : 0) || 800;
    return Math.max(w, 320);
  }

  function dedupeSortBars(rawBars) {
    const sorted = (rawBars || []).slice().sort((a, b) => Number(a.time) - Number(b.time));
    const out = [];
    let lastT = -1;
    for (let i = 0; i < sorted.length; i++) {
      const t = Number(sorted[i].time);
      if (!isFinite(t) || t <= lastT) continue;
      lastT = t;
      out.push({
        time: t,
        open: Number(sorted[i].open),
        high: Number(sorted[i].high),
        low: Number(sorted[i].low),
        close: Number(sorted[i].close),
      });
    }
    return out;
  }

  function nearestBarTime(bars, targetSec) {
    if (!bars || !bars.length) return Number(targetSec || 0);
    let best = bars[0].time;
    let bestDiff = Math.abs(best - targetSec);
    for (let i = 1; i < bars.length; i++) {
      const diff = Math.abs(bars[i].time - targetSec);
      if (diff < bestDiff) {
        best = bars[i].time;
        bestDiff = diff;
      }
    }
    return best;
  }

  function nextBarTime(bars, tSec) {
    if (!bars || !bars.length) return tSec + 300;
    for (let i = 0; i < bars.length; i++) {
      if (bars[i].time > tSec) return bars[i].time;
    }
    const step = bars.length >= 2 ? Math.max(60, bars[bars.length - 1].time - bars[bars.length - 2].time) : 300;
    return tSec + step * 2;
  }

  /* Primitiva nativa Lightweight Charts v4.2.1 para dibujar cuadros de Riesgo y Beneficio */
  class TradeBoxesPrimitive {
    constructor(chart, series, boxes) {
      this._chart = chart;
      this._series = series;
      this._boxes = boxes || [];
    }
    paneViews() {
      const self = this;
      return [
        {
          zOrder: () => "bottom",
          renderer: () => ({
            draw: (target) => {
              target.useMediaCoordinateSpace((scope) => {
                const ctx = scope.context;
                const ts = self._chart.timeScale();
                for (let i = 0; i < self._boxes.length; i++) {
                  const bx = self._boxes[i];
                  let x1 = ts.timeToCoordinate(bx.tStart);
                  let x2 = ts.timeToCoordinate(bx.tEnd);
                  const y1 = self._series.priceToCoordinate(bx.p1);
                  const y2 = self._series.priceToCoordinate(bx.p2);
                  if (x1 === null && x2 !== null) x1 = Math.max(0, x2 - 48);
                  if (x2 === null && x1 !== null) x2 = Math.min(scope.mediaSize.width, x1 + 48);
                  if (x1 === null || x2 === null || y1 === null || y2 === null) continue;
                  const rx = Math.min(x1, x2);
                  const rw = Math.max(Math.abs(x2 - x1), 18);
                  const ry = Math.min(y1, y2);
                  const rh = Math.max(Math.abs(y2 - y1), 2);
                  ctx.save();
                  ctx.fillStyle = bx.fill;
                  ctx.fillRect(rx, ry, rw, rh);
                  ctx.strokeStyle = bx.stroke;
                  ctx.lineWidth = 1.25;
                  ctx.setLineDash([4, 3]);
                  ctx.strokeRect(rx, ry, rw, rh);
                  if (bx.label && rh >= 14) {
                    ctx.fillStyle = bx.stroke;
                    ctx.font = "600 11px Inter, sans-serif";
                    ctx.fillText(bx.label, rx + 5, ry + 13);
                  }
                  ctx.restore();
                }
              });
            },
          }),
        },
      ];
    }
  }

  window.renderFinancialChart = function renderFinancialChart(containerId, payload, overlays) {
    const el = document.getElementById(containerId);
    if (!el) return;

    const prevInst = financialCharts[containerId];
    if (prevInst) {
      if (prevInst.resizeObs) prevInst.resizeObs.disconnect();
      if (prevInst.chart) prevInst.chart.remove();
      delete financialCharts[containerId];
    }
    let priceLines = [];

    if (!window.LightweightCharts) {
      el.innerHTML =
        '<div style="padding:28px;text-align:center;color:#B91C1C;font-size:13.5px;">' +
        "Error cargando librería Lightweight Charts. Verifique /static/vendor/lightweight-charts.js." +
        "</div>";
      return;
    }

    const bars = dedupeSortBars(payload && payload.bars);
    if (!bars.length) {
      const msg = (payload && (payload.market_status_message || payload.mt5_error)) || "Sin velas disponibles para mostrar en este período.";
      el.innerHTML =
        '<div style="height:100%;min-height:260px;display:flex;align-items:center;justify-content:center;padding:24px;text-align:center;color:#475569;font-size:14px;">' +
        msg.replace(/</g, "&lt;") +
        "</div>";
      return;
    }

    el.innerHTML = "";
    const ov = Object.assign({
      levels: true, m15Swings: true, eqZones: true, consumedLevels: false,
      sessions: true, orb: true, pivots: true, setups: true,
      smcStructure: true, smcFvg: true, smcOb: true, smcPremiumDiscount: true, smcOrders: true
    }, overlays || {});
    // Gráficos SMC y de auditoría mantienen tema claro (#FFFFFF) y letras negras (#0A0D14)
    const tc = { bg: "#FFFFFF", text: "#0A0D14", grid: "#F1F5F9", border: "#CBD5E1" };
    const chartH = el.clientHeight > 220 ? el.clientHeight : 520;

    const chart = window.LightweightCharts.createChart(el, {
      width: safeWidth(el),
      height: chartH,
      layout: { background: { color: tc.bg }, textColor: tc.text },
      grid: { vertLines: { color: tc.grid }, horzLines: { color: tc.grid } },
      crosshair: { mode: window.LightweightCharts.CrosshairMode.Normal },
      rightPriceScale: { borderColor: tc.border },
      timeScale: {
        borderColor: tc.border,
        timeVisible: true,
        secondsVisible: false,
      },
      localization: { timeFormatter: argTimeFormatter },
    });

    const candleSeries = chart.addCandlestickSeries({
      upColor: "#059669",
      downColor: "#DC2626",
      borderVisible: false,
      wickUpColor: "#059669",
      wickDownColor: "#DC2626",
    });
    candleSeries.setData(bars);

    const addLine = (price, title, color, style) => {
      if (price === null || price === undefined || !isFinite(Number(price))) return;
      const ln = candleSeries.createPriceLine({
        price: Number(price),
        color: color,
        lineWidth: 1,
        lineStyle: style != null ? style : 2,
        axisLabelVisible: true,
        title: title,
      });
      priceLines.push(ln);
    };

    const eqZoneBoxes = [];
    const minBarT0 = bars[0].time;
    const maxBarT0 = bars[bars.length - 1].time;

    // 1) Niveles de liquidez (PDH/PDL, Sesiones, M15 Swings, Equal Highs/Lows)
    (payload.levels || []).slice(0, 32).forEach((lvl) => {
      const st = String(lvl.status || "AVAILABLE");
      const isConsumed = st !== "AVAILABLE" && st !== "IN_PROGRESS";
      if (isConsumed && !ov.consumedLevels) return;
      const lbl = (() => {
        try {
          return JSON.parse(lvl.merged_labels_json || "[]").join("/") || lvl.level_type;
        } catch (e) {
          return lvl.level_type;
        }
      })();
      const cat = String(lvl.category || "");
      const isEq = cat === "M15_EQUAL_LEVELS" || lbl.includes("EQUAL");
      const isM15Sw = cat === "M15_STRUCTURE" || (lbl.includes("M15_SWING") && !isEq);
      if (isEq && !ov.eqZones) return;
      if (isM15Sw && !ov.m15Swings) return;
      if (!isEq && !isM15Sw && !ov.levels) return;

      const isHigh = lvl.direction_side === "HIGH";
      let color = isHigh ? "#DC2626" : "#2563EB";
      if (lbl.includes("PDH") || lbl.includes("PDL")) color = "#D97706";
      else if (isEq) color = "#7C3AED";
      else if (isM15Sw) color = "#0F766E";
      if (isConsumed) color = "#94A3B8";
      addLine(lvl.price, lbl + " (" + st + ")", color, isConsumed ? 3 : (isM15Sw ? 1 : 0));

      const zLo = lvl.zone_low != null ? Number(lvl.zone_low) : Number(lvl.price);
      const zHi = lvl.zone_high != null ? Number(lvl.zone_high) : Number(lvl.price);
      if (ov.eqZones && isEq && zHi > zLo) {
        eqZoneBoxes.push({
          tStart: Math.max(minBarT0, Number(lvl.available_from_utc || minBarT0)),
          tEnd: maxBarT0,
          p1: zLo,
          p2: zHi,
          fill: isConsumed ? "rgba(148, 163, 184, 0.08)" : "rgba(124, 58, 237, 0.11)",
          stroke: color,
          label: lbl,
        });
      }
    });
    if (eqZoneBoxes.length && typeof candleSeries.attachPrimitive === "function") {
      candleSeries.attachPrimitive(new TradeBoxesPrimitive(chart, candleSeries, eqZoneBoxes));
    }

    // 1b) Zonas SMC (FVG y Order Blocks) y Dealing Range (Premium / Discount / OTE)
    const smcBoxes = [];
    (payload.smc_zones || []).slice(0, 40).forEach((z) => {
      const zKind = String(z.zone_kind || "FVG");
      if (zKind === "FVG" && !ov.smcFvg) return;
      if (zKind === "OB" && !ov.smcOb) return;
      const zSt = String(z.status || "AVAILABLE");
      const isTerm = zSt === "MITIGATED" || zSt === "INVALIDATED" || zSt === "EXPIRED";
      if (isTerm && !ov.consumedLevels && zKind === "FVG") {
        // Mostrar igualmente las zonas mitigadas/vencidas diferenciadas visualmente si SMC está activo
      }
      const zAvail = Number(z.available_from_utc || minBarT0);
      if (zAvail > maxBarT0) return;
      const zEndRaw = z.mitigated_at_utc || z.invalidated_at_utc || z.expired_at_utc || maxBarT0;
      const t0 = nearestBarTime(bars, Math.max(minBarT0, zAvail));
      const t1 = Math.max(t0 + 60, nearestBarTime(bars, Math.min(maxBarT0, Number(zEndRaw))));
      let fill = zKind === "FVG" ? "rgba(13, 148, 136, 0.16)" : "rgba(124, 58, 237, 0.16)";
      let stroke = zKind === "FVG" ? "#0D9488" : "#7C3AED";
      if (zSt === "PARTIALLY_MITIGATED") { fill = "rgba(217, 119, 6, 0.16)"; stroke = "#B45309"; }
      else if (zSt === "MITIGATED") { fill = "rgba(100, 116, 139, 0.10)"; stroke = "#64748B"; }
      else if (zSt === "INVALIDATED") { fill = "rgba(220, 38, 38, 0.08)"; stroke = "#DC2626"; }
      else if (zSt === "EXPIRED") { fill = "rgba(148, 163, 184, 0.07)"; stroke = "#94A3B8"; }
      smcBoxes.push({
        tStart: t0,
        tEnd: t1,
        p1: Number(z.zone_low),
        p2: Number(z.zone_high),
        fill: fill,
        stroke: stroke,
        label: zKind + " " + z.direction + " (" + zSt + ")",
      });
    });
    if (ov.smcPremiumDiscount && payload.dealing_range) {
      const dr = payload.dealing_range;
      if (dr.range_high != null) addLine(dr.range_high, "DR High (Premium)", "#DC2626", 3);
      if (dr.equilibrium != null) addLine(dr.equilibrium, "Equilibrium 50%", "#0F172A", 2);
      if (dr.range_low != null) addLine(dr.range_low, "DR Low (Discount)", "#059669", 3);
      if (dr.ote_buy_low != null && dr.ote_buy_high != null) {
        smcBoxes.push({
          tStart: minBarT0,
          tEnd: maxBarT0,
          p1: Number(dr.ote_buy_low),
          p2: Number(dr.ote_buy_high),
          fill: "rgba(37, 99, 235, 0.06)",
          stroke: "#2563EB",
          label: "OTE 62-79% BUY",
        });
      }
      if (dr.ote_sell_low != null && dr.ote_sell_high != null) {
        smcBoxes.push({
          tStart: minBarT0,
          tEnd: maxBarT0,
          p1: Number(dr.ote_sell_low),
          p2: Number(dr.ote_sell_high),
          fill: "rgba(220, 38, 38, 0.06)",
          stroke: "#DC2626",
          label: "OTE 62-79% SELL",
        });
      }
    }
    if (smcBoxes.length && typeof candleSeries.attachPrimitive === "function") {
      candleSeries.attachPrimitive(new TradeBoxesPrimitive(chart, candleSeries, smcBoxes));
    }

    // 1c) Órdenes Limit SMC pendientes / expiradas / canceladas
    if (ov.smcOrders && (payload.smc_orders || []).length) {
      (payload.smc_orders || []).slice(0, 8).forEach((ord) => {
        const stO = String(ord.state || "PLACED");
        const colO = stO === "PLACED" ? "#FF6600" : (stO === "FILLED" ? "#059669" : "#64748B");
        addLine(ord.requested_price, ord.direction + " LIMIT #" + ord.order_ticket + " (" + stO + ")", colO, stO === "PLACED" ? 0 : 3);
        if (stO === "PLACED") {
          if (ord.sl_price) addLine(ord.sl_price, "SL Limit #" + ord.order_ticket, "#DC2626", 2);
          if (ord.tp_price) addLine(ord.tp_price, "TP Limit #" + ord.order_ticket, "#059669", 2);
        }
      });
    }

    // 2) Rangos de sesiones Asia / Londres / Nueva York
    if (ov.sessions) {
      (payload.sessions || []).slice(0, 6).forEach((s) => {
        if (s.high != null) addLine(s.high, s.session_name + " H" + (s.status === "FORMING" ? " (Prov.)" : ""), "#9333EA", s.status === "FORMING" ? 1 : 3);
        if (s.low != null) addLine(s.low, s.session_name + " L" + (s.status === "FORMING" ? " (Prov.)" : ""), "#9333EA", s.status === "FORMING" ? 1 : 3);
      });
    }

    // 3) Opening Range NAS100
    if (ov.orb && payload.symbol === "NAS100") {
      (payload.opening_ranges || []).slice(0, 2).forEach((or) => {
        if (or.or_high != null) addLine(or.or_high, "OR High (" + or.operational_date + ")", "#059669", 0);
        if (or.or_low != null) addLine(or.or_low, "OR Low (" + or.operational_date + ")", "#DC2626", 0);
      });
    }

    const markers = [];
    const minBarT = bars[0].time;
    const maxBarT = bars[bars.length - 1].time;

    // 4) Pivotes 2+2 (actuales y M15)
    if (ov.pivots) {
      (payload.pivots || []).forEach((p) => {
        const bt = nearestBarTime(bars, Number(p.bar_open_time));
        if (Number(p.bar_open_time) < minBarT || Number(p.bar_open_time) > maxBarT) return;
        markers.push({
          time: bt,
          position: p.kind === "HIGH" ? "aboveBar" : "belowBar",
          color: p.kind === "HIGH" ? "#B45309" : "#1D4ED8",
          shape: p.kind === "HIGH" ? "arrowDown" : "arrowUp",
          text: p.kind === "HIGH" ? "SH" : "SL",
        });
      });
    }
    if (ov.m15Swings && payload.timeframe !== "M15") {
      (payload.m15_pivots || []).forEach((p) => {
        if (Number(p.bar_open_time) < minBarT || Number(p.bar_open_time) > maxBarT) return;
        markers.push({
          time: nearestBarTime(bars, Number(p.bar_open_time)),
          position: p.kind === "HIGH" ? "aboveBar" : "belowBar",
          color: "#0F766E",
          shape: p.kind === "HIGH" ? "arrowDown" : "arrowUp",
          text: p.kind === "HIGH" ? "M15 H" : "M15 L",
        });
      });
    }

    // 4b) Marcadores de Estructura SMC: BOS / CHoCH / MSS y Swings HH/HL/LH/LL
    if (ov.smcStructure) {
      (payload.smc_events || []).forEach((ev) => {
        const bt = Number(ev.break_bar_open_utc || ev.confirmed_at_utc || 0);
        if (bt < minBarT || bt > maxBarT) return;
        const isBuy = ev.direction === "BUY";
        const kStr = String(ev.kind || "BOS");
        markers.push({
          time: nearestBarTime(bars, bt),
          position: isBuy ? "aboveBar" : "belowBar",
          color: kStr === "MSS" ? "#FF6600" : (kStr === "CHOCH" ? "#7C3AED" : (isBuy ? "#059669" : "#DC2626")),
          shape: isBuy ? "arrowUp" : "arrowDown",
          text: kStr + (ev.is_displacement ? " (DISP)" : ""),
        });
      });
      // Etiquetar swings H1 (HH/HL/LH/LL)
      let prevHi = null, prevLo = null;
      (payload.h1_pivots || []).slice().sort((a, b) => Number(a.bar_open_time) - Number(b.bar_open_time)).forEach((p) => {
        const pr = Number(p.price);
        let lbl = p.kind === "HIGH" ? "H1 SH" : "H1 SL";
        if (p.kind === "HIGH") {
          if (prevHi != null) lbl = pr > prevHi ? "HH" : "LH";
          prevHi = pr;
        } else {
          if (prevLo != null) lbl = pr > prevLo ? "HL" : "LL";
          prevLo = pr;
        }
        const ptT = Number(p.bar_open_time);
        if (ptT >= minBarT && ptT <= maxBarT) {
          markers.push({
            time: nearestBarTime(bars, ptT),
            position: p.kind === "HIGH" ? "aboveBar" : "belowBar",
            color: "#0A0D14",
            shape: "circle",
            text: lbl,
          });
        }
      });
    }

    // 5) Setups estratégicos (Barrido/Rechazo, Confirmación M1 / Ruptura ORB, Retesteo, Gatillo)
    if (ov.setups) {
      const setupList = payload.selected_setup ? [payload.selected_setup] : (payload.setups || []);
      setupList.forEach((s) => {
        if (!s) return;
        const isRej = String(s.setup_type || "") === "LIQUIDITY_REJECTION";
        const wickPct = s.wick_ratio != null ? " " + Math.round(Number(s.wick_ratio) * 100) + "%" : "";
        if (s.mss_level != null) {
          addLine(s.mss_level, s.engine_type === "MOTOR_B_ORB" ? "Nivel ORB" : "Nivel Conf.", "#7C3AED", 1);
        }
        if (s.sweep_bar_time && s.sweep_bar_time >= minBarT && s.sweep_bar_time <= maxBarT) {
          markers.push({
            time: nearestBarTime(bars, s.sweep_bar_time),
            position: s.direction === "BUY" ? "belowBar" : "aboveBar",
            color: "#FF6600",
            shape: "circle",
            text: isRej ? ("Rechazo" + wickPct) : "Barrido",
          });
        }
        if (!isRej && s.reclaim_bar_time && s.reclaim_bar_time >= minBarT && s.reclaim_bar_time <= maxBarT) {
          markers.push({
            time: nearestBarTime(bars, s.reclaim_bar_time),
            position: s.direction === "BUY" ? "belowBar" : "aboveBar",
            color: "#0284C7",
            shape: "square",
            text: "Recup",
          });
        }
        if (s.mss_bar_time && s.mss_bar_time >= minBarT && s.mss_bar_time <= maxBarT) {
          const engV = String(payload.engine_version || s.engine_version || "");
          const isDirectM1 = engV.startsWith("1.1") || engV.startsWith("1.2");
          markers.push({
            time: nearestBarTime(bars, s.mss_bar_time),
            position: s.direction === "BUY" ? "aboveBar" : "belowBar",
            color: "#7C3AED",
            shape: s.direction === "BUY" ? "arrowUp" : "arrowDown",
            text: s.engine_type === "MOTOR_B_ORB" ? "Break ORB" : (isDirectM1 ? "Conf. M1" : "MSS"),
          });
        }
        const rtTs = s.retest_bar_time || s.derived_retest_ts;
        if (rtTs && rtTs >= minBarT && rtTs <= maxBarT) {
          markers.push({
            time: nearestBarTime(bars, rtTs),
            position: s.direction === "BUY" ? "belowBar" : "aboveBar",
            color: "#0D9488",
            shape: "circle",
            text: "Retest",
          });
        }
        if (s.trigger_bar_time && s.trigger_bar_time >= minBarT && s.trigger_bar_time <= maxBarT) {
          markers.push({
            time: nearestBarTime(bars, s.trigger_bar_time),
            position: s.direction === "BUY" ? "belowBar" : "aboveBar",
            color: "#4F46E5",
            shape: "arrowUp",
            text: "Gatillo",
          });
        }
      });
    }

    // 6) Operación seleccionada: líneas Entrada/SL/TP + rectángulos riesgo/beneficio + marcadores entrada/salida
    const trade = payload.selected_trade;
    if (trade) {
      addLine(trade.entry_price, "ENTRADA " + trade.direction, "#1D4ED8", 0);
      addLine(trade.sl_initial, "SL (-$" + Number(trade.risk_usd || 0).toFixed(2) + ")", "#DC2626", 0);
      addLine(trade.tp_initial, "TP (" + Number(trade.planned_rr || trade.fill_rr || 0).toFixed(2) + "R)", "#059669", 0);

      const tIn = nearestBarTime(bars, Number(trade.open_time_utc));
      const tOutRaw = trade.close_time_utc ? nearestBarTime(bars, Number(trade.close_time_utc)) : maxBarT;
      const tEndBox = tOutRaw > tIn ? tOutRaw : nextBarTime(bars, tIn);

      if (typeof candleSeries.attachPrimitive === "function") {
        candleSeries.attachPrimitive(
          new TradeBoxesPrimitive(chart, candleSeries, [
            {
              tStart: tIn,
              tEnd: tEndBox,
              p1: Number(trade.entry_price),
              p2: Number(trade.sl_initial),
              fill: "rgba(220, 38, 38, 0.14)",
              stroke: "#DC2626",
              label: "Riesgo (-$" + Number(trade.risk_usd || 0).toFixed(2) + ")",
            },
            {
              tStart: tIn,
              tEnd: tEndBox,
              p1: Number(trade.entry_price),
              p2: Number(trade.tp_initial),
              fill: "rgba(5, 150, 105, 0.11)",
              stroke: "#059669",
              label: "Beneficio (" + Number(trade.planned_rr || trade.fill_rr || 0).toFixed(2) + "R)",
            },
          ])
        );
      }

      markers.push({
        time: tIn,
        position: trade.direction === "BUY" ? "belowBar" : "aboveBar",
        color: "#1D4ED8",
        shape: trade.direction === "BUY" ? "arrowUp" : "arrowDown",
        text: "IN @" + trade.entry_price,
      });
      if (trade.close_time_utc) {
        markers.push({
          time: tOutRaw,
          position: trade.direction === "BUY" ? "aboveBar" : "belowBar",
          color: Number(trade.net_pnl) >= 0 ? "#059669" : "#DC2626",
          shape: "circle",
          text: "OUT " + (Number(trade.net_pnl) >= 0 ? "+" : "") + Number(trade.net_pnl).toFixed(2),
        });
      }
      if (trade.mfe_ts_utc && Number(trade.mfe_ts_utc) >= minBarT && Number(trade.mfe_ts_utc) <= maxBarT) {
        markers.push({
          time: nearestBarTime(bars, Number(trade.mfe_ts_utc)),
          position: trade.direction === "BUY" ? "aboveBar" : "belowBar",
          color: "#059669",
          shape: "circle",
          text: "MFE " + Number(trade.mfe_r || 0).toFixed(2) + "R",
        });
      }
      if (trade.mae_ts_utc && Number(trade.mae_ts_utc) >= minBarT && Number(trade.mae_ts_utc) <= maxBarT) {
        markers.push({
          time: nearestBarTime(bars, Number(trade.mae_ts_utc)),
          position: trade.direction === "BUY" ? "belowBar" : "aboveBar",
          color: "#B91C1C",
          shape: "circle",
          text: "MAE " + Number(trade.mae_r || 0).toFixed(2) + "R",
        });
      }
    }

    if (markers.length) {
      markers.sort((a, b) => a.time - b.time);
      candleSeries.setMarkers(markers);
    }

    chart.timeScale().fitContent();

    let resizeObs = null;
    if (window.ResizeObserver) {
      resizeObs = new ResizeObserver(() => {
        if (chart && el) {
          chart.applyOptions({ width: safeWidth(el) });
        }
      });
      resizeObs.observe(el);
    }
    financialCharts[containerId] = { chart: chart, resizeObs: resizeObs };
  };

  window.renderEquityCurve = function renderEquityCurve(containerId, curvePoints) {
    const el = document.getElementById(containerId);
    if (!el || !window.LightweightCharts) return;
    if (curveResizeObs) { curveResizeObs.disconnect(); curveResizeObs = null; }
    if (curveChart) { curveChart.remove(); curveChart = null; }
    const tc = themeColors();
    curveChart = window.LightweightCharts.createChart(el, {
      width: safeWidth(el),
      height: 260,
      layout: { background: { color: tc.bg }, textColor: tc.text },
      grid: { vertLines: { color: tc.grid }, horzLines: { color: tc.grid } },
      rightPriceScale: { borderColor: tc.border },
      timeScale: { borderColor: tc.border, timeVisible: true },
      localization: { timeFormatter: argTimeFormatter },
    });
    const area = curveChart.addAreaSeries({
      lineColor: "#FF6600",
      topColor: "rgba(255, 102, 0, 0.28)",
      bottomColor: "rgba(255, 102, 0, 0.02)",
      lineWidth: 2,
    });
    const data = (curvePoints || []).map((pt) => ({
      time: Number(pt.time_utc),
      value: Number(pt.cumulative_usd),
    }));
    for (let i = 1; i < data.length; i++) {
      if (data[i].time <= data[i - 1].time) data[i].time = data[i - 1].time + 1;
    }
    if (data.length) area.setData(data);
    curveChart.timeScale().fitContent();
    if (window.ResizeObserver) {
      curveResizeObs = new ResizeObserver(() => { if (curveChart && el) curveChart.applyOptions({ width: safeWidth(el) }); });
      curveResizeObs.observe(el);
    }
  };

  window.renderDrawdownCurve = function renderDrawdownCurve(containerId, ddPoints) {
    const el = document.getElementById(containerId);
    if (!el || !window.LightweightCharts) return;
    if (ddResizeObs) { ddResizeObs.disconnect(); ddResizeObs = null; }
    if (ddChart) { ddChart.remove(); ddChart = null; }
    const tc = themeColors();
    ddChart = window.LightweightCharts.createChart(el, {
      width: safeWidth(el),
      height: 260,
      layout: { background: { color: tc.bg }, textColor: tc.text },
      grid: { vertLines: { color: tc.grid }, horzLines: { color: tc.grid } },
      rightPriceScale: { borderColor: tc.border },
      timeScale: { borderColor: tc.border, timeVisible: true },
      localization: { timeFormatter: argTimeFormatter },
    });
    const area = ddChart.addAreaSeries({
      lineColor: "#DC2626",
      topColor: "rgba(220, 38, 38, 0.28)",
      bottomColor: "rgba(220, 38, 38, 0.02)",
      lineWidth: 2,
    });
    const data = (ddPoints || []).map((pt) => ({
      time: Number(pt.time_utc),
      value: -Math.abs(Number(pt.drawdown_usd || 0)),
    }));
    for (let i = 1; i < data.length; i++) {
      if (data[i].time <= data[i - 1].time) data[i].time = data[i - 1].time + 1;
    }
    if (data.length) area.setData(data);
    ddChart.timeScale().fitContent();
    if (window.ResizeObserver) {
      ddResizeObs = new ResizeObserver(() => { if (ddChart && el) ddChart.applyOptions({ width: safeWidth(el) }); });
      ddResizeObs.observe(el);
    }
  };
})();
