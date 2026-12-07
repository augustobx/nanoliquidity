"""Consolidación por candidato (sin contaminación externa), solapamientos A/B y métricas estadísticas completas."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from research.phase6_stats import daily_cluster_bootstrap_ci, wilson_ci_95


def consolidate_within_candidate(df: pd.DataFrame) -> pd.DataFrame:
    """Consolida oportunidades EXCLUSIVAMENTE dentro de un candidato (máx 1 posición activa a la vez) y registra motivos de exclusión y solapamientos."""
    if df.empty:
        return df.copy()
    out = df.sort_values(["signal_utc", "level_id", "direction"]).reset_index(drop=True).copy()

    selected = np.zeros(len(out), dtype=bool)
    reasons: list[str] = []
    within_overlaps = np.zeros(len(out), dtype="int64")

    active_exit_utc = -10**9
    active_entry_utc = -10**9
    raw_exec_intervals: list[tuple[int, int]] = []

    for idx, r in enumerate(out.itertuples(index=False)):
        status = str(getattr(r, "execution_status", ""))
        if status != "EXECUTED":
            reasons.append(status or "REJECTED_EXECUTION")
            continue

        ent = int(r.entry_utc)
        ext = int(r.exit_utc)

        # Contar solapamientos brutos previos dentro del mismo candidato
        ov_cnt = sum(1 for a, b in raw_exec_intervals if ent < b and ext > a)
        within_overlaps[idx] = ov_cnt
        raw_exec_intervals.append((ent, ext))

        if ent == active_entry_utc:
            reasons.append("CONSOLIDATED_SAME_BAR_DUPLICATE")
        elif ent < active_exit_utc:
            reasons.append("CONSOLIDATED_ACTIVE_EXPOSURE_OVERLAP")
        else:
            selected[idx] = True
            reasons.append("INCLUDED")
            active_entry_utc = ent
            active_exit_utc = ext

    out["consolidated_selected"] = selected
    out["exclusion_reason"] = reasons
    out["within_candidate_raw_overlaps"] = within_overlaps
    return out


def annotate_cross_candidate_overlaps(df_a: pd.DataFrame, df_b: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Detecta solapamientos temporales [entry_utc, exit_utc] entre Candidato A y Candidato B (consolidados y brutos ejecutados)."""
    a = df_a.copy()
    b = df_b.copy()
    a["overlaps_other_candidate"] = False
    a["overlap_other_event_id"] = ""
    a["overlap_other_minutes"] = 0.0
    b["overlaps_other_candidate"] = False
    b["overlap_other_event_id"] = ""
    b["overlap_other_minutes"] = 0.0

    if a.empty or b.empty:
        return a, b, {"consolidated_overlap_pairs": 0, "raw_exec_overlap_pairs": 0, "consolidated_overlap_total_min": 0.0}

    a_exec = a[a["execution_status"] == "EXECUTED"]
    b_exec = b[b["execution_status"] == "EXECUTED"]

    raw_pairs = 0
    cons_pairs = 0
    cons_total_min = 0.0

    for ia, ra in a_exec.iterrows():
        a0, a1 = int(ra["entry_utc"]), int(ra["exit_utc"])
        best_ov = 0.0
        best_id = ""
        for ib, rb in b_exec.iterrows():
            b0, b1 = int(rb["entry_utc"]), int(rb["exit_utc"])
            ov_s = max(0, min(a1, b1) - max(a0, b0))
            if ov_s > 0:
                raw_pairs += 1
                if bool(ra["consolidated_selected"]) and bool(rb["consolidated_selected"]):
                    cons_pairs += 1
                    cons_total_min += ov_s / 60.0
                if ov_s / 60.0 > best_ov:
                    best_ov = ov_s / 60.0
                    best_id = str(rb["event_id"])
                if ov_s / 60.0 > float(b.at[ib, "overlap_other_minutes"]):
                    b.at[ib, "overlaps_other_candidate"] = True
                    b.at[ib, "overlap_other_event_id"] = str(ra["event_id"])
                    b.at[ib, "overlap_other_minutes"] = round(ov_s / 60.0, 2)
        if best_ov > 0:
            a.at[ia, "overlaps_other_candidate"] = True
            a.at[ia, "overlap_other_event_id"] = best_id
            a.at[ia, "overlap_other_minutes"] = round(best_ov, 2)

    summary = {
        "raw_exec_overlap_pairs": int(raw_pairs),
        "consolidated_overlap_pairs": int(cons_pairs),
        "consolidated_overlap_total_min": round(cons_total_min, 2),
    }
    return a, b, summary


def summarize_candidate_slice(
    df: pd.DataFrame,
    *,
    subset_mask: pd.Series | None = None,
    total_trading_days: int = 1,
    label: str = "",
) -> dict[str, Any]:
    """Calcula estadísticas completas de auditoría para una vista (consolidada o bruta ejecutada)."""
    n_raw_signals = int(len(df))
    if n_raw_signals == 0:
        return {"label": label, "n_raw_signals": 0, "n_selected": 0}

    exec_mask = df["execution_status"] == "EXECUTED"
    n_prefill_rej = int((df["execution_status"] == "REJECTED_PRE_FILL_SL_BREACH").sum())
    n_other_rej = int((~exec_mask & (df["execution_status"] != "REJECTED_PRE_FILL_SL_BREACH")).sum())

    if subset_mask is not None:
        sub = df[exec_mask & subset_mask].copy()
    else:
        sub = df[exec_mask].copy()

    n_sel = int(len(sub))
    if n_sel == 0:
        return {
            "label": label,
            "n_raw_signals": n_raw_signals,
            "n_raw_executed": int(exec_mask.sum()),
            "n_rejected_prefill_sl": n_prefill_rej,
            "n_rejected_other": n_other_rej,
            "n_selected": 0,
        }

    r_net = sub["r_net"].to_numpy(dtype="float64")
    r_gross = sub["r_gross"].to_numpy(dtype="float64")
    r_old_pen = sub["r_net_open_as_sl"].to_numpy(dtype="float64")
    dates = sub["signal_date_utc"].astype(str).to_numpy()

    tp_cnt = int((sub["outcome_4r"] == "TP").sum())
    sl_cnt = int((sub["outcome_4r"] == "SL").sum())
    ambig_cnt = int((sub["outcome_4r"] == "AMBIGUOUS_SL_FIRST").sum())
    tclose_cnt = int((sub["outcome_4r"] == "TIME_CLOSE").sum())
    incomplete_cnt = int(sub["data_incomplete"].fillna(False).sum()) if "data_incomplete" in sub else 0
    contra_cnt = int((~sub["candle_dir_coherent"].fillna(True)).sum()) if "candle_dir_coherent" in sub else 0

    wr_tp = (tp_cnt / n_sel) * 100.0
    w_lo, w_hi = wilson_ci_95(tp_cnt, n_sel)
    exp_net = float(np.mean(r_net))
    exp_gross = float(np.mean(r_gross))
    exp_old_pen = float(np.mean(r_old_pen))
    b_lo, b_hi = daily_cluster_bootstrap_ci(dates, r_net, n_boot=500, seed=42)

    pos_sum = float(np.sum(r_net[r_net > 0]))
    neg_sum = float(np.abs(np.sum(r_net[r_net < 0])))
    pf = round(pos_sum / neg_sum, 4) if neg_sum > 0 else (99.0 if pos_sum > 0 else 0.0)

    # Sensibilidad spread 1.5x / 2.0x específicamente a 4R
    sp15 = sub["r_net_sp_1_5x"].dropna().to_numpy(dtype="float64") if "r_net_sp_1_5x" in sub else np.array([])
    sp20 = sub["r_net_sp_2_0x"].dropna().to_numpy(dtype="float64") if "r_net_sp_2_0x" in sub else np.array([])
    sp15_rej = int((sub["outcome_sp_1_5x"] == "REJECTED_SPREAD_SL").sum()) if "outcome_sp_1_5x" in sub else 0
    sp20_rej = int((sub["outcome_sp_2_0x"] == "REJECTED_SPREAD_SL").sum()) if "outcome_sp_2_0x" in sub else 0

    durs = sub["duration_min"].to_numpy(dtype="float64")
    sl_pts = sub["gross_risk_pts"].to_numpy(dtype="float64")
    sp_pts = sub["spread_pts"].to_numpy(dtype="float64")

    return {
        "label": label,
        "n_raw_signals": n_raw_signals,
        "n_raw_executed": int(exec_mask.sum()),
        "n_rejected_prefill_sl": n_prefill_rej,
        "n_rejected_other": n_other_rej,
        "n_selected": n_sel,
        "n_contradictory_candle": contra_cnt,
        "daily_freq": round(n_sel / max(1, total_trading_days), 4),
        "tp_count": tp_cnt,
        "sl_count": sl_cnt,
        "ambig_sl_first_count": ambig_cnt,
        "time_close_count": tclose_cnt,
        "data_incomplete_count": incomplete_cnt,
        "win_rate_4r_pct": round(wr_tp, 2),
        "win_rate_ci95": f"[{w_lo}%, {w_hi}%]",
        "exp_r_net": round(exp_net, 4),
        "exp_r_net_ci95_lo": b_lo,
        "exp_r_net_ci95_hi": b_hi,
        "exp_r_gross_denom": round(exp_gross, 4),
        "exp_r_net_open_as_sl_legacy": round(exp_old_pen, 4),
        "sum_r_net": round(float(np.sum(r_net)), 3),
        "profit_factor": pf,
        "mean_sl_pts": round(float(np.mean(sl_pts)), 4),
        "median_sl_pts": round(float(np.median(sl_pts)), 4),
        "mean_spread_pts": round(float(np.mean(sp_pts)), 4),
        "mean_spread_frac_sl": round(float(sub["spread_frac_of_gross_sl"].mean()), 4),
        "mean_comm_usd": round(float(sub["commission_usd"].mean()), 4),
        "mean_risk_gross_usd": round(float(sub["risk_gross_usd"].mean()), 4),
        "mean_risk_net_est_usd": round(float(sub["risk_net_est_usd"].mean()), 4),
        "mean_duration_min": round(float(np.mean(durs)), 2),
        "median_duration_min": round(float(np.median(durs)), 2),
        "p90_duration_min": round(float(np.percentile(durs, 90)), 2),
        "exp_4r_sp_1_5x": round(float(np.mean(sp15)), 4) if len(sp15) else None,
        "sp_1_5x_rej_count": sp15_rej,
        "exp_4r_sp_2_0x": round(float(np.mean(sp20)), 4) if len(sp20) else None,
        "sp_2_0x_rej_count": sp20_rej,
        "overlaps_other_cand_count": int(sub["overlaps_other_candidate"].sum()) if "overlaps_other_candidate" in sub else 0,
    }
