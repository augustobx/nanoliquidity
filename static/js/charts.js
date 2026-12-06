/* Módulo de gráficos interactivos financieros usando Lightweight Charts */
(function () {
  "use strict";

  let mainChart = null;
  let candleSeries = null;
  let priceLines = [];
  let curveChart = null;
  let ddChart = null;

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

  window.renderFinancialChart = function renderFinancialChart(containerId, payload, overlays) {
    const el = document.getElementById(containerId);
    if (!el || !window.LightweightCharts) return;

    if (mainChart) {
      mainChart.remove();
      mainChart = null;
      candleSeries = null;
      priceLines = [];
    }

    const tc = themeColors();
    mainChart = window.LightweightCharts.createChart(el, {
      width: el.clientWidth,
      height: 520,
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

    candleSeries = mainChart.addCandlestickSeries({
      upColor: "#059669",
      downColor: "#DC2626",
      borderVisible: false,
      wickUpColor: "#059669",
      wickDownColor: "#DC2626",
    });

    const bars = (payload.bars || []).slice().sort((a, b) => a.time - b.time);
    candleSeries.setData(bars);

    const addLine = (price, title, color, style) => {
      if (price === null || price === undefined || !isFinite(price)) return;
      const ln = candleSeries.createPriceLine({
        price: Number(price),
        color: color,
        lineWidth: 1,
        lineStyle: style || 2,
        axisLabelVisible: true,
        title: title,
      });
      priceLines.push(ln);
    };

    // Superponer PDH / PDL y sesiones
    if (overlays.levels) {
      (payload.levels || []).forEach((lvl) => {
        const lbl = (() => {
          try {
            return JSON.parse(lvl.merged_labels_json || "[]").join("/") || lvl.level_type;
          } catch (e) {
            return lvl.level_type;
          }
        })();
        const isHigh = lvl.direction_side === "HIGH";
        let color = isHigh ? "#DC2626" : "#2563EB";
        if (lbl.includes("PDH") || lbl.includes("PDL")) color = "#D97706";
        addLine(lvl.price, lbl + " (" + lvl.status + ")", color, lvl.status === "AVAILABLE" ? 0 : 2);
      });
    }

    if (overlays.sessions) {
      (payload.sessions || []).forEach((s) => {
        if (s.status === "FORMING") {
          addLine(s.high, s.session_name + " H (Prov.)", "#9333EA", 1);
          addLine(s.low, s.session_name + " L (Prov.)", "#9333EA", 1);
        }
      });
    }

    if (overlays.orb && payload.symbol === "NAS100") {
      (payload.opening_ranges || []).slice(0, 1).forEach((or) => {
        if (or.or_high != null) addLine(or.or_high, "OR High (" + or.operational_date + ")", "#059669", 0);
        if (or.or_low != null) addLine(or.or_low, "OR Low (" + or.operational_date + ")", "#DC2626", 0);
      });
    }

    const markers = [];
    if (overlays.pivots && bars.length) {
      const minBarT = bars[0].time;
      const maxBarT = bars[bars.length - 1].time;
      (payload.pivots || []).forEach((p) => {
        if (p.bar_open_time < minBarT || p.bar_open_time > maxBarT) return;
        markers.push({
          time: p.bar_open_time,
          position: p.kind === "HIGH" ? "aboveBar" : "belowBar",
          color: p.kind === "HIGH" ? "#B45309" : "#1D4ED8",
          shape: p.kind === "HIGH" ? "arrowDown" : "arrowUp",
          text: p.kind === "HIGH" ? "SH" : "SL",
        });
      });
    }

    if (overlays.setups && bars.length) {
      const minBarT = bars[0].time;
      const maxBarT = bars[bars.length - 1].time;
      (payload.setups || []).forEach((s) => {
        if (s.sweep_bar_time && s.sweep_bar_time >= minBarT && s.sweep_bar_time <= maxBarT) {
          markers.push({
            time: s.sweep_bar_time,
            position: s.direction === "BUY" ? "belowBar" : "aboveBar",
            color: "#FF6600",
            shape: "circle",
            text: "Barrido",
          });
        }
        if (s.reclaim_bar_time && s.reclaim_bar_time >= minBarT && s.reclaim_bar_time <= maxBarT) {
          markers.push({
            time: s.reclaim_bar_time,
            position: s.direction === "BUY" ? "belowBar" : "aboveBar",
            color: "#0284C7",
            shape: "square",
            text: "Recup",
          });
        }
        if (s.mss_bar_time && s.mss_bar_time >= minBarT && s.mss_bar_time <= maxBarT) {
          markers.push({
            time: s.mss_bar_time,
            position: s.direction === "BUY" ? "aboveBar" : "belowBar",
            color: "#7C3AED",
            shape: s.direction === "BUY" ? "arrowUp" : "arrowDown",
            text: s.engine_type === "MOTOR_B_ORB" ? "Break" : "MSS",
          });
        }
      });
    }

    const trade = payload.selected_trade;
    if (trade) {
      addLine(trade.entry_price, "ENTRADA " + trade.direction, "#1D4ED8", 0);
      addLine(trade.sl_initial, "SL (" + trade.risk_usd.toFixed(2) + " USD)", "#DC2626", 0);
      addLine(trade.tp_initial, "TP (" + Number(trade.fill_rr).toFixed(2) + "R)", "#059669", 0);

      // Bandas visuales diferenciadas de riesgo y beneficio (PriceLines + marcadores entrada/cierre)
      if (bars.length) {
        markers.push({
          time: nearestBarTime(bars, trade.open_time_utc),
          position: trade.direction === "BUY" ? "belowBar" : "aboveBar",
          color: "#1D4ED8",
          shape: trade.direction === "BUY" ? "arrowUp" : "arrowDown",
          text: "IN @" + trade.entry_price,
        });
        if (trade.close_time_utc) {
          markers.push({
            time: nearestBarTime(bars, trade.close_time_utc),
            position: trade.direction === "BUY" ? "aboveBar" : "belowBar",
            color: trade.net_pnl >= 0 ? "#059669" : "#DC2626",
            shape: "circle",
            text: "OUT " + (trade.net_pnl >= 0 ? "+" : "") + Number(trade.net_pnl).toFixed(2),
          });
        }
      }
    }

    if (markers.length) {
      markers.sort((a, b) => a.time - b.time);
      candleSeries.setMarkers(markers);
    }

    mainChart.timeScale().fitContent();
    window.addEventListener("resize", function () {
      if (mainChart && el) mainChart.applyOptions({ width: el.clientWidth });
    });
  };

  function nearestBarTime(bars, targetSec) {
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

  window.renderEquityCurve = function renderEquityCurve(containerId, curvePoints) {
    const el = document.getElementById(containerId);
    if (!el || !window.LightweightCharts) return;
    if (curveChart) {
      curveChart.remove();
      curveChart = null;
    }
    const tc = themeColors();
    curveChart = window.LightweightCharts.createChart(el, {
      width: el.clientWidth,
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
    const data = (curvePoints || []).map((pt, idx) => ({
      time: pt.time_utc + idx * 0.001 > pt.time_utc ? pt.time_utc + idx : pt.time_utc,
      value: pt.cumulative_usd,
    }));
    // Asegurar timestamps estrictamente crecientes para Lightweight Charts
    for (let i = 1; i < data.length; i++) {
      if (data[i].time <= data[i - 1].time) data[i].time = data[i - 1].time + 1;
    }
    area.setData(data);
    curveChart.timeScale().fitContent();
  };

  window.renderDrawdownCurve = function renderDrawdownCurve(containerId, ddPoints) {
    const el = document.getElementById(containerId);
    if (!el || !window.LightweightCharts) return;
    if (ddChart) {
      ddChart.remove();
      ddChart = null;
    }
    const tc = themeColors();
    ddChart = window.LightweightCharts.createChart(el, {
      width: el.clientWidth,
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
      time: pt.time_utc,
      value: -Math.abs(Number(pt.drawdown_usd || 0)),
    }));
    for (let i = 1; i < data.length; i++) {
      if (data[i].time <= data[i - 1].time) data[i].time = data[i - 1].time + 1;
    }
    area.setData(data);
    ddChart.timeScale().fitContent();
  };
})();
