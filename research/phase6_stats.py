"""Fase 6: Estadística desagrupada (Wilson + Bootstrap diario por clúster), sensibilidad al spread y validación reservada."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


BARRIER_KS = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0)


def mark_independent_opportunities(df: pd.DataFrame, min_sep_sec: int = 1800) -> pd.DataFrame:
    """Marca oportunidades independientes separadas >= min_sep_sec por (symbol, scenario, direction)."""
    if df.empty:
        return df.copy()
    out = df.sort_values("entry_utc").reset_index(drop=True).copy()
    ind_flags = np.zeros(len(out), dtype=bool)
    last_t: dict[tuple[str, str, str], int] = {}
    for idx, r in enumerate(out.itertuples(index=False)):
        key = (str(r.symbol), str(r.scenario), str(r.direction))
        t = int(r.entry_utc)
        if t - last_t.get(key, -10**9) >= min_sep_sec:
            ind_flags[idx] = True
            last_t[key] = t
    out["is_independent"] = ind_flags
    return out


def wilson_ci_95(wins: int, total: int) -> tuple[float, float]:
    if total <= 0:
        return 0.0, 0.0
    z = 1.959963984540054
    p = wins / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return round(max(0.0, center - half) * 100.0, 2), round(min(1.0, center + half) * 100.0, 2)


def daily_cluster_bootstrap_ci(
    dates: np.ndarray,
    r_vals: np.ndarray,
    n_boot: int = 400,
    seed: int = 42,
) -> tuple[float, float]:
    """Intervalo de confianza 95% por remuestreo en bloques diarios (preserva dependencia intra-día)."""
    if len(r_vals) == 0:
        return 0.0, 0.0
    uniq_days, inv = np.unique(dates, return_inverse=True)
    n_days = len(uniq_days)
    if n_days < 3:
        m = float(np.mean(r_vals))
        return round(m, 4), round(m, 4)

    day_sums = np.bincount(inv, weights=r_vals)
    day_cnts = np.bincount(inv)
    rng = np.random.default_rng(seed)
    idx_mat = rng.integers(0, n_days, size=(n_boot, n_days))
    boot_sums = day_sums[idx_mat].sum(axis=1)
    boot_cnts = np.maximum(day_cnts[idx_mat].sum(axis=1), 1)
    means = boot_sums / boot_cnts
    lo, hi = np.percentile(means, [2.5, 97.5])
    return round(float(lo), 4), round(float(hi), 4)


def summarize_group(sub: pd.DataFrame, total_trading_days: int = 1, seed: int = 42) -> dict[str, Any]:
    """Calcula métricas completas sobre oportunidades independientes + conteo total de eventos."""
    n_events = int(len(sub))
    if n_events == 0:
        return {"n_events": 0, "n_independent": 0}
    ind = sub[sub["is_independent"]] if "is_independent" in sub.columns else sub
    n_ind = int(len(ind))
    if n_ind == 0:
        return {"n_events": n_events, "n_independent": 0}

    mean_comm_r = float(ind["comm_r"].mean()) if "comm_r" in ind else 0.0
    mean_sp_r = float(ind["spread_r"].mean()) if "spread_r" in ind else 0.0
    dates_arr = ind["entry_date_utc"].to_numpy()

    row: dict[str, Any] = {
        "n_events": n_events,
        "n_independent": n_ind,
        "daily_freq_indep": round(n_ind / max(1, total_trading_days), 3),
        "mean_risk_pts": round(float(ind["risk_pts"].mean()), 3),
        "mean_spread_r": round(mean_sp_r, 4),
        "mean_comm_r": round(mean_comm_r, 4),
        "ambig_2r_pct": round(100.0 * float(ind["ambig_2_0r"].mean()), 2),
        "open_end_2r_pct": round(100.0 * float((ind["res_2_0r"] == "OPEN_END").mean()), 2),
    }
    for hm in (5, 15, 30, 60, 120):
        col = f"ret_{hm}m_r"
        row[f"mean_ret_{hm}m_r"] = round(float(ind[col].dropna().mean()), 4) if col in ind and ind[col].notna().any() else None
    row["mean_mfe_120m_r"] = round(float(ind["mfe_120m_r"].dropna().mean()), 4) if ind["mfe_120m_r"].notna().any() else None
    row["mean_mae_120m_r"] = round(float(ind["mae_120m_r"].dropna().mean()), 4) if ind["mae_120m_r"].notna().any() else None

    for k in BARRIER_KS:
        kt = str(k).replace(".", "_")
        wins_arr = ind[f"win_{kt}r"].to_numpy(dtype=bool)
        w_cnt = int(wins_arr.sum())
        p_w = w_cnt / n_ind
        ci_lo, ci_hi = wilson_ci_95(w_cnt, n_ind)
        # Resultado por trade exacto descontando comisión en pérdidas también
        comm_arr = ind["comm_r"].to_numpy(dtype="float64")
        r_trades = np.where(wins_arr, float(k), -(1.0 + comm_arr))
        exp_net = float(np.mean(r_trades))
        row[f"p_{kt}r_pct"] = round(p_w * 100.0, 2)
        row[f"p_{kt}r_ci95"] = f"[{ci_lo}%, {ci_hi}%]"
        row[f"exp_{kt}r_net"] = round(exp_net, 4)
        if k in (1.0, 2.0, 3.0, 4.0):
            b_lo, b_hi = daily_cluster_bootstrap_ci(dates_arr, r_trades, n_boot=400, seed=seed)
            row[f"exp_{kt}r_ci_lo"] = b_lo
            row[f"exp_{kt}r_ci_hi"] = b_hi

    # Sensibilidad al spread en 2.0R (1.5x y 2.0x)
    for mult_lbl in ("1_5x", "2_0x"):
        col_s = f"win_2_0r_sp_{mult_lbl}"
        if col_s in ind:
            w_s = ind[col_s].to_numpy(dtype=bool)
            comm_arr = ind["comm_r"].to_numpy(dtype="float64")
            row[f"exp_2_0r_sp_{mult_lbl}"] = round(float(np.mean(np.where(w_s, 2.0, -(1.0 + comm_arr)))), 4)
    return row


def compute_stratified_tables(df: pd.DataFrame, out_dir: Path, prefix: str) -> dict[str, pd.DataFrame]:
    """Genera tablas estadísticas estratificadas por todas las dimensiones requeridas."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if df.empty:
        return {}
    total_days = max(1, int(df["entry_date_utc"].nunique()))

    dims: list[tuple[str, list[str]]] = [
        ("overall", ["symbol", "scenario"]),
        ("by_direction", ["symbol", "scenario", "direction"]),
        ("by_trend", ["symbol", "scenario", "h1_bias"]),
        ("by_trend_alignment", ["symbol", "scenario", "trend_alignment"]),
        ("by_session", ["symbol", "scenario", "session"]),
        ("by_volatility", ["symbol", "scenario", "vol_regime"]),
        ("by_level_type", ["symbol", "scenario", "level_type"]),
        ("by_methodology", ["symbol", "scenario", "source_methodology"]),
        ("by_timeframe", ["symbol", "scenario", "level_timeframe"]),
        ("by_prev_bounces", ["symbol", "scenario", "prev_bounces_bucket"]),
        ("by_level_age", ["symbol", "scenario", "age_bucket"]),
        ("by_noise_area", ["symbol", "scenario", "noise_alignment"]),
        ("by_monthly", ["symbol", "scenario", "entry_ym"]),
    ]

    tables: dict[str, pd.DataFrame] = {}
    for name, cols in dims:
        rows: list[dict[str, Any]] = []
        for keys, grp in df.groupby(cols, dropna=False, sort=True):
            if not isinstance(keys, tuple):
                keys = (keys,)
            meta = {c: v for c, v in zip(cols, keys)}
            meta.update(summarize_group(grp, total_trading_days=total_days))
            rows.append(meta)
        tdf = pd.DataFrame(rows)
        if not tdf.empty:
            tdf.to_csv(out_dir / f"{prefix}_{name}.csv", index=False)
        tables[name] = tdf
    return tables


def freeze_preregistered_hypotheses(
    research_df: pd.DataFrame,
    out_path: Path,
    min_indep: int = 40,
) -> list[dict[str, Any]]:
    """Selecciona y congela hipótesis EXCLUSIVAMENTE desde RESEARCH usando criterios preregistrados estrictos."""
    candidates: list[dict[str, Any]] = []
    if research_df.empty:
        out_path.write_text("[]", encoding="utf-8")
        return candidates

    total_days = max(1, int(research_df["entry_date_utc"].nunique()))
    slice_specs: list[tuple[str, list[str]]] = [
        ("SCENARIO", ["symbol", "scenario"]),
        ("SCENARIO_DIRECTION", ["symbol", "scenario", "direction"]),
        ("SCENARIO_TREND_ALIGN", ["symbol", "scenario", "trend_alignment"]),
        ("SCENARIO_NOISE_ALIGN", ["symbol", "scenario", "noise_alignment"]),
        ("SCENARIO_LEVEL_CAT", ["symbol", "scenario", "level_category"]),
        ("SCENARIO_SESSION", ["symbol", "scenario", "session"]),
    ]

    seen_ids: set[str] = set()
    for spec_name, cols in slice_specs:
        for keys, grp in research_df.groupby(cols, dropna=False, sort=True):
            if not isinstance(keys, tuple):
                keys = (keys,)
            st = summarize_group(grp, total_trading_days=total_days)
            if st["n_independent"] < min_indep:
                continue
            # Criterio preregistrado conservador: límite inferior IC 95% > 0 en 2R o 4R neto, y sobrevive estrés spread 1.5x > 0
            pass_2r = (st.get("exp_2_0r_ci_lo", -9) > 0.0) and (st.get("exp_2_0r_sp_1_5x", -9) > 0.0)
            pass_4r = (st.get("exp_4_0r_ci_lo", -9) > 0.0)
            if pass_2r or pass_4r:
                flt = {c: str(v) for c, v in zip(cols, keys)}
                hid = f"{spec_name}:" + "|".join(f"{c}={v}" for c, v in flt.items())
                if hid in seen_ids:
                    continue
                seen_ids.add(hid)
                candidates.append(
                    {
                        "hypothesis_id": hid,
                        "slice_family": spec_name,
                        "filter": flt,
                        "research_stats": st,
                        "criterion_passed": "2R_AND_SPREAD_1_5X" if pass_2r else "4R_CI_LO_POS",
                    }
                )

    candidates.sort(key=lambda c: (-c["research_stats"].get("exp_2_0r_ci_lo", -9), -c["research_stats"]["n_independent"]))
    out_path.write_text(json.dumps(candidates, indent=2, ensure_ascii=False), encoding="utf-8")
    return candidates


def evaluate_frozen_hypotheses_on_holdout(
    frozen_hypotheses: list[dict[str, Any]],
    holdout_df: pd.DataFrame,
    out_path: Path,
) -> list[dict[str, Any]]:
    """Evalúa UNA SOLA VEZ las hipótesis ya congeladas en el período reservado ene-jul 2026."""
    results: list[dict[str, Any]] = []
    total_days = max(1, int(holdout_df["entry_date_utc"].nunique())) if not holdout_df.empty else 1
    for hyp in frozen_hypotheses:
        flt = hyp["filter"]
        sub = holdout_df
        for col, val in flt.items():
            sub = sub[sub[col].astype(str) == str(val)]
        hst = summarize_group(sub, total_trading_days=total_days)
        r_st = hyp["research_stats"]
        replicated_2r = hst.get("n_independent", 0) >= 10 and (hst.get("exp_2_0r_net") or -9) > 0
        replicated_4r = hst.get("n_independent", 0) >= 10 and (hst.get("exp_4_0r_net") or -9) > 0
        results.append(
            {
                "hypothesis_id": hyp["hypothesis_id"],
                "filter": flt,
                "criterion_passed": hyp["criterion_passed"],
                "research_n_ind": r_st["n_independent"],
                "research_exp_2r": r_st.get("exp_2_0r_net"),
                "research_exp_2r_ci_lo": r_st.get("exp_2_0r_ci_lo"),
                "research_exp_4r": r_st.get("exp_4_0r_net"),
                "holdout_n_ind": hst.get("n_independent", 0),
                "holdout_exp_2r": hst.get("exp_2_0r_net"),
                "holdout_exp_2r_ci_lo": hst.get("exp_2_0r_ci_lo"),
                "holdout_exp_4r": hst.get("exp_4_0r_net"),
                "holdout_p_2r_pct": hst.get("p_2_0r_pct"),
                "holdout_p_4r_pct": hst.get("p_4_0r_pct"),
                "holdout_replicated_positive": bool(replicated_2r or replicated_4r),
            }
        )
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return results
