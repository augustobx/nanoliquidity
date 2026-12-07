"""Fase 5: Medición causal de recorridos (5/15/30/60/120m), carrera de primeras barreras (SL vs 1R..4R) y calibración Bid/Ask."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


BARRIER_KS = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0)
HORIZONS_MIN = (5, 15, 30, 60, 120)


def measure_event_paths_ohlc(
    events: list[dict[str, Any]],
    m1_df: pd.DataFrame,
    spec: dict[str, Any],
    comm_rt_per_lot: float,
    max_horizon_sec: int = 86_400,
) -> pd.DataFrame:
    """Evalúa causalmente cada evento sobre barras M1 futuras sin asumir victorias tras tocar SL."""
    if not events or m1_df.empty:
        return pd.DataFrame(events)

    opens_t = m1_df["open_time"].to_numpy(dtype="int64")
    closes_t = m1_df["close_time"].to_numpy(dtype="int64")
    highs = m1_df["high"].to_numpy(dtype="float64")
    lows = m1_df["low"].to_numpy(dtype="float64")
    closes = m1_df["close"].to_numpy(dtype="float64")
    n_bars = len(opens_t)

    tick_size = float(spec["trade_tick_size"])
    tick_val = float(spec["trade_tick_value"])
    min_sl_pts = tick_size * 5.0

    rows: list[dict[str, Any]] = []
    for ev in events:
        t0 = int(ev["entry_utc"])
        is_buy = ev["direction"] == "BUY"
        entry_bid = float(ev["entry_ref_bid"])
        sl_px = float(ev["sl_price"])
        spread_px = float(ev["ohlc_spread_px"])

        # Precio ejecutable de referencia: BUY entra en Ask (Bid + spread), SELL entra en Bid
        exec_px = (entry_bid + spread_px) if is_buy else entry_bid
        # Distancia de riesgo estructural (BUY: Ask - SL_bid; SELL: SL_ask - Bid)
        risk_pts = abs(exec_px - sl_px)
        if risk_pts < min_sl_pts:
            continue

        # Estimación de lote estándar para riesgo teórico USD 25 para convertir comisión ida/vuelta a unidades R
        risk_per_lot = (risk_pts / tick_size) * tick_val
        lot_ref = 25.0 / max(risk_per_lot, 1e-9)
        comm_usd = lot_ref * comm_rt_per_lot
        comm_r = comm_usd / 25.0
        comm_pts = (comm_r * risk_pts)
        spread_r = spread_px / risk_pts
        total_cost_r = spread_r + comm_r  # Fricción total en R respecto a riesgo bruto

        i0 = int(np.searchsorted(opens_t, t0, side="left"))
        i1 = int(np.searchsorted(opens_t, t0 + max_horizon_sec, side="right"))
        if i0 >= n_bars or i1 <= i0:
            continue

        f_hi = highs[i0:i1]
        f_lo = lows[i0:i1]
        f_cl = closes[i0:i1]
        f_ot = opens_t[i0:i1]
        f_ct = closes_t[i0:i1]

        # Excursión bid-ask causal por barra futura:
        # En BUY se liquida en BID (= bar high / bar low directamente).
        # En SELL se liquida en ASK (= bar high + spread_px / bar low + spread_px).
        exit_fav_arr = f_hi if is_buy else (f_lo + spread_px)
        exit_adv_arr = f_lo if is_buy else (f_hi + spread_px)
        close_exit_arr = f_cl if is_buy else (f_cl + spread_px)

        # 1) Recorrido posterior exacto a 5, 15, 30, 60, 120 minutos
        out = dict(ev)
        out["entry_exec_px"] = round(exec_px, 5)
        out["risk_pts"] = round(risk_pts, 5)
        out["spread_r"] = round(spread_r, 4)
        out["comm_usd_at_25"] = round(comm_usd, 4)
        out["comm_r"] = round(comm_r, 4)
        out["total_cost_r"] = round(total_cost_r, 4)

        for hm in HORIZONS_MIN:
            target_t = t0 + hm * 60
            hi_h = int(np.searchsorted(f_ct, target_t, side="right")) - 1
            if hi_h >= 0:
                c_ret_pts = (close_exit_arr[hi_h] - exec_px) if is_buy else (exec_px - close_exit_arr[hi_h])
                out[f"ret_{hm}m_r"] = round((c_ret_pts - comm_pts) / risk_pts, 4)
                out[f"ret_{hm}m_pts"] = round(c_ret_pts, 5)
                if hm == 120:
                    mfe_pts = float(np.max(exit_fav_arr[: hi_h + 1]) - exec_px) if is_buy else float(exec_px - np.min(exit_fav_arr[: hi_h + 1]))
                    mae_pts = float(exec_px - np.min(exit_adv_arr[: hi_h + 1])) if is_buy else float(np.max(exit_adv_arr[: hi_h + 1]) - exec_px)
                    out["mfe_120m_r"] = round(max(0.0, mfe_pts) / risk_pts, 4)
                    out["mae_120m_r"] = round(max(0.0, mae_pts) / risk_pts, 4)
            else:
                out[f"ret_{hm}m_r"] = np.nan
                out[f"ret_{hm}m_pts"] = np.nan
                if hm == 120:
                    out["mfe_120m_r"] = np.nan
                    out["mae_120m_r"] = np.nan

        # 2) Carrera de primera barrera: SL vs objetivos netos {1R, 1.5R, 2R, 2.5R, 3R, 4R}
        sl_hits = (exit_adv_arr <= sl_px) if is_buy else (exit_adv_arr >= sl_px)
        sl_idx = int(np.argmax(sl_hits)) if np.any(sl_hits) else -1
        out["sl_hit"] = sl_idx >= 0
        out["time_to_sl_sec"] = int(f_ct[sl_idx] - t0) if sl_idx >= 0 else None

        # Excursión antes de tocar SL (estricto causal)
        pre_sl_end = (sl_idx + 1) if sl_idx >= 0 else len(f_hi)
        pre_mfe_pts = (
            float(np.max(exit_fav_arr[:pre_sl_end]) - exec_px) if is_buy else float(exec_px - np.min(exit_fav_arr[:pre_sl_end]))
        )
        out["mfe_pre_sl_r"] = round(max(0.0, pre_mfe_pts) / risk_pts, 4)

        any_ambig = False
        for k in BARRIER_KS:
            k_tag = str(k).replace(".", "_")
            # Precio necesario para alcanzar k*R NETO descontando comisión y spread ya incluido en exec_px
            req_pts = k * risk_pts + comm_pts
            tp_px = (exec_px + req_pts) if is_buy else (exec_px - req_pts)
            tp_hits = (exit_fav_arr >= tp_px) if is_buy else (exit_fav_arr <= tp_px)
            tp_idx = int(np.argmax(tp_hits)) if np.any(tp_hits) else -1

            if tp_idx < 0 and sl_idx < 0:
                res_cons = "OPEN_END"
                win_cons = False
                win_opt = False
                amb = False
                t_tp = None
            elif tp_idx >= 0 and sl_idx < 0:
                res_cons = "TP"
                win_cons = True
                win_opt = True
                amb = False
                t_tp = int(f_ct[tp_idx] - t0)
            elif sl_idx >= 0 and tp_idx < 0:
                res_cons = "SL"
                win_cons = False
                win_opt = False
                amb = False
                t_tp = None
            elif tp_idx < sl_idx:
                res_cons = "TP"
                win_cons = True
                win_opt = True
                amb = False
                t_tp = int(f_ct[tp_idx] - t0)
            elif sl_idx < tp_idx:
                res_cons = "SL"
                win_cons = False
                win_opt = False
                amb = False
                t_tp = None
            else:
                # Misma barra M1 OHLC toca tanto SL como TP -> caso ambiguo marcado explícitamente (conservador = SL)
                res_cons = "AMBIGUOUS_SL_FIRST"
                win_cons = False
                win_opt = True
                amb = True
                any_ambig = True
                t_tp = None

            out[f"res_{k_tag}r"] = res_cons
            out[f"win_{k_tag}r"] = win_cons
            out[f"win_opt_{k_tag}r"] = win_opt
            out[f"ambig_{k_tag}r"] = amb
            out[f"time_to_{k_tag}r_sec"] = t_tp

        # Calcular sensibilidad de RR efectivo bajo multiplicadores de spread 1.5x y 2.0x usando el mismo recorrido bruto pre-SL
        for mult_lbl, mult in (("1_5x", 1.5), ("2_0x", 2.0)):
            eff_spread = spread_px * mult
            eff_exec = (entry_bid + eff_spread) if is_buy else entry_bid
            eff_sl = sl_px if is_buy else (sl_px - spread_px + eff_spread)
            eff_risk = max(abs(eff_exec - eff_sl), min_sl_pts)
            eff_comm_pts = ((25.0 / ((eff_risk / tick_size) * tick_val)) * comm_rt_per_lot / 25.0) * eff_risk
            # Evaluar objetivo 2.0R neto bajo spread estresado
            tp2_px = (eff_exec + 2.0 * eff_risk + eff_comm_pts) if is_buy else (eff_exec - 2.0 * eff_risk - eff_comm_pts)
            if is_buy:
                e_fav, e_adv = f_hi, f_lo
                sl_h2 = e_adv <= eff_sl
                tp_h2 = e_fav >= tp2_px
            else:
                e_fav, e_adv = f_lo + eff_spread, f_hi + eff_spread
                sl_h2 = e_adv >= eff_sl
                tp_h2 = e_fav <= tp2_px
            s_i = int(np.argmax(sl_h2)) if np.any(sl_h2) else -1
            t_i = int(np.argmax(tp_h2)) if np.any(tp_h2) else -1
            out[f"win_2_0r_sp_{mult_lbl}"] = bool(t_i >= 0 and (s_i < 0 or t_i < s_i))

        out["has_any_ohlc_ambiguity"] = any_ambig
        rows.append(out)

    return pd.DataFrame(rows)


def calibrate_ticks_vs_ohlc(
    events_df: pd.DataFrame,
    ticks_df: pd.DataFrame,
    spec: dict[str, Any],
    comm_rt_per_lot: float,
    max_horizon_sec: int = 86_400,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Evalúa eventos sobre ticks Bid/Ask reales (ventana diagnóstica ago-dic 2026) comparando exactamente vs OHLC M1."""
    if events_df.empty or ticks_df.empty:
        return pd.DataFrame(), {"events_evaluated": 0}

    t_msc = ticks_df["time_msc"].to_numpy(dtype="int64")
    t_bid = ticks_df["bid"].to_numpy(dtype="float64")
    t_ask = ticks_df["ask"].to_numpy(dtype="float64")
    n_t = len(t_msc)

    tick_size = float(spec["trade_tick_size"])
    tick_val = float(spec["trade_tick_value"])

    comp_rows: list[dict[str, Any]] = []
    for r in events_df.itertuples(index=False):
        t0_ms = int(r.entry_utc) * 1000
        i0 = int(np.searchsorted(t_msc, t0_ms, side="left"))
        i1 = int(np.searchsorted(t_msc, t0_ms + max_horizon_sec * 1000, side="right"))
        if i0 >= n_t or i1 <= i0:
            continue

        is_buy = r.direction == "BUY"
        real_bid = float(t_bid[i0])
        real_ask = float(t_ask[i0])
        real_spread = max(0.0, real_ask - real_bid)
        exec_px = real_ask if is_buy else real_bid
        sl_px = float(r.sl_price)
        risk_pts = abs(exec_px - sl_px)
        if risk_pts < tick_size * 5.0:
            continue

        comm_usd = (25.0 / ((risk_pts / tick_size) * tick_val)) * comm_rt_per_lot
        comm_pts = (comm_usd / 25.0) * risk_pts

        # Secuencia tick a tick desde i0 + 1
        liq_arr = t_bid[i0 + 1 : i1] if is_buy else t_ask[i0 + 1 : i1]
        if len(liq_arr) == 0:
            continue
        sl_h = (liq_arr <= sl_px) if is_buy else (liq_arr >= sl_px)
        s_i = int(np.argmax(sl_h)) if np.any(sl_h) else -1

        row_cmp = {
            "event_id": r.event_id,
            "symbol": r.symbol,
            "scenario": r.scenario,
            "ohlc_spread_px": float(r.ohlc_spread_px),
            "tick_spread_px": round(real_spread, 5),
        }
        for k in (1.0, 2.0, 4.0):
            kt = str(k).replace(".", "_")
            tp_px = (exec_px + k * risk_pts + comm_pts) if is_buy else (exec_px - k * risk_pts - comm_pts)
            tp_h = (liq_arr >= tp_px) if is_buy else (liq_arr <= tp_px)
            t_i = int(np.argmax(tp_h)) if np.any(tp_h) else -1
            tick_win = bool(t_i >= 0 and (s_i < 0 or t_i < s_i))
            ohlc_win = bool(getattr(r, f"win_{kt}r"))
            ohlc_ambig = bool(getattr(r, f"ambig_{kt}r"))
            row_cmp[f"tick_win_{kt}r"] = tick_win
            row_cmp[f"ohlc_win_{kt}r"] = ohlc_win
            row_cmp[f"ohlc_ambig_{kt}r"] = ohlc_ambig
            row_cmp[f"match_{kt}r"] = (tick_win == ohlc_win)
        comp_rows.append(row_cmp)

    cdf = pd.DataFrame(comp_rows)
    if cdf.empty:
        return cdf, {"events_evaluated": 0}
    summary = {
        "events_evaluated": int(len(cdf)),
        "mean_ohlc_spread_px": round(float(cdf["ohlc_spread_px"].mean()), 5),
        "mean_tick_spread_px": round(float(cdf["tick_spread_px"].mean()), 5),
        "ohlc_ambig_2r_pct": round(100.0 * float(cdf["ohlc_ambig_2_0r"].mean()), 2),
        "ohlc_vs_tick_agreement_2r_pct": round(100.0 * float(cdf["match_2_0r"].mean()), 2),
        "tick_win_2r_pct": round(100.0 * float(cdf["tick_win_2_0r"].mean()), 2),
        "ohlc_conserv_win_2r_pct": round(100.0 * float(cdf["ohlc_win_2_0r"].mean()), 2),
    }
    return cdf, summary
