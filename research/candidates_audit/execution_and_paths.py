"""Evaluador causal post-señal (OHLC M1 y Ticks Bid/Ask reales) alineado al motor de riesgo 4R neto de NanoLiquidity."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from nanoliquidity.risk import snap_price, snap_volume_down

HORIZONS_MIN = (5, 15, 30, 60, 120)


def _compute_4r_plan(
    *,
    is_buy: bool,
    exec_px: float,
    sl_px: float,
    spread_px: float,
    tick_size: float,
    tick_val: float,
    comm_rt_per_lot: float,
    volume_min: float = 0.01,
    volume_step: float = 0.01,
    volume_max: float = 100.0,
    risk_budget_usd: float = 25.0,
) -> dict[str, Any]:
    """Calcula plan 4R neto alineado con nanoliquidity/risk.py distinguiendo riesgo bruto y pérdida neta estimada."""
    gross_risk_pts = round(abs(exec_px - sl_px), 5)
    gross_sl_usd_per_lot = (gross_risk_pts / tick_size) * tick_val
    net_sl_usd_per_lot = gross_sl_usd_per_lot + comm_rt_per_lot

    raw_vol = min(volume_max, risk_budget_usd / max(net_sl_usd_per_lot, 1e-9))
    vol = snap_volume_down(raw_vol, volume_step)
    min_vol_exceeded = vol < volume_min
    eff_vol = vol if vol >= volume_min else volume_min

    risk_gross_usd = round(gross_sl_usd_per_lot * eff_vol, 4)
    comm_usd = round(comm_rt_per_lot * eff_vol, 4)
    risk_net_est_usd = round(net_sl_usd_per_lot * eff_vol, 4)

    needed_gross_usd_per_lot = 4.0 * net_sl_usd_per_lot + comm_rt_per_lot
    needed_ticks = max(1, math.ceil(needed_gross_usd_per_lot / max(tick_val, 1e-9)))
    tp_dist_pts = round(needed_ticks * tick_size, 5)
    tp_px = round(snap_price(exec_px + tp_dist_pts if is_buy else exec_px - tp_dist_pts, tick_size, up=is_buy), 2)

    gross_tp_pts = abs(tp_px - exec_px)
    gross_tp_usd = round((gross_tp_pts / tick_size) * tick_val * eff_vol, 4)
    net_tp_usd = round(gross_tp_usd - comm_usd, 4)

    return {
        "volume": round(eff_vol, 4),
        "min_vol_exceeds_budget": min_vol_exceeded,
        "gross_risk_pts": gross_risk_pts,
        "tp_price": tp_px,
        "tp_dist_pts": round(gross_tp_pts, 5),
        "spread_pts": round(spread_px, 5),
        "spread_frac_of_gross_sl": round(spread_px / max(gross_risk_pts, 1e-9), 4),
        "risk_gross_usd": risk_gross_usd,
        "commission_usd": comm_usd,
        "risk_net_est_usd": risk_net_est_usd,
        "net_tp_usd": net_tp_usd,
        "planned_rr_net": round(net_tp_usd / max(risk_net_est_usd, 1e-9), 4),
        "planned_rr_gross": round(net_tp_usd / max(risk_gross_usd, 1e-9), 4),
    }


def evaluate_events_ohlc(
    events: list[dict[str, Any]],
    m1_df: pd.DataFrame,
    spec: dict[str, Any],
    comm_rt_per_lot: float,
    max_horizon_sec: int = 86_400,
    risk_budget_usd: float = 25.0,
) -> pd.DataFrame:
    """Ejecuta eventos causalmente en el primer precio M1 posterior a la señal y mide recorridos 120m + carrera 24h."""
    if not events or m1_df.empty:
        return pd.DataFrame(events)

    opens_t = m1_df["open_time"].to_numpy(dtype="int64")
    closes_t = m1_df["close_time"].to_numpy(dtype="int64")
    opens_p = m1_df["open"].to_numpy(dtype="float64")
    highs_p = m1_df["high"].to_numpy(dtype="float64")
    lows_p = m1_df["low"].to_numpy(dtype="float64")
    closes_p = m1_df["close"].to_numpy(dtype="float64")
    spreads_raw = m1_df["spread"].to_numpy(dtype="float64") if "spread" in m1_df else np.full(len(opens_t), 12.0)

    n_bars = len(opens_t)
    tick_size = float(spec["trade_tick_size"])
    tick_val = float(spec["trade_tick_value"])
    point = float(spec.get("point", tick_size))
    volume_min = float(spec.get("volume_min", 0.01))
    volume_step = float(spec.get("volume_step", 0.01))
    volume_max = float(spec.get("volume_max", 100.0))
    min_stop_dist = tick_size * 5.0

    rows: list[dict[str, Any]] = []
    for ev in events:
        sig_utc = int(ev["signal_utc"])
        is_buy = ev["direction"] == "BUY"
        sl_px = float(ev["sl_price"])

        # Primer instante ejecutable ESTRICTAMENTE posterior o igual al cierre de la señal (apertura de siguiente M1)
        i0 = int(np.searchsorted(opens_t, sig_utc, side="left"))
        if i0 >= n_bars:
            out = dict(ev)
            out["execution_status"] = "REJECTED_NO_FUTURE_DATA"
            out["data_incomplete"] = True
            rows.append(out)
            continue

        entry_utc = int(opens_t[i0])
        entry_delay_sec = entry_utc - sig_utc
        entry_bid = float(opens_p[i0])
        spread_px = max(float(spreads_raw[i0]) * point, tick_size * 10.0)
        entry_ask = round(entry_bid + spread_px, 5)
        exec_px = round(snap_price(entry_ask if is_buy else entry_bid, tick_size, up=is_buy), 2)

        # Rechazo causal si el precio ya atravesó el SL antes del fill o si la distancia es inválida
        pre_fill_breach = (is_buy and entry_bid <= sl_px + 1e-12) or ((not is_buy) and entry_ask >= sl_px - 1e-12)
        invalid_dist = abs(exec_px - sl_px) < min_stop_dist
        if pre_fill_breach or invalid_dist:
            out = dict(ev)
            out["entry_utc"] = entry_utc
            out["entry_delay_sec"] = entry_delay_sec
            out["entry_bid"] = round(entry_bid, 5)
            out["entry_ask"] = round(entry_ask, 5)
            out["entry_exec_px"] = exec_px
            out["spread_px"] = round(spread_px, 5)
            out["execution_status"] = "REJECTED_PRE_FILL_SL_BREACH" if pre_fill_breach else "REJECTED_MIN_STOP_DIST"
            out["data_incomplete"] = bool(entry_delay_sec > 300)
            rows.append(out)
            continue

        plan = _compute_4r_plan(
            is_buy=is_buy,
            exec_px=exec_px,
            sl_px=sl_px,
            spread_px=spread_px,
            tick_size=tick_size,
            tick_val=tick_val,
            comm_rt_per_lot=comm_rt_per_lot,
            volume_min=volume_min,
            volume_step=volume_step,
            volume_max=volume_max,
            risk_budget_usd=risk_budget_usd,
        )

        horizon_end = entry_utc + max_horizon_sec
        i1 = int(np.searchsorted(opens_t, horizon_end, side="right"))
        data_end_truncated = int(closes_t[min(i1 - 1, n_bars - 1)]) < horizon_end - 600 if i1 > i0 else True

        f_hi = highs_p[i0:i1]
        f_lo = lows_p[i0:i1]
        f_cl = closes_p[i0:i1]
        f_ct = closes_t[i0:i1]
        f_ot = opens_t[i0:i1]
        f_sp = np.maximum(spreads_raw[i0:i1] * point, tick_size * 10.0)

        # Detección de huecos grandes internos dentro de la ventana de 24h (>1h en días sin ser cierre de fin de semana)
        max_bar_gap_sec = int(np.max(np.diff(f_ot))) if len(f_ot) > 1 else 0

        exit_fav = f_hi if is_buy else (f_lo + f_sp)
        exit_adv = f_lo if is_buy else (f_hi + f_sp)
        exit_cls = f_cl if is_buy else (f_cl + f_sp)

        out = dict(ev)
        out["execution_mode"] = "OHLC_M1"
        out["execution_status"] = "EXECUTED"
        out["entry_utc"] = entry_utc
        out["entry_delay_sec"] = entry_delay_sec
        out["entry_bid"] = round(entry_bid, 5)
        out["entry_ask"] = round(entry_ask, 5)
        out["entry_exec_px"] = exec_px
        out["spread_px"] = round(spread_px, 5)
        out["data_incomplete"] = bool(entry_delay_sec > 300 or data_end_truncated)
        out["data_end_truncated"] = data_end_truncated
        out["max_bar_gap_sec_24h"] = max_bar_gap_sec
        out.update(plan)

        # 1) Recorridos descriptivos hasta 120 minutos (netos de comisión y spread en denominador R_net)
        net_sl_pts_equiv = plan["gross_risk_pts"] + (comm_rt_per_lot / tick_val) * tick_size
        for hm in HORIZONS_MIN:
            tgt_t = entry_utc + hm * 60
            hi_h = int(np.searchsorted(f_ct, tgt_t, side="right")) - 1
            if hi_h >= 0:
                pnl_pts_gross = (exit_cls[hi_h] - exec_px) if is_buy else (exec_px - exit_cls[hi_h])
                pnl_usd_net = (pnl_pts_gross / tick_size) * tick_val * plan["volume"] - plan["commission_usd"]
                out[f"ret_{hm}m_r_net"] = round(pnl_usd_net / plan["risk_net_est_usd"], 4)
                out[f"ret_{hm}m_pts"] = round(pnl_pts_gross, 5)
                if hm == 120:
                    mfe_pts = float(np.max(exit_fav[: hi_h + 1]) - exec_px) if is_buy else float(exec_px - np.min(exit_fav[: hi_h + 1]))
                    mae_pts = float(exec_px - np.min(exit_adv[: hi_h + 1])) if is_buy else float(np.max(exit_adv[: hi_h + 1]) - exec_px)
                    out["mfe_120m_r_net"] = round(max(0.0, mfe_pts) / net_sl_pts_equiv, 4)
                    out["mae_120m_r_net"] = round(max(0.0, mae_pts) / net_sl_pts_equiv, 4)
            else:
                out[f"ret_{hm}m_r_net"] = np.nan
                out[f"ret_{hm}m_pts"] = np.nan
                if hm == 120:
                    out["mfe_120m_r_net"] = np.nan
                    out["mae_120m_r_net"] = np.nan

        # 2) Carrera SL vs TP 4R neto en horizonte 24h (86400s)
        tp_px = plan["tp_price"]
        sl_hits = (exit_adv <= sl_px) if is_buy else (exit_adv >= sl_px)
        tp_hits = (exit_fav >= tp_px) if is_buy else (exit_fav <= tp_px)
        sl_idx = int(np.argmax(sl_hits)) if np.any(sl_hits) else -1
        tp_idx = int(np.argmax(tp_hits)) if np.any(tp_hits) else -1

        if tp_idx < 0 and sl_idx < 0:
            # Cierre temporal al último precio ejecutable a las 24h (sin castigar falsamente como SL=-1R)
            res = "TIME_CLOSE"
            exit_idx = len(f_ct) - 1
            exit_utc = int(f_ct[exit_idx])
            exit_px = float(exit_cls[exit_idx])
            pnl_pts = (exit_px - exec_px) if is_buy else (exec_px - exit_px)
            pnl_usd_net = (pnl_pts / tick_size) * tick_val * plan["volume"] - plan["commission_usd"]
            r_net = round(pnl_usd_net / plan["risk_net_est_usd"], 4)
            r_gross = round(pnl_usd_net / max(plan["risk_gross_usd"], 1e-9), 4)
            r_net_open_as_sl = -1.0
            ambig = False
        elif tp_idx >= 0 and (sl_idx < 0 or tp_idx < sl_idx):
            res = "TP"
            exit_utc = int(f_ct[tp_idx])
            exit_px = tp_px
            r_net = round(plan["net_tp_usd"] / plan["risk_net_est_usd"], 4)
            r_gross = round(plan["net_tp_usd"] / max(plan["risk_gross_usd"], 1e-9), 4)
            r_net_open_as_sl = r_net
            ambig = False
        elif sl_idx >= 0 and (tp_idx < 0 or sl_idx < tp_idx):
            res = "SL"
            exit_utc = int(f_ct[sl_idx])
            exit_px = sl_px
            r_net = -1.0
            r_gross = round(-(plan["risk_gross_usd"] + plan["commission_usd"]) / max(plan["risk_gross_usd"], 1e-9), 4)
            r_net_open_as_sl = -1.0
            ambig = False
        else:
            # Empate en la misma barra M1 -> conservador SL-first
            res = "AMBIGUOUS_SL_FIRST"
            exit_utc = int(f_ct[sl_idx])
            exit_px = sl_px
            r_net = -1.0
            r_gross = round(-(plan["risk_gross_usd"] + plan["commission_usd"]) / max(plan["risk_gross_usd"], 1e-9), 4)
            r_net_open_as_sl = -1.0
            ambig = True

        out["outcome_4r"] = res
        out["exit_utc"] = exit_utc
        out["exit_px"] = round(exit_px, 5)
        out["duration_sec"] = max(0, exit_utc - entry_utc)
        out["duration_min"] = round(out["duration_sec"] / 60.0, 2)
        out["r_net"] = r_net
        out["r_gross"] = r_gross
        out["r_net_open_as_sl"] = r_net_open_as_sl
        out["ambig_4r"] = ambig

        # 3) Sensibilidad al spread 1.5x y 2.0x específicamente a 4R
        for m_lbl, mult in (("1_5x", 1.5), ("2_0x", 2.0)):
            m_sp = f_sp * mult
            eff_sp0 = float(m_sp[0])
            eff_exec = round(snap_price((entry_bid + eff_sp0) if is_buy else entry_bid, tick_size, up=is_buy), 2)
            eff_sl = sl_px if is_buy else round(sl_px - spread_px + eff_sp0, 2)
            if (is_buy and entry_bid <= eff_sl) or ((not is_buy) and (entry_bid + eff_sp0) >= eff_sl) or abs(eff_exec - eff_sl) < min_stop_dist:
                out[f"r_net_sp_{m_lbl}"] = np.nan
                out[f"outcome_sp_{m_lbl}"] = "REJECTED_SPREAD_SL"
                continue
            p_m = _compute_4r_plan(
                is_buy=is_buy,
                exec_px=eff_exec,
                sl_px=eff_sl,
                spread_px=eff_sp0,
                tick_size=tick_size,
                tick_val=tick_val,
                comm_rt_per_lot=comm_rt_per_lot,
                volume_min=volume_min,
                volume_step=volume_step,
                volume_max=volume_max,
                risk_budget_usd=risk_budget_usd,
            )
            e_fav = f_hi if is_buy else (f_lo + m_sp)
            e_adv = f_lo if is_buy else (f_hi + m_sp)
            e_cls = f_cl if is_buy else (f_cl + m_sp)
            s_hits = (e_adv <= eff_sl) if is_buy else (e_adv >= eff_sl)
            t_hits = (e_fav >= p_m["tp_price"]) if is_buy else (e_fav <= p_m["tp_price"])
            si = int(np.argmax(s_hits)) if np.any(s_hits) else -1
            ti = int(np.argmax(t_hits)) if np.any(t_hits) else -1
            if ti < 0 and si < 0:
                c_px = float(e_cls[-1])
                pts_g = (c_px - eff_exec) if is_buy else (eff_exec - c_px)
                usd_n = (pts_g / tick_size) * tick_val * p_m["volume"] - p_m["commission_usd"]
                out[f"r_net_sp_{m_lbl}"] = round(usd_n / p_m["risk_net_est_usd"], 4)
                out[f"outcome_sp_{m_lbl}"] = "TIME_CLOSE"
            elif ti >= 0 and (si < 0 or ti < si):
                out[f"r_net_sp_{m_lbl}"] = round(p_m["net_tp_usd"] / p_m["risk_net_est_usd"], 4)
                out[f"outcome_sp_{m_lbl}"] = "TP"
            else:
                out[f"r_net_sp_{m_lbl}"] = -1.0
                out[f"outcome_sp_{m_lbl}"] = "SL" if (si >= 0 and (ti < 0 or si < ti)) else "AMBIGUOUS_SL_FIRST"

        rows.append(out)

    return pd.DataFrame(rows)


def evaluate_events_ticks(
    events: list[dict[str, Any]],
    ticks_df: pd.DataFrame,
    spec: dict[str, Any],
    comm_rt_per_lot: float,
    max_horizon_sec: int = 86_400,
    risk_budget_usd: float = 25.0,
) -> pd.DataFrame:
    """Evalúa eventos sobre Ticks Bid/Ask reales (Ago-Dic 2026) con entrada en primer tick >= signal_utc."""
    if not events or ticks_df.empty:
        return pd.DataFrame(events)

    t_msc = ticks_df["time_msc"].to_numpy(dtype="int64")
    t_bid = ticks_df["bid"].to_numpy(dtype="float64")
    t_ask = ticks_df["ask"].to_numpy(dtype="float64")
    n_t = len(t_msc)

    tick_size = float(spec["trade_tick_size"])
    tick_val = float(spec["trade_tick_value"])
    volume_min = float(spec.get("volume_min", 0.01))
    volume_step = float(spec.get("volume_step", 0.01))
    volume_max = float(spec.get("volume_max", 100.0))
    min_stop_dist = tick_size * 5.0

    rows: list[dict[str, Any]] = []
    for ev in events:
        sig_ms = int(ev["signal_utc"]) * 1000
        is_buy = ev["direction"] == "BUY"
        sl_px = float(ev["sl_price"])

        k0 = int(np.searchsorted(t_msc, sig_ms, side="left"))
        if k0 >= n_t:
            out = dict(ev)
            out["execution_mode"] = "TICKS_REAL"
            out["execution_status"] = "REJECTED_NO_FUTURE_TICK"
            out["data_incomplete"] = True
            rows.append(out)
            continue

        entry_ms = int(t_msc[k0])
        entry_delay_sec = round((entry_ms - sig_ms) / 1000.0, 3)
        bid0 = float(t_bid[k0])
        ask0 = float(t_ask[k0])
        real_sp = max(0.0, ask0 - bid0)
        exec_px = round(ask0 if is_buy else bid0, 2)

        pre_fill_breach = (is_buy and bid0 <= sl_px + 1e-12) or ((not is_buy) and ask0 >= sl_px - 1e-12)
        invalid_dist = abs(exec_px - sl_px) < min_stop_dist
        if pre_fill_breach or invalid_dist:
            out = dict(ev)
            out["execution_mode"] = "TICKS_REAL"
            out["entry_utc"] = int(entry_ms // 1000)
            out["entry_delay_sec"] = entry_delay_sec
            out["entry_bid"] = round(bid0, 5)
            out["entry_ask"] = round(ask0, 5)
            out["entry_exec_px"] = exec_px
            out["spread_px"] = round(real_sp, 5)
            out["execution_status"] = "REJECTED_PRE_FILL_SL_BREACH" if pre_fill_breach else "REJECTED_MIN_STOP_DIST"
            out["data_incomplete"] = bool(entry_delay_sec > 300.0)
            rows.append(out)
            continue

        plan = _compute_4r_plan(
            is_buy=is_buy,
            exec_px=exec_px,
            sl_px=sl_px,
            spread_px=real_sp,
            tick_size=tick_size,
            tick_val=tick_val,
            comm_rt_per_lot=comm_rt_per_lot,
            volume_min=volume_min,
            volume_step=volume_step,
            volume_max=volume_max,
            risk_budget_usd=risk_budget_usd,
        )

        horizon_end_ms = entry_ms + max_horizon_sec * 1000
        k1 = int(np.searchsorted(t_msc, horizon_end_ms, side="right"))
        if k1 <= k0 + 1:
            out = dict(ev)
            out["execution_mode"] = "TICKS_REAL"
            out["execution_status"] = "REJECTED_INSUFFICIENT_TICKS"
            out["data_incomplete"] = True
            rows.append(out)
            continue

        data_end_truncated = int(t_msc[k1 - 1]) < horizon_end_ms - 600_000
        f_ms = t_msc[k0 + 1 : k1]
        liq_arr = t_bid[k0 + 1 : k1] if is_buy else t_ask[k0 + 1 : k1]

        out = dict(ev)
        out["execution_mode"] = "TICKS_REAL"
        out["execution_status"] = "EXECUTED"
        out["entry_utc"] = int(entry_ms // 1000)
        out["entry_delay_sec"] = entry_delay_sec
        out["entry_bid"] = round(bid0, 5)
        out["entry_ask"] = round(ask0, 5)
        out["entry_exec_px"] = exec_px
        out["spread_px"] = round(real_sp, 5)
        out["data_incomplete"] = bool(entry_delay_sec > 300.0 or data_end_truncated)
        out["data_end_truncated"] = data_end_truncated
        out["max_bar_gap_sec_24h"] = int(np.max(np.diff(f_ms)) // 1000) if len(f_ms) > 1 else 0
        out.update(plan)

        net_sl_pts_equiv = plan["gross_risk_pts"] + (comm_rt_per_lot / tick_val) * tick_size
        for hm in HORIZONS_MIN:
            tgt_ms = entry_ms + hm * 60 * 1000
            hi_h = int(np.searchsorted(f_ms, tgt_ms, side="right")) - 1
            if hi_h >= 0:
                pnl_pts_g = (liq_arr[hi_h] - exec_px) if is_buy else (exec_px - liq_arr[hi_h])
                pnl_usd_n = (pnl_pts_g / tick_size) * tick_val * plan["volume"] - plan["commission_usd"]
                out[f"ret_{hm}m_r_net"] = round(pnl_usd_n / plan["risk_net_est_usd"], 4)
                out[f"ret_{hm}m_pts"] = round(pnl_pts_g, 5)
                if hm == 120:
                    mfe_pts = float(np.max(liq_arr[: hi_h + 1]) - exec_px) if is_buy else float(exec_px - np.min(liq_arr[: hi_h + 1]))
                    mae_pts = float(exec_px - np.min(liq_arr[: hi_h + 1])) if is_buy else float(np.max(liq_arr[: hi_h + 1]) - exec_px)
                    out["mfe_120m_r_net"] = round(max(0.0, mfe_pts) / net_sl_pts_equiv, 4)
                    out["mae_120m_r_net"] = round(max(0.0, mae_pts) / net_sl_pts_equiv, 4)
            else:
                out[f"ret_{hm}m_r_net"] = np.nan
                out[f"ret_{hm}m_pts"] = np.nan
                if hm == 120:
                    out["mfe_120m_r_net"] = np.nan
                    out["mae_120m_r_net"] = np.nan

        tp_px = plan["tp_price"]
        sl_h = (liq_arr <= sl_px) if is_buy else (liq_arr >= sl_px)
        tp_h = (liq_arr >= tp_px) if is_buy else (liq_arr <= tp_px)
        si = int(np.argmax(sl_h)) if np.any(sl_h) else -1
        ti = int(np.argmax(tp_h)) if np.any(tp_h) else -1

        # En ticks secuenciales estrictos no existe empate en el mismo índice si TP != SL
        if ti < 0 and si < 0:
            res = "TIME_CLOSE"
            exit_ms = int(f_ms[-1])
            exit_px = float(liq_arr[-1])
            pnl_pts = (exit_px - exec_px) if is_buy else (exec_px - exit_px)
            pnl_usd_n = (pnl_pts / tick_size) * tick_val * plan["volume"] - plan["commission_usd"]
            r_net = round(pnl_usd_n / plan["risk_net_est_usd"], 4)
            r_gross = round(pnl_usd_n / max(plan["risk_gross_usd"], 1e-9), 4)
            r_net_open_as_sl = -1.0
        elif ti >= 0 and (si < 0 or ti < si):
            res = "TP"
            exit_ms = int(f_ms[ti])
            exit_px = tp_px
            r_net = round(plan["net_tp_usd"] / plan["risk_net_est_usd"], 4)
            r_gross = round(plan["net_tp_usd"] / max(plan["risk_gross_usd"], 1e-9), 4)
            r_net_open_as_sl = r_net
        else:
            res = "SL"
            exit_ms = int(f_ms[si])
            exit_px = sl_px
            r_net = -1.0
            r_gross = round(-(plan["risk_gross_usd"] + plan["commission_usd"]) / max(plan["risk_gross_usd"], 1e-9), 4)
            r_net_open_as_sl = -1.0

        exit_utc = int(exit_ms // 1000)
        entry_u = int(entry_ms // 1000)
        out["outcome_4r"] = res
        out["exit_utc"] = exit_utc
        out["exit_px"] = round(exit_px, 5)
        out["duration_sec"] = max(0, exit_utc - entry_u)
        out["duration_min"] = round(out["duration_sec"] / 60.0, 2)
        out["r_net"] = r_net
        out["r_gross"] = r_gross
        out["r_net_open_as_sl"] = r_net_open_as_sl
        out["ambig_4r"] = False

        # Sensibilidad spread 1.5x / 2.0x sobre ticks desplazando ask respecto al bid real
        f_sp_arr = np.maximum(0.0, t_ask[k0 + 1 : k1] - t_bid[k0 + 1 : k1])
        for m_lbl, mult in (("1_5x", 1.5), ("2_0x", 2.0)):
            eff_sp0 = real_sp * mult
            eff_exec = round((bid0 + eff_sp0) if is_buy else bid0, 2)
            eff_sl = sl_px if is_buy else round(sl_px - real_sp + eff_sp0, 2)
            if (is_buy and bid0 <= eff_sl) or ((not is_buy) and (bid0 + eff_sp0) >= eff_sl) or abs(eff_exec - eff_sl) < min_stop_dist:
                out[f"r_net_sp_{m_lbl}"] = np.nan
                out[f"outcome_sp_{m_lbl}"] = "REJECTED_SPREAD_SL"
                continue
            p_m = _compute_4r_plan(
                is_buy=is_buy,
                exec_px=eff_exec,
                sl_px=eff_sl,
                spread_px=eff_sp0,
                tick_size=tick_size,
                tick_val=tick_val,
                comm_rt_per_lot=comm_rt_per_lot,
                volume_min=volume_min,
                volume_step=volume_step,
                volume_max=volume_max,
                risk_budget_usd=risk_budget_usd,
            )
            eff_liq = t_bid[k0 + 1 : k1] if is_buy else (t_bid[k0 + 1 : k1] + f_sp_arr * mult)
            s_h = (eff_liq <= eff_sl) if is_buy else (eff_liq >= eff_sl)
            t_h = (eff_liq >= p_m["tp_price"]) if is_buy else (eff_liq <= p_m["tp_price"])
            s2 = int(np.argmax(s_h)) if np.any(s_h) else -1
            t2 = int(np.argmax(t_h)) if np.any(t_h) else -1
            if t2 < 0 and s2 < 0:
                c_px = float(eff_liq[-1])
                pts_g = (c_px - eff_exec) if is_buy else (eff_exec - c_px)
                usd_n = (pts_g / tick_size) * tick_val * p_m["volume"] - p_m["commission_usd"]
                out[f"r_net_sp_{m_lbl}"] = round(usd_n / p_m["risk_net_est_usd"], 4)
                out[f"outcome_sp_{m_lbl}"] = "TIME_CLOSE"
            elif t2 >= 0 and (s2 < 0 or t2 < s2):
                out[f"r_net_sp_{m_lbl}"] = round(p_m["net_tp_usd"] / p_m["risk_net_est_usd"], 4)
                out[f"outcome_sp_{m_lbl}"] = "TP"
            else:
                out[f"r_net_sp_{m_lbl}"] = -1.0
                out[f"outcome_sp_{m_lbl}"] = "SL"

        rows.append(out)

    return pd.DataFrame(rows)
