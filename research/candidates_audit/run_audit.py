"""Orquestador de Validación Focalizada y Auditoría Causal: Candidato A (Breakout H1) y Candidato B (Retest Daily PDH/PDL) en XAUUSD."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from nanoliquidity.config import load_config
from nanoliquidity.history_downloader import HistoryWarehouse, _extract_calendar_holidays_from_df
from nanoliquidity.models import Bar
from nanoliquidity.time_utils import UTC
from research.candidates_audit.causal_levels import build_causal_daily_pdh_pdl_levels, build_causal_h1_levels
from research.candidates_audit.charts import plot_before_vs_after_chart, plot_trade_multitimeframe
from research.candidates_audit.consolidation import (
    annotate_cross_candidate_overlaps,
    consolidate_within_candidate,
    summarize_candidate_slice,
)
from research.candidates_audit.execution_and_paths import evaluate_events_ohlc, evaluate_events_ticks
from research.candidates_audit.scanner import scan_candidates_causal
from research.phase1_inventory import (
    HOLDOUT_END_UTC,
    HOLDOUT_START_UTC,
    RESEARCH_END_UTC,
    RESEARCH_START_UTC,
    TICK_DIAG_END_UTC,
    TICK_DIAG_START_UTC,
    build_causal_h4_from_h1,
)

OUT_DIR = Path(__file__).resolve().parent / "outputs"
CHART_DIR = OUT_DIR / "charts"
PRIOR_OUT_DIR = ROOT_DIR / "research" / "outputs"


def _df_to_bars(df: pd.DataFrame, symbol: str, tf: str) -> list[Bar]:
    if df.empty:
        return []
    return [
        Bar(
            symbol=symbol,
            timeframe=tf,
            open_time=int(r.open_time),
            close_time=int(r.close_time),
            open=float(r.open),
            high=float(r.high),
            low=float(r.low),
            close=float(r.close),
            tick_volume=int(getattr(r, "tick_volume", 0)),
            spread=int(getattr(r, "spread", 0)),
        )
        for r in df.itertuples(index=False)
    ]


def _pick_systematic_examples(df: pd.DataFrame, prefix: str) -> list[tuple[str, dict[str, Any]]]:
    """Selecciona sistemáticamente ejemplos reales (ganadora, perdedora, temporal/contradictoria, rechazada) sin sesgo."""
    picks: list[tuple[str, dict[str, Any]]] = []
    if df.empty:
        return picks
    ex = df[df["execution_status"] == "EXECUTED"]
    wins = ex[ex["outcome_4r"] == "TP"]
    losses = ex[ex["outcome_4r"] == "SL"]
    tcloses = ex[ex["outcome_4r"] == "TIME_CLOSE"]
    contras = ex[~ex["candle_dir_coherent"].fillna(True)] if "candle_dir_coherent" in ex else pd.DataFrame()
    rejs = df[df["execution_status"] != "EXECUTED"]

    if not wins.empty:
        picks.append((f"{prefix}_01_winner_tp", wins.iloc[len(wins) // 2].to_dict()))
    if not losses.empty:
        picks.append((f"{prefix}_02_loser_sl", losses.iloc[len(losses) // 2].to_dict()))
    if not tcloses.empty:
        picks.append((f"{prefix}_03_time_close", tcloses.iloc[0].to_dict()))
    if not contras.empty:
        picks.append((f"{prefix}_06_contradictory_candle", contras.iloc[0].to_dict()))
    if not rejs.empty:
        picks.append((f"{prefix}_04_rejected_prefill", rejs.iloc[0].to_dict()))
    return picks


def _load_prior_baseline() -> dict[tuple[str, str], dict[str, Any]]:
    """Lee las cifras originales SIN corregir desde research/outputs/ para comparación exacta Antes vs Después."""
    mapping = [
        ("RESEARCH_2024_2025", PRIOR_OUT_DIR / "events_research.parquet"),
        ("HOLDOUT_ENE_JUL_2026", PRIOR_OUT_DIR / "events_reserved_holdout.parquet"),
        ("TICK_DIAG_AGO_DIC_2026", PRIOR_OUT_DIR / "events_exposed_tick_diagnostic.parquet"),
    ]
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for period_lbl, pq in mapping:
        if not pq.exists():
            continue
        df = pd.read_parquet(pq)
        for cand, scen, cat in (
            ("CAND_A", "D_BREAKOUT_CONTINUATION", "H1_STRUCTURE"),
            ("CAND_B", "B_BREAKOUT_RETEST", "DAILY"),
        ):
            sub = df[(df["symbol"] == "XAUUSD") & (df["scenario"] == scen) & (df["level_category"] == cat)]
            ind = sub[sub["is_independent"]]
            if ind.empty:
                continue
            comm = ind["comm_r"].to_numpy(dtype="float64")
            wins = ind["win_4_0r"].to_numpy(dtype=bool)
            r_vals = np.where(wins, 4.0, -(1.0 + comm))
            out[(cand, period_lbl)] = {
                "before_raw_events": int(len(sub)),
                "before_indep_selected": int(len(ind)),
                "before_tp_4r": int((ind["res_4_0r"] == "TP").sum()),
                "before_sl_4r": int((ind["res_4_0r"] == "SL").sum()),
                "before_open_end_4r": int((ind["res_4_0r"] == "OPEN_END").sum()),
                "before_win_rate_pct": round(100.0 * float(wins.mean()), 2),
                "before_exp_4r": round(float(np.mean(r_vals)), 4),
            }
    return out


def main() -> int:
    t0 = time.perf_counter()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    CHART_DIR.mkdir(parents=True, exist_ok=True)

    cfg = load_config(ROOT_DIR / "config.json")
    wh = HistoryWarehouse(ROOT_DIR / "data" / "history")
    sym = "XAUUSD"
    spec = json.loads((wh.specs_dir / f"{sym}.json").read_text(encoding="utf-8"))["spec"]
    tick_size = float(spec["trade_tick_size"])
    point = float(spec["point"])
    comm_rt = float(cfg["execution"]["commission_round_trip_per_lot"].get(sym, 7.34))
    risk_budget = float(cfg["risk"]["max_risk_per_trade_usd"])

    cal_files = sorted(wh.cal_dir.glob("*.parquet"))
    cal_df = pd.concat([pd.read_parquet(f) for f in cal_files], ignore_index=True) if cal_files else pd.DataFrame()
    cal_holidays = _extract_calendar_holidays_from_df(cal_df) if not cal_df.empty else set()

    load_start = int(datetime(2024, 1, 20, 0, 0, tzinfo=UTC).timestamp())
    print("[1/5] Cargando Parquets M1/M5/M15/H1 y construyendo H4 causal para XAUUSD...")
    m1_df = wh.load_bars_df(sym, "M1", load_start, TICK_DIAG_END_UTC + 86400)
    m5_df = wh.load_bars_df(sym, "M5", load_start - 10 * 86400, TICK_DIAG_END_UTC + 86400)
    m15_df = wh.load_bars_df(sym, "M15", load_start - 20 * 86400, TICK_DIAG_END_UTC + 86400)
    h1_df = wh.load_bars_df(sym, "H1", load_start - 40 * 86400, TICK_DIAG_END_UTC + 86400)
    h4_df = build_causal_h4_from_h1(h1_df)

    m1_bars = _df_to_bars(m1_df, sym, "M1")
    m5_bars = _df_to_bars(m5_df, sym, "M5")
    m15_bars = _df_to_bars(m15_df, sym, "M15")
    h1_bars = _df_to_bars(h1_df, sym, "H1")
    h4_bars = [
        Bar(
            symbol=sym,
            timeframe="H4",
            open_time=int(r.open_time),
            close_time=int(r.close_time),
            open=float(r.open),
            high=float(r.high),
            low=float(r.low),
            close=float(r.close),
            tick_volume=int(r.tick_volume),
            spread=int(r.spread),
        )
        for r in h4_df.itertuples(index=False)
    ]

    print("[2/5] Construyendo niveles estrictamente causales H1_STRUCTURE y DAILY (PDH/PDL)...")
    cand_a_lvls = build_causal_h1_levels(sym, h1_bars, m15_bars, tick_size, RESEARCH_START_UTC, TICK_DIAG_END_UTC, ttl_hours=72)
    cand_b_lvls, retro_audit = build_causal_daily_pdh_pdl_levels(
        sym, m5_bars, m15_bars, h4_bars, tick_size, RESEARCH_START_UTC, TICK_DIAG_END_UTC, cal_holidays=cal_holidays
    )

    lvl_rows = [asdict(l) for l in cand_a_lvls] + [asdict(l) for l in cand_b_lvls]
    pd.DataFrame(lvl_rows).to_csv(OUT_DIR / "candidate_levels_inventory.csv", index=False)
    pd.DataFrame(retro_audit).to_csv(OUT_DIR / "pdh_pdl_retro_availability_audit.csv", index=False)

    # Todos los períodos deben etiquetarse como períodos históricos EXPUESTOS
    periods = [
        ("RESEARCH_2024_2025", RESEARCH_START_UTC, RESEARCH_END_UTC, "EXPOSED_RESEARCH_2024_2025"),
        ("HOLDOUT_ENE_JUL_2026", HOLDOUT_START_UTC, HOLDOUT_END_UTC, "EXPOSED_HOLDOUT_ENE_JUL_2026"),
        ("TICK_DIAG_AGO_DIC_2026", TICK_DIAG_START_UTC, TICK_DIAG_END_UTC, "EXPOSED_TICK_DIAG_AGO_DIC_2026"),
    ]

    print("[3/5] Cargando Ticks reales Ago-Dic 2026...")
    ticks_df = wh.load_ticks_df(sym, TICK_DIAG_START_UTC, TICK_DIAG_END_UTC + 86400, columns=["time_msc", "bid", "ask"])

    all_a_orig_parts: list[pd.DataFrame] = []
    all_b_orig_parts: list[pd.DataFrame] = []
    all_a_coh_parts: list[pd.DataFrame] = []
    all_b_coh_parts: list[pd.DataFrame] = []
    all_a_ticks: list[pd.DataFrame] = []
    all_b_ticks: list[pd.DataFrame] = []
    all_defects: list[dict[str, Any]] = []

    master_rows: list[dict[str, Any]] = []
    dir_rows: list[dict[str, Any]] = []
    monthly_rows: list[dict[str, Any]] = []
    overlap_rows: list[dict[str, Any]] = []
    period_trading_days: dict[str, int] = {}

    prior_baseline = _load_prior_baseline()
    before_after_rows: list[dict[str, Any]] = []

    for p_name, s_u, e_u, exposed_lbl in periods:
        # Días operativos reales en la ventana M1
        m1_win_dates = pd.to_datetime(m1_df[(m1_df["open_time"] >= s_u) & (m1_df["open_time"] <= e_u)]["open_time"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
        t_days = max(1, int(m1_win_dates.nunique()))
        period_trading_days[p_name] = t_days

        print(f"  -> Escaneando {p_name} ({t_days} días)...")
        raw_a, raw_b, def_rej = scan_candidates_causal(
            sym, m1_bars, m5_bars, cand_a_lvls, cand_b_lvls, tick_size, point, s_u, e_u, p_name
        )
        all_defects.extend(def_rej)

        ev_a_ohlc = evaluate_events_ohlc(raw_a, m1_df, spec, comm_rt, max_horizon_sec=86_400, risk_budget_usd=risk_budget)
        ev_b_ohlc = evaluate_events_ohlc(raw_b, m1_df, spec, comm_rt, max_horizon_sec=86_400, risk_budget_usd=risk_budget)
        for df_tmp in (ev_a_ohlc, ev_b_ohlc):
            if not df_tmp.empty:
                df_tmp["exposed_period_label"] = exposed_lbl

        # Evaluar ambas variantes (Original abs body vs Dirección de vela coherente) y consolidar POR SEPARADO
        cons_a_orig = consolidate_within_candidate(ev_a_ohlc)
        cons_b_orig = consolidate_within_candidate(ev_b_ohlc)
        cons_a_orig, cons_b_orig, ov_orig = annotate_cross_candidate_overlaps(cons_a_orig, cons_b_orig)

        a_coh_raw = ev_a_ohlc[ev_a_ohlc["candle_dir_coherent"] == True].copy() if not ev_a_ohlc.empty else pd.DataFrame()
        b_coh_raw = ev_b_ohlc[ev_b_ohlc["breakout_candle_coherent"] == True].copy() if not ev_b_ohlc.empty else pd.DataFrame()
        cons_a_coh = consolidate_within_candidate(a_coh_raw)
        cons_b_coh = consolidate_within_candidate(b_coh_raw)
        cons_a_coh, cons_b_coh, ov_coh = annotate_cross_candidate_overlaps(cons_a_coh, cons_b_coh)

        all_a_orig_parts.append(cons_a_orig)
        all_b_orig_parts.append(cons_b_orig)
        all_a_coh_parts.append(cons_a_coh)
        all_b_coh_parts.append(cons_b_coh)

        overlap_rows.append({"period": p_name, "variant": "ORIGINAL_ABS_BODY", **ov_orig})
        overlap_rows.append({"period": p_name, "variant": "COHERENT_CANDLE", **ov_coh})

        # Registrar métricas resumen (Consolidadas + Brutas ejecutadas)
        slices_to_record = [
            ("CAND_A", p_name, exposed_lbl, "OHLC_M1", "ORIGINAL_ABS_BODY", "CONSOLIDATED", cons_a_orig, cons_a_orig["consolidated_selected"] if not cons_a_orig.empty else None),
            ("CAND_A", p_name, exposed_lbl, "OHLC_M1", "ORIGINAL_ABS_BODY", "RAW_EXECUTED", cons_a_orig, None),
            ("CAND_A", p_name, exposed_lbl, "OHLC_M1", "COHERENT_CANDLE", "CONSOLIDATED", cons_a_coh, cons_a_coh["consolidated_selected"] if not cons_a_coh.empty else None),
            ("CAND_A", p_name, exposed_lbl, "OHLC_M1", "COHERENT_CANDLE", "RAW_EXECUTED", cons_a_coh, None),
            ("CAND_A", p_name, exposed_lbl, "OHLC_M1", "CONTRADICTORY_ONLY", "RAW_EXECUTED", cons_a_orig, (~cons_a_orig["candle_dir_coherent"].fillna(True)) if not cons_a_orig.empty else None),
            ("CAND_B", p_name, exposed_lbl, "OHLC_M1", "ORIGINAL_ALL_M5", "CONSOLIDATED", cons_b_orig, cons_b_orig["consolidated_selected"] if not cons_b_orig.empty else None),
            ("CAND_B", p_name, exposed_lbl, "OHLC_M1", "ORIGINAL_ALL_M5", "RAW_EXECUTED", cons_b_orig, None),
            ("CAND_B", p_name, exposed_lbl, "OHLC_M1", "COHERENT_M5_AND_M1", "CONSOLIDATED", cons_b_coh, cons_b_coh["consolidated_selected"] if not cons_b_coh.empty else None),
        ]

        # Además, en Ago-Dic 2026 evaluar con TICKS Bid/Ask reales!
        if p_name == "TICK_DIAG_AGO_DIC_2026":
            ev_a_tk = evaluate_events_ticks(raw_a, ticks_df, spec, comm_rt, max_horizon_sec=86_400, risk_budget_usd=risk_budget)
            ev_b_tk = evaluate_events_ticks(raw_b, ticks_df, spec, comm_rt, max_horizon_sec=86_400, risk_budget_usd=risk_budget)
            for df_tmp in (ev_a_tk, ev_b_tk):
                if not df_tmp.empty:
                    df_tmp["exposed_period_label"] = exposed_lbl
            c_a_tk_o = consolidate_within_candidate(ev_a_tk)
            c_b_tk_o = consolidate_within_candidate(ev_b_tk)
            c_a_tk_o, c_b_tk_o, ov_tk = annotate_cross_candidate_overlaps(c_a_tk_o, c_b_tk_o)
            c_a_tk_c = consolidate_within_candidate(ev_a_tk[ev_a_tk["candle_dir_coherent"] == True].copy() if not ev_a_tk.empty else pd.DataFrame())
            c_b_tk_c = consolidate_within_candidate(ev_b_tk[ev_b_tk["breakout_candle_coherent"] == True].copy() if not ev_b_tk.empty else pd.DataFrame())
            all_a_ticks.append(c_a_tk_o)
            all_b_ticks.append(c_b_tk_o)
            overlap_rows.append({"period": p_name, "variant": "TICKS_REAL_ORIGINAL", **ov_tk})
            slices_to_record.extend([
                ("CAND_A", p_name, exposed_lbl, "TICKS_REAL", "ORIGINAL_ABS_BODY", "CONSOLIDATED", c_a_tk_o, c_a_tk_o["consolidated_selected"] if not c_a_tk_o.empty else None),
                ("CAND_A", p_name, exposed_lbl, "TICKS_REAL", "ORIGINAL_ABS_BODY", "RAW_EXECUTED", c_a_tk_o, None),
                ("CAND_A", p_name, exposed_lbl, "TICKS_REAL", "COHERENT_CANDLE", "CONSOLIDATED", c_a_tk_c, c_a_tk_c["consolidated_selected"] if not c_a_tk_c.empty else None),
                ("CAND_B", p_name, exposed_lbl, "TICKS_REAL", "ORIGINAL_ALL_M5", "CONSOLIDATED", c_b_tk_o, c_b_tk_o["consolidated_selected"] if not c_b_tk_o.empty else None),
                ("CAND_B", p_name, exposed_lbl, "TICKS_REAL", "ORIGINAL_ALL_M5", "RAW_EXECUTED", c_b_tk_o, None),
                ("CAND_B", p_name, exposed_lbl, "TICKS_REAL", "COHERENT_M5_AND_M1", "CONSOLIDATED", c_b_tk_c, c_b_tk_c["consolidated_selected"] if not c_b_tk_c.empty else None),
            ])

        for cand, per, elbl, emode, var, scope, d_src, mask in slices_to_record:
            st = summarize_candidate_slice(d_src, subset_mask=mask, total_trading_days=t_days, label=f"{cand}|{per}|{emode}|{var}|{scope}")
            st.update({"candidate": cand, "period": per, "exposed_status": elbl, "exec_mode": emode, "variant": var, "scope": scope})
            master_rows.append(st)

            # Desglose BUY / SELL y Mensual para vistas consolidadas principales
            if scope == "CONSOLIDATED" and not d_src.empty and st.get("n_selected", 0) > 0:
                sel_df = d_src[(d_src["execution_status"] == "EXECUTED") & mask]
                for d_val in ("BUY", "SELL"):
                    ds = summarize_candidate_slice(sel_df, subset_mask=(sel_df["direction"] == d_val), total_trading_days=t_days, label=d_val)
                    ds.update({"candidate": cand, "period": per, "exec_mode": emode, "variant": var, "direction": d_val})
                    dir_rows.append(ds)
                for ym_val, grp_m in sel_df.groupby("signal_ym", sort=True):
                    ms = summarize_candidate_slice(grp_m, subset_mask=None, total_trading_days=max(1, int(grp_m["signal_date_utc"].nunique())), label=str(ym_val))
                    ms.update({"candidate": cand, "period": per, "exec_mode": emode, "variant": var, "ym": str(ym_val)})
                    monthly_rows.append(ms)

        # Tabla Comparativa Antes vs Después (Consolidado OHLC / Ticks)
        for cand, d_orig, d_coh in (("CAND_A", cons_a_orig, cons_a_coh), ("CAND_B", cons_b_orig, cons_b_coh)):
            pb = prior_baseline.get((cand, p_name), {})
            st_o = summarize_candidate_slice(d_orig, subset_mask=(d_orig["consolidated_selected"] if not d_orig.empty else None), total_trading_days=t_days)
            st_c = summarize_candidate_slice(d_coh, subset_mask=(d_coh["consolidated_selected"] if not d_coh.empty else None), total_trading_days=t_days)
            before_after_rows.append(
                {
                    "candidate": cand,
                    "period": p_name,
                    **pb,
                    "after_orig_raw": st_o.get("n_raw_signals", 0),
                    "after_orig_consolidated": st_o.get("n_selected", 0),
                    "after_orig_wr_pct": st_o.get("win_rate_4r_pct"),
                    "after_orig_exp_r_net": st_o.get("exp_r_net"),
                    "after_orig_pf": st_o.get("profit_factor"),
                    "after_coherent_raw": st_c.get("n_raw_signals", 0),
                    "after_coherent_consolidated": st_c.get("n_selected", 0),
                    "after_coherent_wr_pct": st_c.get("win_rate_4r_pct"),
                    "after_coherent_exp_r_net": st_c.get("exp_r_net"),
                    "after_coherent_pf": st_c.get("profit_factor"),
                }
            )

    print("[4/5] Exportando tablas CSV/JSON individuales y resumen...")
    full_a_df = pd.concat(all_a_orig_parts, ignore_index=True) if all_a_orig_parts else pd.DataFrame()
    full_b_df = pd.concat(all_b_orig_parts, ignore_index=True) if all_b_orig_parts else pd.DataFrame()
    full_a_coh_df = pd.concat(all_a_coh_parts, ignore_index=True) if all_a_coh_parts else pd.DataFrame()
    full_b_coh_df = pd.concat(all_b_coh_parts, ignore_index=True) if all_b_coh_parts else pd.DataFrame()

    # Marcar en full_a_df / full_b_df si fue consolidado también en variante coherente
    if not full_a_df.empty and not full_a_coh_df.empty:
        coh_sel_ids_a = set(full_a_coh_df.loc[full_a_coh_df["consolidated_selected"], "event_id"])
        full_a_df["consolidated_coherent_selected"] = full_a_df["event_id"].isin(coh_sel_ids_a)
    if not full_b_df.empty and not full_b_coh_df.empty:
        coh_sel_ids_b = set(full_b_coh_df.loc[full_b_coh_df["consolidated_selected"], "event_id"])
        full_b_df["consolidated_coherent_selected"] = full_b_df["event_id"].isin(coh_sel_ids_b)

    full_a_df.to_csv(OUT_DIR / "candidate_A_events.csv", index=False)
    full_b_df.to_csv(OUT_DIR / "candidate_B_events.csv", index=False)
    if all_a_ticks:
        pd.concat(all_a_ticks, ignore_index=True).to_csv(OUT_DIR / "candidate_A_ticks_aug_dec_2026.csv", index=False)
    if all_b_ticks:
        pd.concat(all_b_ticks, ignore_index=True).to_csv(OUT_DIR / "candidate_B_ticks_aug_dec_2026.csv", index=False)
    pd.DataFrame(all_defects).to_csv(OUT_DIR / "defect_rejected_events.csv", index=False)

    master_df = pd.DataFrame(master_rows)
    comp_df = pd.DataFrame(before_after_rows)
    master_df.to_csv(OUT_DIR / "candidates_summary_master.csv", index=False)
    pd.DataFrame(dir_rows).to_csv(OUT_DIR / "candidates_by_direction.csv", index=False)
    pd.DataFrame(monthly_rows).to_csv(OUT_DIR / "candidates_monthly.csv", index=False)
    comp_df.to_csv(OUT_DIR / "candidates_before_vs_after.csv", index=False)
    pd.DataFrame(overlap_rows).to_csv(OUT_DIR / "candidates_overlaps_summary.csv", index=False)

    print("[5/5] Generando gráficos de velas representativos M1/M5/H1 y comparativa...")
    plot_before_vs_after_chart(comp_df, CHART_DIR / "00_before_vs_after_corrections.png")
    for name, row in _pick_systematic_examples(full_a_df, "cand_A"):
        plot_trade_multitimeframe(row, m1_df, m5_df, h1_df, CHART_DIR / f"{name}.png", "Candidato A (H1 Breakout XAUUSD)")
    for name, row in _pick_systematic_examples(full_b_df, "cand_B"):
        plot_trade_multitimeframe(row, m1_df, m5_df, h1_df, CHART_DIR / f"{name}.png", "Candidato B (Daily PDH/PDL Retest XAUUSD)")

    # Ejemplo de defecto causal rechazado (si existe)
    if all_defects:
        def_df = pd.DataFrame(all_defects)
        for cand_tag in ("CAND_A", "CAND_B"):
            sub_d = def_df[def_df["candidate"] == cand_tag]
            if not sub_d.empty:
                d_row = sub_d.iloc[0].to_dict()
                # Enriquecer con precio nivel desde inventario
                lv_match = [x for x in lvl_rows if x["level_id"] == d_row["level_id"]]
                if lv_match:
                    d_row["level_price"] = lv_match[0]["price"]
                    d_row["zone_low"] = lv_match[0]["zone_low"]
                    d_row["zone_high"] = lv_match[0]["zone_high"]
                    d_row["level_type"] = lv_match[0]["level_type"]
                    d_row["execution_status"] = d_row["reason"]
                    plot_trade_multitimeframe(
                        d_row,
                        m1_df,
                        m5_df,
                        h1_df,
                        CHART_DIR / f"{cand_tag.lower()}_05_defect_rejected_causal.png",
                        f"Rechazo Causal {cand_tag}",
                    )

    meta = {
        "completed_utc": datetime.now(tz=UTC).isoformat(),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "period_trading_days": period_trading_days,
        "cand_a_levels_total": len(cand_a_lvls),
        "cand_b_levels_total": len(cand_b_lvls),
        "defect_rejected_counts": pd.DataFrame(all_defects)["reason"].value_counts().to_dict() if all_defects else {},
        "cand_a_contradictory_candles_total": int((~full_a_df["candle_dir_coherent"].fillna(True)).sum()) if not full_a_df.empty else 0,
        "cand_b_contradictory_m5_breakouts_total": int((~full_b_df["breakout_candle_coherent"].fillna(True)).sum()) if not full_b_df.empty else 0,
        "pdh_pdl_retro_delay_median_sec": int(pd.DataFrame(retro_audit)["retroactive_delay_sec"].median()) if retro_audit else 0,
        "pdh_pdl_retro_delay_max_sec": int(pd.DataFrame(retro_audit)["retroactive_delay_sec"].max()) if retro_audit else 0,
        "all_periods_note": "TODOS los períodos (Feb 2024-Dic 2025, Ene-Jul 2026 y Ago-Dic 2026) están etiquetados como EXPUESTOS por consultas previas.",
    }
    (OUT_DIR / "audit_metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print("META:", json.dumps(meta, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
