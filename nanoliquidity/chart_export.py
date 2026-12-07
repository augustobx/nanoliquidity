"""Exportador de imágenes PNG de auditoría (M15 y M1) y ZIP visual para operaciones de backtest."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime
from typing import Any

import matplotlib
matplotlib.use("Agg")
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from .accounting import AccountingService
from .backtest import BacktestStore, _resolve_run_files, get_backtest_setup_chart, get_backtest_trade_chart, load_backtest_report
from .db import Database
from .history_downloader import HistoryWarehouse
from .time_utils import TZ_ARG, UTC


def _fmt_arg_short(ts_sec: int) -> str:
    return datetime.fromtimestamp(int(ts_sec), tz=UTC).astimezone(TZ_ARG).strftime("%d/%m %H:%M")


def _fmt_arg_full(ts_sec: int) -> str:
    return datetime.fromtimestamp(int(ts_sec), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")


def _index_bar_pos(bars: list[dict[str, Any]], target_ts: int) -> int:
    if not bars:
        return 0
    best_i = 0
    best_d = abs(int(bars[0]["time"]) - int(target_ts))
    for i, b in enumerate(bars):
        d = abs(int(b["time"]) - int(target_ts))
        if d < best_d:
            best_d = d
            best_i = i
    return best_i


def render_trade_png(
    chart_payload: dict[str, Any],
    timeframe: str,
) -> bytes:
    """Renderiza una imagen PNG de alta resolución en tema claro con velas, niveles, cuadros riesgo/beneficio y anotaciones."""
    trade = chart_payload["selected_trade"]
    bars = chart_payload.get("bars") or []
    sym = str(chart_payload["symbol"])
    pid = int(trade["position_id"])
    direction = str(trade["direction"])
    mod = str(trade["modality"])
    entry = float(trade["entry_price"])
    exit_px = float(trade["exit_price"]) if trade.get("exit_price") is not None else entry
    sl = float(trade["sl_initial"])
    tp = float(trade["tp_initial"])
    open_utc = int(trade["open_time_utc"])
    close_utc = int(trade.get("close_time_utc") or open_utc)
    net_pnl = float(trade.get("net_pnl") or 0.0)
    risk_usd = float(trade.get("risk_usd") or 0.0)
    planned_rr = float(trade.get("expected_rr") or trade.get("fill_rr") or 0.0)
    effective_rr = round(net_pnl / risk_usd, 2) if risk_usd > 0 else 0.0
    mfe_usd = float(trade.get("mfe_usd") or 0.0)
    mae_usd = float(trade.get("mae_usd") or 0.0)
    mfe_r = float(trade.get("mfe_r") or 0.0)
    mae_r = float(trade.get("mae_r") or 0.0)
    digits = 1 if sym == "NAS100" else 2

    # Recortar ventana legible centrada en el contexto estratégico según TF
    if bars:
        i_open = _index_bar_pos(bars, open_utc)
        i_close = _index_bar_pos(bars, close_utc)
        pre_bars = 95 if timeframe == "M15" else 75
        post_bars = 25 if timeframe == "M15" else 20
        lo_i = max(0, i_open - pre_bars)
        hi_i = min(len(bars), max(i_close, i_open) + post_bars)
        bars = bars[lo_i:hi_i]

    fig = Figure(figsize=(14.4, 8.6), dpi=125, facecolor="#FFFFFF")
    ax = fig.add_axes([0.055, 0.145, 0.855, 0.725], facecolor="#FFFFFF")
    for sp in ("top", "right"):
        ax.spines[sp].set_color("#CBD5E1")
    for sp in ("bottom", "left"):
        ax.spines[sp].set_color("#64748B")
    ax.grid(True, linestyle="--", linewidth=0.55, color="#E2E8F0", alpha=0.9)
    ax.tick_params(colors="#0F172A", labelsize=8.5)
    ax.yaxis.tick_right()
    ax.yaxis.set_label_position("right")

    # Encabezado superior completo (tema claro, texto negro)
    eng_ver = str(chart_payload.get("engine_version") or trade.get("engine_version") or "1.0.0")
    pnl_sign = "+" if net_pnl >= 0 else ""
    tf_title = "Contexto General y Liquidez (M15)" if timeframe == "M15" else "Precisión Entrada / SL / TP / Salida (M1)"
    fig.text(
        0.055,
        0.955,
        f"NanoLiquidity V{eng_ver} — Operación #{pid} | {sym} {timeframe} | {mod} | {direction}",
        fontsize=13,
        fontweight="bold",
        color="#0F172A",
    )
    fig.text(
        0.055,
        0.922,
        f"{tf_title} · Apertura: {_fmt_arg_full(open_utc)} · Cierre: {_fmt_arg_full(close_utc)} ({trade.get('close_reason', '')})",
        fontsize=9.5,
        color="#334155",
    )
    fig.text(
        0.91,
        0.94,
        f"Neto: {pnl_sign}USD {net_pnl:.2f}\nRR Plan: {planned_rr:.2f}R | Efec: {effective_rr:.2f}R",
        fontsize=10.5,
        fontweight="bold",
        ha="right",
        va="top",
        color="#059669" if net_pnl >= 0 else "#DC2626",
    )

    if not bars:
        ax.text(
            0.5,
            0.5,
            f"Sin velas históricas {timeframe} disponibles en el rango de la operación #{pid}",
            ha="center",
            va="center",
            fontsize=12,
            color="#0F172A",
            transform=ax.transAxes,
        )
    else:
        n = len(bars)
        x_in = _index_bar_pos(bars, open_utc)
        x_out = max(x_in + 0.6, float(_index_bar_pos(bars, close_utc)))
        box_w = max(2.0, x_out - x_in)

        # 1) Cuadros visuales de riesgo y beneficio (detrás de las velas)
        risk_y0 = min(entry, sl)
        risk_h = abs(entry - sl)
        rew_y0 = min(entry, tp)
        rew_h = abs(tp - entry)
        ax.add_patch(
            Rectangle(
                (x_in, risk_y0),
                box_w,
                risk_h,
                facecolor=(0.86, 0.15, 0.15, 0.12),
                edgecolor="#DC2626",
                linewidth=1.0,
                linestyle="--",
                zorder=1,
            )
        )
        ax.add_patch(
            Rectangle(
                (x_in, rew_y0),
                box_w,
                rew_h,
                facecolor=(0.02, 0.59, 0.41, 0.10),
                edgecolor="#059669",
                linewidth=1.0,
                linestyle="--",
                zorder=1,
            )
        )

        # 2) Velas OHLC
        body_w = 0.62
        for i, b in enumerate(bars):
            o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
            col = "#059669" if c >= o else "#DC2626"
            ax.plot([i, i], [l, h], color=col, linewidth=0.95, zorder=3)
            bot = min(o, c)
            ht = max(abs(c - o), (h - l) * 0.04 if h > l else 0.01)
            ax.add_patch(Rectangle((i - body_w / 2.0, bot), body_w, ht, facecolor=col, edgecolor=col, linewidth=0.6, zorder=4))

        # 3) Niveles de liquidez, ORB y líneas Entrada / SL / TP
        prices_shown = [float(b["high"]) for b in bars] + [float(b["low"]) for b in bars] + [entry, sl, tp, exit_px]
        y_lo_data = min(float(b["low"]) for b in bars)
        y_hi_data = max(float(b["high"]) for b in bars)
        span_bars = max(y_hi_data - y_lo_data, abs(entry - sl) * 2.0, 1.0)
        view_min = min(y_lo_data, min(entry, sl, exit_px) - abs(entry - sl) * 0.4)
        view_max = max(y_hi_data, max(entry, sl, exit_px) + abs(entry - sl) * 0.4)
        # En M15 incluir TP completo si no aplasta las velas (>6x)
        if min(tp, sl) >= y_lo_data - span_bars * 3.5 and max(tp, sl) <= y_hi_data + span_bars * 3.5:
            view_min = min(view_min, sl, tp)
            view_max = max(view_max, sl, tp)

        for lvl in (chart_payload.get("levels") or [])[:16]:
            lp = float(lvl["price"])
            z_lo = float(lvl["zone_low"]) if lvl.get("zone_low") is not None else lp
            z_hi = float(lvl["zone_high"]) if lvl.get("zone_high") is not None else lp
            if z_hi < view_min or z_lo > view_max:
                continue
            try:
                lbl = "/".join(json.loads(lvl.get("merged_labels_json") or "[]")) or str(lvl["level_type"])
            except Exception:
                lbl = str(lvl["level_type"])
            cat = str(lvl.get("category") or "")
            is_daily_sess = ("PDH" in lbl or "PDL" in lbl or cat in ("DAILY", "SESSION"))
            is_eq = ("EQUAL" in lbl or cat == "M15_EQUAL_LEVELS")
            lcol = (
                "#D97706"
                if ("PDH" in lbl or "PDL" in lbl)
                else ("#7C3AED" if is_eq else ("#0F766E" if cat == "M15_STRUCTURE" else ("#991B1B" if lvl["direction_side"] == "HIGH" else "#1D4ED8")))
            )
            if z_hi > z_lo:
                ax.axhspan(z_lo, z_hi, facecolor=lcol, alpha=0.10, zorder=1)
            ax.axhline(lp, color=lcol, linestyle=":" if is_daily_sess else "-.", linewidth=1.05 if is_daily_sess else 0.85, alpha=0.85, zorder=2)
            ax.text(n - 0.5, lp, f" {lbl} ({round(lp, digits)})", color=lcol, fontsize=7.4, va="bottom", ha="right", clip_on=True, bbox=dict(boxstyle="round,pad=0.15", facecolor="#FFFFFF", edgecolor="none", alpha=0.78), zorder=6)

        if sym == "NAS100":
            for orow in (chart_payload.get("opening_ranges") or [])[:1]:
                if orow.get("or_high") is not None:
                    oh = float(orow["or_high"])
                    ax.axhline(oh, color="#047857", linestyle="-.", linewidth=1.0, zorder=2)
                    ax.text(0.5, oh, f" OR High {round(oh, digits)}", color="#047857", fontsize=7.8, va="bottom", zorder=6)
                if orow.get("or_low") is not None:
                    ol = float(orow["or_low"])
                    ax.axhline(ol, color="#B91C1C", linestyle="-.", linewidth=1.0, zorder=2)
                    ax.text(0.5, ol, f" OR Low {round(ol, digits)}", color="#B91C1C", fontsize=7.8, va="top", zorder=6)

        # 3b) Zonas SMC (FVG, OB) y Equilibrio Dealing Range cuando aplique
        t_win_lo = int(bars[0]["time"]) if bars else open_utc
        t_win_hi = int(bars[-1]["time"]) if bars else close_utc
        for z in (chart_payload.get("smc_zones") or [])[:12]:
            zlo = float(z.get("zone_low") or 0.0)
            zhi = float(z.get("zone_high") or 0.0)
            if zhi < view_min or zlo > view_max:
                continue
            z_avail = int(z.get("available_from_utc") or t_win_lo)
            if z_avail > t_win_hi:
                continue
            x_z0 = _index_bar_pos(bars, max(t_win_lo, z_avail))
            z_end_u = z.get("mitigated_at_utc") or z.get("invalidated_at_utc") or z.get("expired_at_utc") or t_win_hi
            x_z1 = max(x_z0 + 1.5, float(_index_bar_pos(bars, min(t_win_hi, int(z_end_u)))))
            z_kind = str(z.get("zone_kind") or "FVG")
            z_col = "#0D9488" if z_kind == "FVG" else "#7C3AED"
            z_st = str(z.get("status") or "AVAILABLE")
            alpha_z = 0.16 if z_st in ("AVAILABLE", "PARTIALLY_MITIGATED") else 0.07
            ax.add_patch(
                Rectangle(
                    (x_z0, min(zlo, zhi)),
                    max(1.5, x_z1 - x_z0),
                    max(abs(zhi - zlo), (view_max - view_min) * 0.004),
                    facecolor=z_col,
                    alpha=alpha_z,
                    edgecolor=z_col,
                    linewidth=0.8,
                    linestyle=":" if z_st in ("MITIGATED", "EXPIRED") else "-",
                    zorder=2,
                )
            )
            ax.text(x_z0 + 0.3, max(zlo, zhi), f" {z_kind} ({z_st})", color="#0F172A", fontsize=6.9, va="bottom", zorder=6)

        dr_ctx = chart_payload.get("dealing_range")
        if isinstance(dr_ctx, dict) and dr_ctx.get("equilibrium") is not None:
            eq_px = float(dr_ctx["equilibrium"])
            if view_min <= eq_px <= view_max:
                ax.axhline(eq_px, color="#475569", linestyle="-.", linewidth=0.9, alpha=0.8, zorder=2)
                ax.text(0.5, eq_px, f" Eq 50% ({round(eq_px, digits)})", color="#0F172A", fontsize=7.2, va="bottom", zorder=6)

        ax.axhline(entry, color="#1D4ED8", linestyle="-", linewidth=1.25, zorder=5)
        ax.axhline(sl, color="#DC2626", linestyle="--", linewidth=1.2, zorder=5)
        ax.axhline(tp, color="#059669", linestyle="--", linewidth=1.2, zorder=5)
        ax.text(max(0.5, x_in - 0.4), entry, f"ENTRADA {round(entry, digits)} ", ha="right", color="#1D4ED8", fontsize=8.2, fontweight="bold", va="bottom", clip_on=True, bbox=dict(boxstyle="round,pad=0.15", facecolor="#EFF6FF", edgecolor="#93C5FD"), zorder=7)
        ax.text(max(0.5, x_in - 0.4), sl, f"SL {round(sl, digits)} ", ha="right", color="#DC2626", fontsize=8.2, fontweight="bold", va="top", clip_on=True, bbox=dict(boxstyle="round,pad=0.15", facecolor="#FEF2F2", edgecolor="#FCA5A5"), zorder=7)
        if view_min <= tp <= view_max:
            ax.text(x_in, tp, f" TP {round(tp, digits)} ({planned_rr:.2f}R)", color="#059669", fontsize=8.2, fontweight="bold", va="bottom", clip_on=True, bbox=dict(boxstyle="round,pad=0.15", facecolor="#ECFDF5", edgecolor="#6EE7B7"), zorder=7)
        else:
            ax.text(0.99, 0.97 if tp > view_max else 0.03, f"TP objetivo ({'▲' if tp > view_max else '▼'}): {round(tp, digits)} ({planned_rr:.2f}R)", transform=ax.transAxes, ha="right", va="top" if tp > view_max else "bottom", color="#059669", fontsize=8.2, fontweight="bold", bbox=dict(boxstyle="round,pad=0.2", facecolor="#ECFDF5", edgecolor="#6EE7B7"), zorder=9)

        # 4) Anotaciones estratégicas registradas del setup + entrada y salida (escalonadas sin solaparse)
        ann_list: list[tuple[int, str, str, int]] = []  # (bar_ts, label, color, y_offset_dir)
        sel_setup = chart_payload.get("selected_setup") or {}
        t_min, t_max = int(bars[0]["time"]), int(bars[-1]["time"])
        is_rejection_setup = str(sel_setup.get("setup_type") or "") == "LIQUIDITY_REJECTION"
        wick_pct = f" ({round(float(sel_setup['wick_ratio']) * 100.0)}%)" if sel_setup.get("wick_ratio") is not None else ""
        if sel_setup.get("sweep_bar_time") and t_min <= int(sel_setup["sweep_bar_time"]) <= t_max:
            ann_list.append((int(sel_setup["sweep_bar_time"]), f"Rechazo{wick_pct}" if is_rejection_setup else "Barrido", "#EA580C", -1 if direction == "BUY" else 1))
        if not is_rejection_setup and sel_setup.get("reclaim_bar_time") and t_min <= int(sel_setup["reclaim_bar_time"]) <= t_max:
            ann_list.append((int(sel_setup["reclaim_bar_time"]), "Recup.", "#0284C7", -1 if direction == "BUY" else 1))
        if sel_setup.get("mss_bar_time") and t_min <= int(sel_setup["mss_bar_time"]) <= t_max:
            if sel_setup.get("engine_type") == "MOTOR_B_ORB":
                lbl_m = "Ruptura ORB"
            elif eng_ver.startswith("1.2"):
                lbl_m = "Conf. M1"
            elif eng_ver.startswith("1.1"):
                lbl_m = "Conf. M1 (2+2)"
            else:
                lbl_m = "MSS"
            ann_list.append((int(sel_setup["mss_bar_time"]), lbl_m, "#7C3AED", 1 if direction == "BUY" else -1))
        retest_ts = sel_setup.get("retest_bar_time") or sel_setup.get("derived_retest_ts")
        if retest_ts and t_min <= int(retest_ts) <= t_max:
            ann_list.append((int(retest_ts), "Retesteo", "#0D9488", -1 if direction == "BUY" else 1))
        if sel_setup.get("trigger_bar_time") and t_min <= int(sel_setup["trigger_bar_time"]) <= t_max:
            ann_list.append((int(sel_setup["trigger_bar_time"]), "Gatillo M1", "#4F46E5", 1 if direction == "BUY" else -1))

        placed_slots: list[tuple[int, int]] = []
        for bts, lbl, col, ydir in ann_list:
            xi = _index_bar_pos(bars, bts)
            bref = bars[xi]
            yref = float(bref["high"]) if ydir > 0 else float(bref["low"])
            overlap_count = sum(1 for px, pd in placed_slots if abs(px - xi) <= 3 and pd == ydir)
            placed_slots.append((xi, ydir))
            offset_span = span_bars * (0.075 + overlap_count * 0.095)
            ax.annotate(
                lbl,
                xy=(xi, yref),
                xytext=(xi, yref + ydir * offset_span),
                fontsize=7.8,
                fontweight="bold",
                color=col,
                ha="center",
                va="bottom" if ydir > 0 else "top",
                clip_on=True,
                arrowprops=dict(arrowstyle="->", color=col, lw=0.9),
                bbox=dict(boxstyle="round,pad=0.18", facecolor="#FFFFFF", edgecolor=col, lw=0.7),
                zorder=8,
            )

        # Entrada y Salida reales
        ax.scatter([x_in], [entry], color="#1D4ED8", s=46, marker="^" if direction == "BUY" else "v", zorder=9)
        ax.scatter([x_out], [exit_px], color="#059669" if net_pnl >= 0 else "#DC2626", s=52, marker="o", zorder=9)
        ax.text(x_out + 0.4, exit_px, f" SALIDA {round(exit_px, digits)}", color="#0F172A", fontsize=8.0, fontweight="bold", va="center", bbox=dict(boxstyle="round,pad=0.15", facecolor="#F8FAFC", edgecolor="#64748B"), zorder=9)

        # Puntos MFE y MAE reales si están dentro de la ventana temporal
        if trade.get("mfe_price") is not None and trade.get("mfe_ts_utc") is not None:
            mfe_t = int(float(trade["mfe_ts_utc"]))
            if t_min <= mfe_t <= t_max:
                x_mfe = _index_bar_pos(bars, mfe_t)
                mfe_p = float(trade["mfe_price"])
                ax.scatter([x_mfe], [mfe_p], color="#059669", s=42, marker="*", zorder=9)
                ax.text(x_mfe, mfe_p, f" MFE {mfe_r:.2f}R", color="#059669", fontsize=7.5, fontweight="bold", va="bottom", zorder=9)
        if trade.get("mae_price") is not None and trade.get("mae_ts_utc") is not None:
            mae_t = int(float(trade["mae_ts_utc"]))
            if t_min <= mae_t <= t_max:
                x_mae = _index_bar_pos(bars, mae_t)
                mae_p = float(trade["mae_price"])
                ax.scatter([x_mae], [mae_p], color="#B91C1C", s=42, marker="*", zorder=9)
                ax.text(x_mae, mae_p, f" MAE {mae_r:.2f}R", color="#B91C1C", fontsize=7.5, fontweight="bold", va="top", zorder=9)

        pad_y = (view_max - view_min) * 0.12 or 1.0
        ax.set_ylim(view_min - pad_y, view_max + pad_y)
        ax.set_xlim(-1.5, n + 1.5)

        step = max(1, n // 8)
        ticks = list(range(0, n, step))
        ax.set_xticks(ticks)
        ax.set_xticklabels([_fmt_arg_short(bars[i]["time"]) for i in ticks], fontsize=8.0, color="#334155")

    # Pie de auditoría en texto negro
    audit_info = chart_payload.get("annotation_audit") or {}
    missing_notes = [k for k, v in audit_info.items() if v == "No disponible"]
    missing_str = f" | No disponible: {', '.join(missing_notes)}" if missing_notes else ""
    footer_1 = (
        f"Entrada: {round(entry, digits)} | Salida: {round(exit_px, digits)} | SL: {round(sl, digits)} | TP: {round(tp, digits)} "
        f"| Riesgo: USD {risk_usd:.2f} | MFE: USD {mfe_usd:.2f} ({mfe_r:.2f}R) | MAE: USD {mae_usd:.2f} ({mae_r:.2f}R)"
    )
    footer_2 = f"Motivo entrada: {trade.get('entry_reason') or 'No disponible'}{missing_str}"
    fig.text(0.055, 0.065, footer_1, fontsize=8.7, fontweight="bold", color="#0F172A")
    fig.text(0.055, 0.028, footer_2[:155], fontsize=8.2, color="#334155")

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="#FFFFFF")
    return buf.getvalue()


def build_visual_audit_zip(
    warehouse: HistoryWarehouse,
    store: BacktestStore,
    run_id: str,
) -> tuple[str, bytes]:
    """Genera ZIP completo de auditoría técnica y visual sin re-ejecutar el backtest ni exponer credenciales."""
    rep = load_backtest_report(store, run_id)
    row = store.get_run(run_id)
    if row is None:
        raise FileNotFoundError(f"Corrida no encontrada: {run_id}")

    _, dp = _resolve_run_files(store, row)
    run_db = Database(dp, read_only=True)
    signals = run_db.query_all("SELECT * FROM signals ORDER BY rowid ASC")
    transitions = run_db.query_all("SELECT * FROM setup_transitions ORDER BY id ASC")
    setups = run_db.query_all("SELECT * FROM setups ORDER BY created_utc ASC")
    deals = run_db.query_all("SELECT * FROM deals ORDER BY deal_time_utc ASC, deal_ticket ASC")
    attempts = run_db.query_all("SELECT * FROM execution_attempts ORDER BY rowid ASC")
    trades = rep.get("trades") or []

    eng_ver = str(rep.get("engine_version") or (rep.get("summary") or {}).get("engine_version") or row.get("engine_version") or "1.0.0")
    funnel_obj = rep.get("funnel") or AccountingService.compute_funnel_report(run_db, engine_version=eng_ver)
    exc_audit = rep.get("excursion_audit") or AccountingService.compute_excursion_audit(trades)

    cfg_obj = rep.get("config") or row.get("config") or {}
    cfg_hash = hashlib.sha256(json.dumps(cfg_obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    code_manifest = rep.get("code_manifest") or row.get("code_manifest") or {}
    cov_snap = row.get("coverage_snapshot") or {}

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 1) Imágenes M15 y M1 organizadas por modalidad y número de operación
        for tr in trades:
            pid = int(tr["position_id"])
            mod = str(tr["modality"])
            folder = f"{mod}/op_{pid}"
            ch_m15 = get_backtest_trade_chart(warehouse, store, run_id, pid, "M15")
            ch_m1 = get_backtest_trade_chart(warehouse, store, run_id, pid, "M1")
            zf.writestr(f"{folder}/op_{pid}_M15.png", render_trade_png(ch_m15, "M15"))
            zf.writestr(f"{folder}/op_{pid}_M1.png", render_trade_png(ch_m1, "M1"))

        # 2) CSV de operaciones enriquecido
        csv_buf = io.StringIO()
        cols = [
            "position_id", "engine_version", "modality", "symbol", "direction", "setup_type", "wick_ratio", "volume",
            "requested_entry", "entry_price", "exit_price", "sl_initial", "tp_initial",
            "expected_rr", "fill_rr", "risk_usd", "gross_pnl", "commission_total",
            "swap_total", "fee_total", "net_pnl", "mfe_usd", "mae_usd", "mfe_r", "mae_r",
            "mfe_price", "mae_price", "mfe_ts_utc", "mae_ts_utc", "excursion_coverage",
            "closed_under_60s", "close_reason", "entry_reason", "session_name", "verification_status",
            "open_time_utc", "open_time_arg", "close_time_utc", "close_time_arg", "duration_seconds",
            "setup_type", "tp_method", "order_ticket", "limit_emitted_utc", "target_liquidity_id", "h4_bias", "h1_bias", "m15_bias",
            "signal_time_msc", "request_time_msc", "broker_arrival_time_msc", "fill_time_msc",
            "sl_tp_active_from_msc", "close_time_msc",
        ]
        writer = csv.DictWriter(csv_buf, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for tr in trades:
            writer.writerow(tr)
        zf.writestr("operaciones.csv", csv_buf.getvalue().encode("utf-8-sig"))

        # 2b) Órdenes limit, zonas SMC y gráficos de órdenes no ejecutadas / setups rechazados
        try:
            limit_orders = run_db.query_all("SELECT * FROM orders ORDER BY rowid ASC")
            smc_zones_all = run_db.query_all("SELECT * FROM smc_zones ORDER BY available_from_utc ASC")
        except Exception:
            limit_orders, smc_zones_all = [], []
        if limit_orders:
            lo_buf = io.StringIO()
            lo_cols = list(limit_orders[0].keys())
            lo_w = csv.DictWriter(lo_buf, fieldnames=lo_cols, extrasaction="ignore")
            lo_w.writeheader()
            for o in limit_orders:
                lo_w.writerow(o)
            zf.writestr("ordenes_limit.csv", lo_buf.getvalue().encode("utf-8-sig"))
        if smc_zones_all:
            zf.writestr("zonas_smc.json", json.dumps(smc_zones_all, ensure_ascii=False, indent=2, default=str).encode("utf-8"))

        unfilled_lim = [o for o in limit_orders if str(o.get("order_kind") or "") == "LIMIT" and str(o.get("state") or "") in ("EXPIRED", "CANCELLED", "REJECTED")]
        for o in unfilled_lim[:20]:
            sid_o = str(o.get("setup_id") or "")
            tk_o = int(o.get("order_ticket") or 0)
            if not sid_o:
                continue
            try:
                sc = get_backtest_setup_chart(warehouse, store, run_id, sid_o, "M5")
                if not sc.get("selected_trade"):
                    sc["selected_trade"] = {
                        "position_id": tk_o,
                        "direction": o.get("direction") or "BUY",
                        "modality": o.get("modality") or "",
                        "entry_price": float(o.get("requested_price") or 0.0),
                        "exit_price": float(o.get("requested_price") or 0.0),
                        "sl_initial": float(o.get("sl_price") or 0.0),
                        "tp_initial": float(o.get("tp_price") or 0.0),
                        "open_time_utc": int(sc["bars"][-1]["time"]) if sc.get("bars") else 0,
                        "close_time_utc": int(sc["bars"][-1]["time"]) if sc.get("bars") else 0,
                        "net_pnl": 0.0,
                        "risk_usd": 0.0,
                        "expected_rr": 0.0,
                        "close_reason": f"NO_EJECUTADA:{o.get('state')}",
                        "entry_reason": f"Limit @{o.get('requested_price')} ({o.get('cancel_reason') or o.get('state')})",
                    }
                zf.writestr(f"ordenes_no_ejecutadas/ord_{tk_o}_M5.png", render_trade_png(sc, "M5"))
            except Exception:
                pass

        rej_setups = [s for s in setups if str(s.get("state") or "") in ("SETUP_INVALIDATED", "SETUP_EXPIRED")]
        for s in rej_setups[:20]:
            sid_r = str(s.get("setup_id") or "")
            if not sid_r:
                continue
            try:
                sc = get_backtest_setup_chart(warehouse, store, run_id, sid_r, "M5")
                if not sc.get("selected_trade"):
                    sc["selected_trade"] = {
                        "position_id": 0,
                        "direction": s.get("direction") or "BUY",
                        "modality": s.get("modality") or "",
                        "entry_price": float(s.get("entry_est") or s.get("mss_level") or s.get("source_level_price") or 0.0),
                        "exit_price": float(s.get("entry_est") or s.get("mss_level") or s.get("source_level_price") or 0.0),
                        "sl_initial": float(s.get("sl_price") or s.get("sweep_extreme") or 0.0),
                        "tp_initial": float(s.get("entry_est") or s.get("mss_level") or s.get("source_level_price") or 0.0),
                        "open_time_utc": int(sc["bars"][-1]["time"]) if sc.get("bars") else 0,
                        "close_time_utc": int(sc["bars"][-1]["time"]) if sc.get("bars") else 0,
                        "net_pnl": 0.0,
                        "risk_usd": 0.0,
                        "expected_rr": 0.0,
                        "close_reason": str(s.get("state") or ""),
                        "entry_reason": f"Setup rechazado: {s.get('rejection_code') or s.get('reason')}",
                    }
                zf.writestr(f"setups_rechazados/{sid_r}_M5.png", render_trade_png(sc, "M5"))
            except Exception:
                pass

        # 3) CSV de deals históricos
        deals_buf = io.StringIO()
        deal_cols = list(deals[0].keys()) if deals else ["deal_ticket", "order_ticket", "position_id", "modality", "symbol", "entry_type", "volume", "price", "profit", "commission", "swap", "net_pnl", "deal_time_utc"]
        d_writer = csv.DictWriter(deals_buf, fieldnames=deal_cols, extrasaction="ignore")
        d_writer.writeheader()
        for d in deals:
            d_writer.writerow(d)
        zf.writestr("deals.csv", deals_buf.getvalue().encode("utf-8-sig"))

        # 4) Setups y ciclo de vida completo
        zf.writestr("setups.json", json.dumps({"run_id": run_id, "engine_version": eng_ver, "setups_count": len(setups), "setups": setups}, ensure_ascii=False, indent=2, default=str).encode("utf-8"))

        # 5) Señales, transiciones y motivos estructurados de rechazo
        zf.writestr(
            "senales_y_decisiones.json",
            json.dumps(
                {
                    "run_id": run_id,
                    "engine_version": eng_ver,
                    "signals_count": len(signals),
                    "transitions_count": len(transitions),
                    "signals": signals,
                    "setup_transitions": transitions,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ).encode("utf-8"),
        )

        # 6) Embudo estratégico + códigos de rechazo
        zf.writestr("embudo_estrategico.json", json.dumps(funnel_obj, ensure_ascii=False, indent=2, default=str).encode("utf-8"))
        zf.writestr(
            "rechazos_y_motivos.json",
            json.dumps(
                {
                    "run_id": run_id,
                    "engine_version": eng_ver,
                    "rejection_breakdown": funnel_obj.get("rejection_breakdown") or [],
                    "rejected_signals": [s for s in signals if int(s.get("accepted") or 0) == 0],
                    "rejected_setups": [s for s in setups if s.get("state") in ("SETUP_INVALIDATED", "SETUP_EXPIRED")],
                    "rejected_attempts": [a for a in attempts if str(a.get("state") or "") in ("REJECTED", "REJECTED_CHECK")],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ).encode("utf-8"),
        )

        # 7) Auditoría de excursiones (0.5R..4R, <60s, SL distances)
        zf.writestr("auditoria_excursiones.json", json.dumps(exc_audit, ensure_ascii=False, indent=2, default=str).encode("utf-8"))

        # 8) Resumen estadístico del backtest
        zf.writestr(
            "resumen_estadistico.json",
            json.dumps(
                {
                    "engine_version": eng_ver,
                    "summary": rep.get("summary") or {},
                    "by_modality": rep.get("by_modality") or {},
                    "by_symbol": rep.get("by_symbol") or {},
                    "by_session": rep.get("by_session") or {},
                    "monthly_breakdown": rep.get("monthly_breakdown") or [],
                    "daily_breakdown": rep.get("daily_breakdown") or [],
                    "extended_breakdowns": rep.get("extended_breakdowns") or {},
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ).encode("utf-8"),
        )

        # 9) Configuración y metadatos completos de auditoría (sin credenciales ni secretos)
        zf.writestr("configuracion.json", json.dumps(cfg_obj, ensure_ascii=False, indent=2, default=str).encode("utf-8"))
        meta_audit = {
            "run_id": run_id,
            "engine_version": eng_ver,
            "git_commit": code_manifest.get("git_commit"),
            "module_hashes": code_manifest.get("module_hashes") or {},
            "config_hash": cfg_hash,
            "dataset_window": {
                "start_utc": cfg_obj.get("start_utc"),
                "end_utc": cfg_obj.get("end_utc"),
                "warmup_start_utc": row.get("warmup_start_utc"),
            },
            "virtual_broker_params": {
                "initial_capital_usd": cfg_obj.get("initial_capital_usd"),
                "latency_ms": cfg_obj.get("latency_ms"),
                "extra_slippage_ticks": cfg_obj.get("extra_slippage_ticks"),
                "commission_round_trip_per_lot": cfg_obj.get("commission_round_trip_per_lot"),
                "use_ticks_if_available": cfg_obj.get("use_ticks_if_available"),
            },
            "integrity_report": {
                "day_classification_summary": (rep.get("summary") or {}).get("day_classification_summary") or {},
                "discontinuities_count": len(rep.get("discontinuities") or []),
                "coverage_snapshot": cov_snap,
            },
            "execution_limitations": [
                "Especificaciones y swaps actuales del broker Pepperstone usadas como aproximación si no existe historial contractual por fecha.",
                "Sin credenciales, contraseñas ni tokens en este paquete de auditoría.",
            ],
        }
        zf.writestr("metadatos_auditoria.json", json.dumps(meta_audit, ensure_ascii=False, indent=2, default=str).encode("utf-8"))

    return f"auditoria_visual_{run_id}.zip", out.getvalue()
