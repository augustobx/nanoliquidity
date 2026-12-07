"""Orquestador reproducible de la Investigación Cuantitativa NanoLiquidity (Fases 1 a 6)."""

from __future__ import annotations

import copy
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from nanoliquidity.config import load_config
from nanoliquidity.history_downloader import HistoryWarehouse, _extract_calendar_holidays_from_df
from nanoliquidity.models import Bar
from nanoliquidity.time_utils import TZ_NY, UTC
from research.phase1_inventory import (
    HOLDOUT_END_UTC,
    HOLDOUT_START_UTC,
    RESEARCH_END_UTC,
    RESEARCH_START_UTC,
    TICK_DIAG_END_UTC,
    TICK_DIAG_START_UTC,
    audit_historical_inventory,
    build_causal_h4_from_h1,
)
from research.phase2_levels import (
    annotate_causal_confluences,
    build_chung_bellotti_levels,
    build_nanoliquidity_levels,
)
from research.phase3_events_and_momentum import (
    build_noise_area_table,
    scan_events_causal,
)
from research.phase5_paths import calibrate_ticks_vs_ohlc, measure_event_paths_ohlc
from research.phase6_stats import (
    compute_stratified_tables,
    evaluate_frozen_hypotheses_on_holdout,
    freeze_preregistered_hypotheses,
    mark_independent_opportunities,
    summarize_group,
)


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


def _evaluate_noise_area_standalone(
    symbol: str,
    m1_df: pd.DataFrame,
    noise_map: dict[int, dict[str, Any]],
    spec: dict[str, Any],
    comm_rt: float,
    start_utc: int,
    end_utc: int,
    partition_name: str,
) -> dict[str, Any]:
    """Benchmark standalone de Zarattini-Aziz-Barbon adaptado sin VWAP de volumen real (evaluación cada 30 min NY)."""
    if m1_df.empty or not noise_map:
        return {"symbol": symbol, "partition": partition_name, "trades": 0}

    tick_size = float(spec["trade_tick_size"])
    point = float(spec["point"])
    tick_val = float(spec["trade_tick_value"])
    sub = m1_df[(m1_df["open_time"] >= start_utc) & (m1_df["close_time"] <= end_utc)].reset_index(drop=True)
    if sub.empty:
        return {"symbol": symbol, "partition": partition_name, "trades": 0}

    dt_ny = pd.to_datetime(sub["close_time"], unit="s", utc=True).dt.tz_convert(TZ_NY)
    sub = sub.copy()
    sub["date_ny"] = dt_ny.dt.date
    sub["hm"] = dt_ny.dt.hour * 60 + dt_ny.dt.minute

    check_mins = {10 * 60, 10 * 60 + 30, 11 * 60, 11 * 60 + 30, 12 * 60, 12 * 60 + 30, 13 * 60, 13 * 60 + 30, 14 * 60, 14 * 60 + 30, 15 * 60, 15 * 60 + 30}
    eod_hm = 15 * 60 + 55 if symbol == "NAS100" else 16 * 60 + 55

    trades: list[dict[str, Any]] = []
    for d_ny, grp in sub.groupby("date_ny", sort=True):
        grp = grp.reset_index(drop=True)
        # Máx 1 entrada direccional por sesión para medir pureza sin re-entradas escaladas
        pos = None
        for r in grp.itertuples(index=False):
            ct = int(r.close_time)
            hm = int(r.hm)
            c_px = float(r.close)
            sp = max(float(r.spread) * point, tick_size * (10.0 if symbol == "XAUUSD" else 6.0))
            nm = noise_map.get(ct)

            if pos is not None:
                # Salida al volver dentro de la Noise Area (regla de stop/salida del paper) o cierre EOD
                hit_back_in = False
                if nm is not None:
                    if pos["dir"] == "BUY" and c_px < nm["noise_upper"]:
                        hit_back_in = True
                    elif pos["dir"] == "SELL" and c_px > nm["noise_lower"]:
                        hit_back_in = True
                if hit_back_in or hm >= eod_hm:
                    exit_px = c_px if pos["dir"] == "BUY" else (c_px + sp)
                    pnl_pts = (exit_px - pos["entry"]) if pos["dir"] == "BUY" else (pos["entry"] - exit_px)
                    sigma_pts = pos["sigma_pts"]
                    lot_ref = 25.0 / max((sigma_pts / tick_size) * tick_val, 1e-9)
                    comm_r = (lot_ref * comm_rt) / 25.0
                    net_r = (pnl_pts / max(sigma_pts, tick_size)) - comm_r
                    trades.append({"date": str(d_ny), "dir": pos["dir"], "net_r": net_r, "pnl_pts": pnl_pts})
                    pos = None
                    break
            elif hm in check_mins and nm is not None:
                sig_pts = max(float(nm["noise_upper"] - nm["noise_lower"]) * 0.5, tick_size * 20.0)
                if nm["noise_regime"] == "ABOVE_UPPER":
                    pos = {"dir": "BUY", "entry": c_px + sp, "sigma_pts": sig_pts}
                elif nm["noise_regime"] == "BELOW_LOWER":
                    pos = {"dir": "SELL", "entry": c_px, "sigma_pts": sig_pts}

    if not trades:
        return {"symbol": symbol, "partition": partition_name, "trades": 0}
    tdf = pd.DataFrame(trades)
    wins = (tdf["net_r"] > 0).sum()
    return {
        "symbol": symbol,
        "partition": partition_name,
        "trades": int(len(tdf)),
        "buy_trades": int((tdf["dir"] == "BUY").sum()),
        "sell_trades": int((tdf["dir"] == "SELL").sum()),
        "win_rate_pct": round(100.0 * wins / len(tdf), 2),
        "mean_net_r": round(float(tdf["net_r"].mean()), 4),
        "sum_net_r": round(float(tdf["net_r"].sum()), 2),
        "buy_mean_net_r": round(float(tdf[tdf["dir"] == "BUY"]["net_r"].mean()), 4) if (tdf["dir"] == "BUY").any() else None,
        "sell_mean_net_r": round(float(tdf[tdf["dir"] == "SELL"]["net_r"].mean()), 4) if (tdf["dir"] == "SELL").any() else None,
    }


def main() -> int:
    t_wall0 = time.perf_counter()
    cfg = load_config(ROOT_DIR / "config.json")
    wh = HistoryWarehouse(ROOT_DIR / "data" / "history")
    out_dir = ROOT_DIR / "research" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("[Fase 1] Auditando inventario histórico y generando H4 causal...")
    inv = audit_historical_inventory(wh, out_dir)

    # Cargar feriados verificables del calendario descargado
    cal_files = sorted(wh.cal_dir.glob("*.parquet"))
    cal_holidays: set[Any] = set()
    if cal_files:
        cal_df = pd.concat([pd.read_parquet(f) for f in cal_files], ignore_index=True)
        cal_holidays = _extract_calendar_holidays_from_df(cal_df)

    partitions = [
        ("RESEARCH", RESEARCH_START_UTC, RESEARCH_END_UTC),
        ("RESERVED_HOLDOUT", HOLDOUT_START_UTC, HOLDOUT_END_UTC),
        ("EXPOSED_TICK_DIAGNOSTIC", TICK_DIAG_START_UTC, TICK_DIAG_END_UTC),
    ]

    all_events_by_part: dict[str, list[pd.DataFrame]] = {p[0]: [] for p in partitions}
    all_levels_rows: list[dict[str, Any]] = []
    noise_benchmarks: list[dict[str, Any]] = []
    tick_calibrations: list[dict[str, Any]] = []

    for sym in ("XAUUSD", "NAS100"):
        spec = json.loads((wh.specs_dir / f"{sym}.json").read_text(encoding="utf-8"))["spec"]
        tick_size = float(spec["trade_tick_size"])
        point = float(spec["point"])
        comm_rt = float(cfg["execution"]["commission_round_trip_per_lot"].get(sym, 0.0))

        # Cargar barras desde 2024-01-20 hasta 2026-12-05 (M1, M5, M15, H1 + H4 causal)
        load_start = int(datetime(2024, 1, 20, 0, 0, tzinfo=UTC).timestamp())
        print(f"[{sym}] Cargando Parquets M1/M5/M15/H1...")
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
            Bar(sym, "H4", int(r.open_time), int(r.close_time), float(r.open), float(r.high), float(r.low), float(r.close), int(r.tick_volume), int(r.spread))
            for r in h4_df.itertuples(index=False)
        ]

        print(f"[{sym}] Calculando niveles causales (Chung & Bellotti M15/H1 + NanoLiquidity PDH/PDL/Ses/M15/EQ/H1/H4)...")
        cb_m15 = build_chung_bellotti_levels(sym, m15_bars, "M15", lookback_w=32, tick_size=tick_size, atr_gamma_mult=0.20, ttl_hours=72)
        cb_h1 = build_chung_bellotti_levels(sym, h1_bars, "H1", lookback_w=24, tick_size=tick_size, atr_gamma_mult=0.20, ttl_hours=120)
        nl_lvls = build_nanoliquidity_levels(sym, m5_bars, m15_bars, h1_bars, h4_bars, tick_size, load_start, TICK_DIAG_END_UTC, cal_holidays=cal_holidays)
        all_lvls = cb_m15 + cb_h1 + nl_lvls
        annotate_causal_confluences(all_lvls)
        print(f"[{sym}] Total niveles detectados: CB_M15={len(cb_m15)}, CB_H1={len(cb_h1)}, NanoLQ={len(nl_lvls)}")

        print(f"[{sym}] Calculando tabla causal Noise Area (Zarattini-Aziz-Barbon)...")
        noise_map = build_noise_area_table(sym, m1_df, lookback_days=14)

        for part_name, p_start, p_end in partitions:
            # Clonar limpiamente los niveles relevantes de la partición para aislamiento estricto entre muestras
            p_lvls = [
                copy.copy(lv)
                for lv in all_lvls
                if lv.available_from_utc <= p_end and (lv.expires_at_utc is None or lv.expires_at_utc >= p_start - 7 * 86400)
            ]
            for lv_c in p_lvls:
                lv_c.status = "ACTIVE"
                lv_c.prev_bounces = 0
                lv_c.prev_penetrations = 0
                lv_c.last_reaction_utc = None
                lv_c.in_zone_from = None
                lv_c.in_zone_breached_outer = False
            print(f"[{sym} | {part_name}] Escaneando eventos A/B/C/D sobre {len(p_lvls)} niveles...")
            evs = scan_events_causal(sym, m1_bars, m5_bars, h1_bars, p_lvls, noise_map, tick_size, point, p_start, p_end, part_name)
            print(f"[{sym} | {part_name}] Eventos detectados: {len(evs)} -> midiendo recorridos 5/15/30/60/120m y barreras 1R..4R...")
            # Ventana forward extendida hasta p_end + 86400 dentro del slice del período (para no cruzar al holdout cuando medimos RESEARCH)
            fwd_limit = RESEARCH_END_UTC + 86400 if part_name == "RESEARCH" else (HOLDOUT_END_UTC + 86400 if part_name == "RESERVED_HOLDOUT" else TICK_DIAG_END_UTC)
            m1_part = m1_df[(m1_df["open_time"] >= p_start - 3600) & (m1_df["open_time"] <= fwd_limit)].reset_index(drop=True)
            edf = measure_event_paths_ohlc(evs, m1_part, spec, comm_rt)
            if not edf.empty:
                all_events_by_part[part_name].append(edf)

            # Benchmark standalone Noise Area
            nb = _evaluate_noise_area_standalone(sym, m1_df, noise_map, spec, comm_rt, p_start, p_end, part_name)
            noise_benchmarks.append(nb)

            # En ventana de ticks Bid/Ask reales (ago-dic 2026): calibrar exactamente ticks vs OHLC M1
            if part_name == "EXPOSED_TICK_DIAGNOSTIC" and not edf.empty:
                print(f"[{sym} | {part_name}] Calibrando precisión OHLC M1 vs Ticks Bid/Ask reales...")
                ticks_df = wh.load_ticks_df(sym, TICK_DIAG_START_UTC, TICK_DIAG_END_UTC + 86400, columns=["time_msc", "bid", "ask"])
                cal_df_sym, cal_sum = calibrate_ticks_vs_ohlc(edf, ticks_df, spec, comm_rt)
                cal_sum["symbol"] = sym
                tick_calibrations.append(cal_sum)
                if not cal_df_sym.empty:
                    cal_df_sym.to_csv(out_dir / f"tick_vs_ohlc_events_{sym}.csv", index=False)

        for lv in all_lvls:
            if lv.available_from_utc <= TICK_DIAG_END_UTC:
                d_lv = {
                    "level_id": lv.level_id,
                    "symbol": lv.symbol,
                    "level_type": lv.level_type,
                    "category": lv.category,
                    "source_methodology": lv.source_methodology,
                    "timeframe": lv.timeframe,
                    "direction_side": lv.direction_side,
                    "price": lv.price,
                    "zone_low": lv.zone_low,
                    "zone_high": lv.zone_high,
                    "zone_width": round(abs(lv.zone_high - lv.zone_low), 5),
                    "formed_at_utc": lv.formed_at_utc,
                    "available_from_utc": lv.available_from_utc,
                    "age_at_end_h": round(max(0.0, ((lv.expires_at_utc or TICK_DIAG_END_UTC) - lv.available_from_utc) / 3600.0), 2),
                    "prev_bounces": lv.prev_bounces,
                    "prev_penetrations": lv.prev_penetrations,
                    "last_reaction_utc": lv.last_reaction_utc,
                    "sec_since_last_reaction": (lv.last_reaction_utc - lv.available_from_utc) if lv.last_reaction_utc else None,
                    "confluences_count": lv.confluences_count,
                    "confluence_tags": ",".join(lv.confluence_tags),
                    "status": lv.status,
                }
                all_levels_rows.append(d_lv)

    # Exportar inventario de niveles detectados
    levels_df = pd.DataFrame(all_levels_rows)
    if not levels_df.empty:
        levels_df.to_parquet(out_dir / "detected_levels.parquet", index=False)
        levels_df.groupby(["symbol", "source_methodology", "level_type", "timeframe"]).agg(
            count=("level_id", "count"),
            avg_zone_width=("zone_width", "mean"),
            avg_prev_bounces=("prev_bounces", "mean"),
            avg_prev_pens=("prev_penetrations", "mean"),
            pct_with_confluence=("confluences_count", lambda s: round(100.0 * (s > 0).mean(), 2)),
        ).reset_index().to_csv(out_dir / "levels_summary.csv", index=False)

    # Fase 6: Consolidar eventos por partición, marcar oportunidades independientes y congelar hipótesis antes de tocar HOLDOUT
    part_dfs: dict[str, pd.DataFrame] = {}
    for p_name, dfs in all_events_by_part.items():
        if dfs:
            merged = pd.concat(dfs, ignore_index=True)
            merged = mark_independent_opportunities(merged, min_sep_sec=1800)
            merged.to_parquet(out_dir / f"events_{p_name.lower()}.parquet", index=False)
            part_dfs[p_name] = merged
        else:
            part_dfs[p_name] = pd.DataFrame()

    res_df = part_dfs["RESEARCH"]
    hold_df = part_dfs["RESERVED_HOLDOUT"]
    diag_df = part_dfs["EXPOSED_TICK_DIAGNOSTIC"]

    print("[Fase 6] Generando tablas estadísticas desagrupadas de RESEARCH...")
    compute_stratified_tables(res_df, out_dir, "research")
    frozen = freeze_preregistered_hypotheses(res_df, out_dir / "frozen_hypotheses.json", min_indep=40)
    print(f"[Fase 6] Hipótesis congeladas preregistradas desde RESEARCH: {len(frozen)}")

    print("[Fase 6] Evaluando UNA VEZ hipótesis congeladas sobre RESERVED_HOLDOUT (ene-jul 2026)...")
    hold_eval = evaluate_frozen_hypotheses_on_holdout(frozen, hold_df, out_dir / "holdout_evaluation.json")
    compute_stratified_tables(hold_df, out_dir, "holdout")
    if not diag_df.empty:
        compute_stratified_tables(diag_df, out_dir, "tickdiag")

    pd.DataFrame(noise_benchmarks).to_csv(out_dir / "noise_area_standalone.csv", index=False)
    pd.DataFrame(tick_calibrations).to_csv(out_dir / "tick_vs_ohlc_calibration.csv", index=False)

    meta = {
        "completed_utc": datetime.now(tz=UTC).isoformat(),
        "elapsed_seconds": round(time.perf_counter() - t_wall0, 2),
        "research_events": int(len(res_df)),
        "research_independent": int(res_df["is_independent"].sum()) if not res_df.empty else 0,
        "holdout_events": int(len(hold_df)),
        "holdout_independent": int(hold_df["is_independent"].sum()) if not hold_df.empty else 0,
        "tickdiag_events": int(len(diag_df)),
        "levels_total": int(len(levels_df)),
        "frozen_hypotheses_count": len(frozen),
        "holdout_replicated_count": sum(1 for h in hold_eval if h["holdout_replicated_positive"]),
    }
    (out_dir / "run_summary.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print("RESUMEN:", json.dumps(meta, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
