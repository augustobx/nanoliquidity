"""Fases 3 y 4: Escáner causal de eventos (Rebote, Ruptura+Retest, Barrido+Reclaim, Ruptura Directa) y Noise Area Momentum."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from nanoliquidity.liquidity import detect_pivots, evaluate_causal_sweep
from nanoliquidity.models import Bar, LiquidityLevel, Side
from nanoliquidity.time_utils import TZ_LONDON, TZ_NY, UTC
from research.phase2_levels import ResearchLevel


def _classify_session_ny(ts_utc: int) -> str:
    dt_ny = datetime.fromtimestamp(ts_utc, tz=UTC).astimezone(TZ_NY)
    dt_ldn = datetime.fromtimestamp(ts_utc, tz=UTC).astimezone(TZ_LONDON)
    hhmm_ny = dt_ny.hour * 60 + dt_ny.minute
    hhmm_ldn = dt_ldn.hour * 60 + dt_ldn.minute
    if 9 * 60 + 30 <= hhmm_ny < 12 * 60:
        return "NY_AM"
    if 12 * 60 <= hhmm_ny < 16 * 60:
        return "NY_PM"
    if 8 * 60 <= hhmm_ldn < 12 * 60:
        return "LONDON"
    if dt_ny.hour >= 18 or dt_ny.hour < 2:
        return "ASIA"
    return "OFF_HOURS"


def build_causal_h1_bias_series(h1_bars: list[Bar]) -> tuple[np.ndarray, list[str]]:
    """Precomputa la serie temporal causal de sesgo H1 sin lookahead en O(N)."""
    if len(h1_bars) < 5:
        return np.zeros(0, dtype="int64"), []
    pivs = detect_pivots(h1_bars, left=2, right=2, as_of_utc=h1_bars[-1].close_time)
    times = np.array([b.close_time for b in h1_bars], dtype="int64")
    biases: list[str] = []
    sh_hist: list[Any] = []
    sl_hist: list[Any] = []
    pi = 0
    for b in h1_bars:
        t = b.close_time
        while pi < len(pivs) and pivs[pi].confirmed_at_utc <= t:
            if pivs[pi].kind == "HIGH":
                sh_hist.append(pivs[pi])
            else:
                sl_hist.append(pivs[pi])
            pi += 1
        if len(sh_hist) < 2 or len(sl_hist) < 2:
            biases.append("INDETERMINATE")
            continue
        hh = sh_hist[-1].price > sh_hist[-2].price
        hl = sl_hist[-1].price > sl_hist[-2].price
        lh = sh_hist[-1].price < sh_hist[-2].price
        ll = sl_hist[-1].price < sl_hist[-2].price
        if hh and hl:
            biases.append("BULLISH")
        elif lh and ll:
            biases.append("BEARISH")
        else:
            biases.append("SIDEWAYS")
    return times, biases


def build_causal_h1_vol_series(h1_bars: list[Bar]) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """Precomputa ATR(14)/precio y régimen de volatilidad causal usando terciles móviles de 720h (~30 días pasados)."""
    if not h1_bars:
        return np.zeros(0, dtype="int64"), np.zeros(0), []
    highs = np.array([b.high for b in h1_bars], dtype="float64")
    lows = np.array([b.low for b in h1_bars], dtype="float64")
    closes = np.array([b.close for b in h1_bars], dtype="float64")
    tr = np.maximum(highs[1:] - lows[1:], np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])))
    tr = np.insert(tr, 0, highs[0] - lows[0])
    s_atr = pd.Series(tr).rolling(14, min_periods=5).mean() / pd.Series(closes).replace(0, np.nan)
    q33 = s_atr.rolling(720, min_periods=48).quantile(0.33).shift(1)
    q67 = s_atr.rolling(720, min_periods=48).quantile(0.67).shift(1)
    times = np.array([b.close_time for b in h1_bars], dtype="int64")
    regimes: list[str] = []
    atr_vals = s_atr.to_numpy(dtype="float64")
    for i in range(len(h1_bars)):
        v = atr_vals[i]
        lo = q33.iloc[i]
        hi = q67.iloc[i]
        if not (np.isfinite(v) and np.isfinite(lo) and np.isfinite(hi)):
            regimes.append("UNKNOWN")
        elif v <= lo:
            regimes.append("LOW")
        elif v <= hi:
            regimes.append("MEDIUM")
        else:
            regimes.append("HIGH")
    return times, atr_vals, regimes


def build_noise_area_table(
    symbol: str,
    m1_df: pd.DataFrame,
    lookback_days: int = 14,
) -> dict[int, dict[str, Any]]:
    """Calcula la metodología Noise Area de Zarattini, Aziz y Barbon (2024) sin mirar el futuro.

    Metodología original (SPY RTH 09:30–16:00 NY):
    - sigma(t, HH:MM) = promedio móvil de los 14 días previos del movimiento absoluto desde apertura hasta HH:MM.
    - UpperBound = max(Open_t, Close_{t-1}) * (1 + sigma)
    - LowerBound = min(Open_t, Close_{t-1}) * (1 - sigma)
    Adaptación declarada por activo:
    - NAS100: RTH 09:30 NY open, referencia cierre RTH previo 16:00 NY.
    - XAUUSD: sesión principal US/London 08:00 NY open, referencia cierre previo 17:00 NY (adaptación 23h).
    """
    if m1_df.empty:
        return {}

    df = m1_df[["open_time", "close_time", "open", "high", "low", "close", "tick_volume"]].copy()
    dt_ny = pd.to_datetime(df["open_time"], unit="s", utc=True).dt.tz_convert(TZ_NY)
    df["date_ny"] = dt_ny.dt.date
    df["mod"] = dt_ny.dt.hour * 60 + dt_ny.dt.minute  # minute of day NY

    open_mod = 9 * 60 + 30 if symbol == "NAS100" else 8 * 60
    close_mod = 15 * 60 + 59 if symbol == "NAS100" else 16 * 60 + 59

    # Apertura exacta del día y cierre previo por fecha NY
    opens_df = df[df["mod"] == open_mod].groupby("date_ny")["open"].first()
    closes_df = df[df["mod"] <= close_mod].groupby("date_ny")["close"].last()
    prev_close_map = closes_df.shift(1).to_dict()
    day_open_map = opens_df.to_dict()

    # Subconjunto de minutos dentro de la ventana de sesión NY
    ses = df[(df["mod"] >= open_mod) & (df["mod"] <= close_mod)].copy()
    ses["day_open"] = ses["date_ny"].map(day_open_map)
    ses["prev_close"] = ses["date_ny"].map(prev_close_map)
    ses = ses.dropna(subset=["day_open", "close"])
    ses["abs_move"] = (ses["close"] / ses["day_open"] - 1.0).abs()

    # Matriz pivote [date_ny x minute_of_day] -> rolling 14 días previos estricto (.shift(1))
    piv_abs = ses.pivot(index="date_ny", columns="mod", values="abs_move").sort_index()
    sigma_mat = piv_abs.rolling(lookback_days, min_periods=5).mean().shift(1)
    sigma_stacked = sigma_mat.stack().rename("sigma")

    ses = ses.merge(sigma_stacked, on=["date_ny", "mod"], how="left")
    out: dict[int, dict[str, Any]] = {}
    for r in ses.itertuples(index=False):
        ct = int(r.close_time)
        sig = float(r.sigma) if np.isfinite(r.sigma) and r.sigma > 0 else np.nan
        op_px = float(r.day_open)
        pc_px = float(r.prev_close) if np.isfinite(r.prev_close) else op_px
        c_px = float(r.close)
        if np.isfinite(sig):
            up = max(op_px, pc_px) * (1.0 + sig)
            lo = min(op_px, pc_px) * (1.0 - sig)
            mid_ref = 0.5 * (max(op_px, pc_px) + min(op_px, pc_px))
            disp_z = (c_px - op_px) / max(op_px * sig, 1e-9)
            if c_px > up:
                reg = "ABOVE_UPPER"
            elif c_px < lo:
                reg = "BELOW_LOWER"
            else:
                reg = "INSIDE_NOISE"
            out[ct] = {
                "noise_upper": round(up, 4),
                "noise_lower": round(lo, 4),
                "noise_sigma": round(sig, 6),
                "noise_disp_z": round(float(disp_z), 3),
                "noise_regime": reg,
            }
    return out


def _snap_to_tick(px: float, tick_size: float) -> float:
    return round(round(px / tick_size) * tick_size, 6)


def scan_events_causal(
    symbol: str,
    m1_bars: list[Bar],
    m5_bars: list[Bar],
    h1_bars: list[Bar],
    levels: list[ResearchLevel],
    noise_map: dict[int, dict[str, Any]],
    tick_size: float,
    point: float,
    start_utc: int,
    end_utc: int,
    partition_name: str,
) -> list[dict[str, Any]]:
    """Escanea los 4 escenarios (A Rebote, B Breakout+Retest, C Sweep+Reclaim, D Breakout Directo) en [start_utc, end_utc] causalmente."""
    h1_times, h1_biases = build_causal_h1_bias_series(h1_bars)
    v_times, v_atr_vals, v_regimes = build_causal_h1_vol_series(h1_bars)

    # Indexar M5 por close_time para Scenario D (primera ruptura decidida en M5) y seguimiento causal
    m5_by_close = {b.close_time: idx for idx, b in enumerate(m5_bars)}
    levels_sorted = sorted(levels, key=lambda x: x.available_from_utc)
    lvl_ptr = 0
    active_lvls: list[ResearchLevel] = []

    # Estados de transición por nivel/escenario sin solapar eventos duplicados
    # Scenario A bounce tracking per level_id
    bounce_watch: dict[str, dict[str, Any]] = {}
    # Scenario B breakout+retest watchers
    bo_retest_watch: list[dict[str, Any]] = []
    # Scenario C sweep+reclaim watchers
    sweep_watch: dict[str, dict[str, Any]] = {}
    # Track D breakout already fired for a level_id+side to only capture FIRST decisive breakout
    d_fired: set[tuple[str, str]] = set()
    cooldown_last: dict[tuple[str, str, str], int] = {}

    events: list[dict[str, Any]] = []
    min_sl_pts = max(tick_size * 5.0, 0.25 if symbol == "XAUUSD" else 2.0)

    def _get_context(ts_u: int, px: float, lv: ResearchLevel) -> dict[str, Any]:
        hi = bisect_right(h1_times, ts_u) - 1 if len(h1_times) else -1
        h1_b = h1_biases[hi] if hi >= 0 else "INDETERMINATE"
        vi = bisect_right(v_times, ts_u) - 1 if len(v_times) else -1
        vol_r = v_regimes[vi] if vi >= 0 else "UNKNOWN"
        atr_pct = float(v_atr_vals[vi]) if vi >= 0 and np.isfinite(v_atr_vals[vi]) else 0.0
        nm = noise_map.get(ts_u) or {}
        age_h = round(max(0.0, (ts_u - lv.available_from_utc) / 3600.0), 2)
        if age_h < 4.0:
            age_bucket = "<4h"
        elif age_h < 24.0:
            age_bucket = "4-24h"
        elif age_h < 72.0:
            age_bucket = "24-72h"
        else:
            age_bucket = ">72h"

        pb = int(lv.prev_bounces)
        pb_bucket = "0" if pb == 0 else ("1" if pb == 1 else "2+")
        return {
            "h1_bias": h1_b,
            "vol_regime": vol_r,
            "h1_atr_pct": round(atr_pct, 6),
            "session": _classify_session_ny(ts_u),
            "noise_regime": nm.get("noise_regime", "OUTSIDE_RTH_OR_INIT"),
            "noise_disp_z": nm.get("noise_disp_z"),
            "noise_sigma": nm.get("noise_sigma"),
            "age_hours": age_h,
            "age_bucket": age_bucket,
            "prev_bounces": pb,
            "prev_bounces_bucket": pb_bucket,
            "prev_penetrations": int(lv.prev_penetrations),
            "sec_since_last_reaction": (ts_u - lv.last_reaction_utc) if lv.last_reaction_utc else None,
            "confluences_count": lv.confluences_count,
            "confluence_tags": ",".join(lv.confluence_tags),
        }

    def _emit_event(
        scenario: str,
        direction: str,
        bar: Bar,
        lv: ResearchLevel,
        entry_ref_bid: float,
        sl_px: float,
        extra: dict[str, Any] | None = None,
    ) -> None:
        ts_u = bar.close_time
        if ts_u < start_utc or ts_u > end_utc:
            return
        ck = (lv.level_id, scenario, direction)
        if ts_u - cooldown_last.get(ck, -10**9) < 1800:  # mínimo 30 min entre eventos sobre exactamente el mismo nivel/escenario/dir
            return
        sl_dist = abs(entry_ref_bid - sl_px)
        if sl_dist < min_sl_pts:
            return
        cooldown_last[ck] = ts_u
        spread_px = max(float(bar.spread) * point, tick_size * (10.0 if symbol == "XAUUSD" else 6.0))
        ctx = _get_context(ts_u, entry_ref_bid, lv)
        if ctx["h1_bias"] == "BULLISH":
            trend_align = "WITH_TREND" if direction == "BUY" else "COUNTER_TREND"
        elif ctx["h1_bias"] == "BEARISH":
            trend_align = "WITH_TREND" if direction == "SELL" else "COUNTER_TREND"
        else:
            trend_align = ctx["h1_bias"]

        noise_reg = ctx["noise_regime"]
        if (direction == "BUY" and noise_reg == "ABOVE_UPPER") or (direction == "SELL" and noise_reg == "BELOW_LOWER"):
            noise_align = "MOMENTUM_ALIGNED"
        elif (direction == "BUY" and noise_reg == "BELOW_LOWER") or (direction == "SELL" and noise_reg == "ABOVE_UPPER"):
            noise_align = "MOMENTUM_COUNTER"
        else:
            noise_align = noise_reg

        events.append(
            {
                "event_id": f"{partition_name}:{symbol}:{scenario}:{direction}:{ts_u}:{len(events)+1}",
                "partition": partition_name,
                "symbol": symbol,
                "scenario": scenario,
                "direction": direction,
                "entry_utc": ts_u,
                "entry_date_utc": datetime.fromtimestamp(ts_u, tz=UTC).strftime("%Y-%m-%d"),
                "entry_ym": datetime.fromtimestamp(ts_u, tz=UTC).strftime("%Y-%m"),
                "entry_ref_bid": round(entry_ref_bid, 5),
                "sl_price": round(sl_px, 5),
                "sl_dist_pts": round(sl_dist, 5),
                "ohlc_spread_px": round(spread_px, 5),
                "level_id": lv.level_id,
                "level_type": lv.level_type,
                "level_category": lv.category,
                "source_methodology": lv.source_methodology,
                "level_timeframe": lv.timeframe,
                "level_price": lv.price,
                "zone_width_pts": round(abs(lv.zone_high - lv.zone_low), 5),
                "trend_alignment": trend_align,
                "noise_alignment": noise_align,
                **ctx,
                **(extra or {}),
            }
        )

    # Recorrer velas M1 cronológicamente desde start_utc - 24h (warmup estados internos) hasta end_utc
    scan_from = start_utc - 24 * 3600
    prev_m1: Bar | None = None
    for idx1, b in enumerate(m1_bars):
        t_u = b.close_time
        if t_u < scan_from:
            prev_m1 = b
            continue
        if t_u > end_utc:
            break

        # Activar niveles ya disponibles causalmente y expirar vencidos
        while lvl_ptr < len(levels_sorted) and levels_sorted[lvl_ptr].available_from_utc <= t_u:
            active_lvls.append(levels_sorted[lvl_ptr])
            lvl_ptr += 1

        if len(active_lvls) > 180 or idx1 % 60 == 0:
            active_lvls = [
                lv
                for lv in active_lvls
                if (lv.expires_at_utc is None or lv.expires_at_utc > t_u) and lv.status == "ACTIVE"
            ]
            # Priorizar hasta 140 niveles más cercanos al precio para cobertura equitativa entre metodologías
            if len(active_lvls) > 140:
                active_lvls.sort(key=lambda x: abs(x.price - b.close))
                active_lvls = active_lvls[:140]

        # Filtrado rápido espacial estricto: solo niveles tocados por la barra M1 actual (o en seguimiento activo A)
        b_lo_pad = b.low - tick_size * 2.0
        b_hi_pad = b.high + tick_size * 2.0
        near_lvls = [
            lv
            for lv in active_lvls
            if lv.status == "ACTIVE" and ((lv.zone_high >= b_lo_pad and lv.zone_low <= b_hi_pad) or lv.level_id in bounce_watch)
        ]

        # 1) Escenario B: Evaluar Breakouts+Retests pendientes
        next_bo_w: list[dict[str, Any]] = []
        for bw in bo_retest_watch:
            if t_u > bw["deadline"]:
                continue
            lv = bw["lv"]
            d_dir = bw["dir"]
            if d_dir == "BUY":
                if b.close < lv.zone_low:
                    continue  # Invalida vuelta dentro del nivel
                if b.low <= lv.zone_high + tick_size * 2.0:
                    bw["touched"] = True
                    bw["ext"] = min(bw["ext"], b.low)
                if bw["touched"] and b.close > b.open and b.close > lv.zone_high:
                    _emit_event("B_BREAKOUT_RETEST", "BUY", b, lv, b.close, bw["ext"] - tick_size)
                    continue
            else:
                if b.close > lv.zone_high:
                    continue
                if b.high >= lv.zone_low - tick_size * 2.0:
                    bw["touched"] = True
                    bw["ext"] = max(bw["ext"], b.high)
                if bw["touched"] and b.close < b.open and b.close < lv.zone_low:
                    spread_est = max(float(b.spread) * point, tick_size * 2.0)
                    _emit_event("B_BREAKOUT_RETEST", "SELL", b, lv, b.close, bw["ext"] + spread_est + tick_size)
                    continue
            next_bo_w.append(bw)
        bo_retest_watch = next_bo_w

        # 2) Escenario C: Evaluar Barridos+Recuperación pendientes
        del_sw: list[str] = []
        for sid, sw in sweep_watch.items():
            lv = sw["lv"]
            d_dir = sw["dir"]
            if sw["stage"] == "WAIT_RECLAIM":
                if d_dir == "BUY":
                    sw["ext"] = min(sw["ext"], b.low)
                    if b.close > lv.zone_high:
                        sw["stage"] = "WAIT_CONF"
                        sw["rec_lvl"] = b.high
                        sw["deadline"] = t_u + 180
                    elif t_u >= sw["deadline"]:
                        del_sw.append(sid)
                else:
                    sw["ext"] = max(sw["ext"], b.high)
                    if b.close < lv.zone_low:
                        sw["stage"] = "WAIT_CONF"
                        sw["rec_lvl"] = b.low
                        sw["deadline"] = t_u + 180
                    elif t_u >= sw["deadline"]:
                        del_sw.append(sid)
            elif sw["stage"] == "WAIT_CONF":
                if (d_dir == "BUY" and b.low < sw["ext"]) or (d_dir == "SELL" and b.high > sw["ext"]):
                    del_sw.append(sid)
                elif d_dir == "BUY" and b.close > b.open and b.close > sw["rec_lvl"]:
                    _emit_event("C_SWEEP_RECLAIM", "BUY", b, lv, b.close, sw["ext"] - tick_size)
                    del_sw.append(sid)
                elif d_dir == "SELL" and b.close < b.open and b.close < sw["rec_lvl"]:
                    spread_est = max(float(b.spread) * point, tick_size * 2.0)
                    _emit_event("C_SWEEP_RECLAIM", "SELL", b, lv, b.close, sw["ext"] + spread_est + tick_size)
                    del_sw.append(sid)
                elif t_u >= sw["deadline"]:
                    del_sw.append(sid)
        for sid in del_sw:
            sweep_watch.pop(sid, None)

        # 3) Escenarios A (Rebote en S/R) y nuevos inicios C sobre niveles cercanos
        for lv in near_lvls:
            if lv.status != "ACTIVE":
                continue
            lid = lv.level_id
            # Escenario A: Rebote en soporte (LOW) o resistencia (HIGH)
            bw_a = bounce_watch.get(lid)
            if bw_a is None:
                # Entrar a zona desde lado válido respecto a la barra M1 anterior
                if prev_m1 is not None:
                    if lv.direction_side == "LOW" and prev_m1.close > lv.zone_high and b.low <= lv.zone_high:
                        if b.close > lv.zone_high:
                            # Rebote en la misma vela M1 sin penetración de cierre
                            _emit_event("A_BOUNCE_SR", "BUY", b, lv, b.close, min(b.low, lv.zone_low) - tick_size)
                            lv.prev_bounces += 1
                            lv.last_reaction_utc = t_u
                        elif b.low >= lv.zone_low:
                            bounce_watch[lid] = {"dir": "BUY", "ext": b.low, "deadline": t_u + 120}
                    elif lv.direction_side == "HIGH" and prev_m1.close < lv.zone_low and b.high >= lv.zone_low:
                        if b.close < lv.zone_low:
                            spread_est = max(float(b.spread) * point, tick_size * 2.0)
                            _emit_event("A_BOUNCE_SR", "SELL", b, lv, b.close, max(b.high, lv.zone_high) + spread_est + tick_size)
                            lv.prev_bounces += 1
                            lv.last_reaction_utc = t_u
                        elif b.high <= lv.zone_high:
                            bounce_watch[lid] = {"dir": "SELL", "ext": b.high, "deadline": t_u + 120}
            else:
                if t_u > bw_a["deadline"]:
                    bounce_watch.pop(lid, None)
                elif bw_a["dir"] == "BUY":
                    bw_a["ext"] = min(bw_a["ext"], b.low)
                    if b.close < lv.zone_low:
                        bounce_watch.pop(lid, None)
                    elif b.close > lv.zone_high:
                        _emit_event("A_BOUNCE_SR", "BUY", b, lv, b.close, bw_a["ext"] - tick_size)
                        lv.prev_bounces += 1
                        lv.last_reaction_utc = t_u
                        bounce_watch.pop(lid, None)
                else:
                    bw_a["ext"] = max(bw_a["ext"], b.high)
                    if b.close > lv.zone_high:
                        bounce_watch.pop(lid, None)
                    elif b.close < lv.zone_low:
                        spread_est = max(float(b.spread) * point, tick_size * 2.0)
                        _emit_event("A_BOUNCE_SR", "SELL", b, lv, b.close, bw_a["ext"] + spread_est + tick_size)
                        lv.prev_bounces += 1
                        lv.last_reaction_utc = t_u
                        bounce_watch.pop(lid, None)

            # Escenario C: Nuevo inicio causal de barrido M1 si no hay watcher activo en este nivel (idéntico a evaluate_causal_sweep sin instanciar shims)
            if lid not in sweep_watch and prev_m1 is not None and lv.available_from_utc <= b.open_time:
                if lv.direction_side == "LOW":
                    boundary = lv.zone_low
                    if b.low <= boundary - tick_size + 1e-12:
                        if prev_m1.low > boundary - tick_size + 1e-12 or prev_m1.close >= boundary - 1e-12:
                            if b.close > lv.zone_high:
                                sweep_watch[lid] = {"lv": lv, "dir": "BUY", "stage": "WAIT_CONF", "ext": b.low, "rec_lvl": b.high, "deadline": t_u + 180}
                            else:
                                sweep_watch[lid] = {"lv": lv, "dir": "BUY", "stage": "WAIT_RECLAIM", "ext": b.low, "deadline": t_u + 180}
                else:
                    boundary = lv.zone_high
                    if b.high >= boundary + tick_size - 1e-12:
                        if prev_m1.high < boundary + tick_size - 1e-12 or prev_m1.close <= boundary + 1e-12:
                            if b.close < lv.zone_low:
                                sweep_watch[lid] = {"lv": lv, "dir": "SELL", "stage": "WAIT_CONF", "ext": b.high, "rec_lvl": b.low, "deadline": t_u + 180}
                            else:
                                sweep_watch[lid] = {"lv": lv, "dir": "SELL", "stage": "WAIT_RECLAIM", "ext": b.high, "deadline": t_u + 180}

        # 4) Escenarios B y D al cierre de vela M5 (primera ruptura decidida más allá de la zona)
        idx5 = m5_by_close.get(t_u)
        if idx5 is not None and idx5 >= 1:
            b5 = m5_bars[idx5]
            prev5 = m5_bars[idx5 - 1]
            rng5 = b5.high - b5.low
            body5 = abs(b5.close - b5.open)
            decisive = rng5 > 0 and (body5 / rng5) >= 0.35
            for lv in active_lvls:
                if lv.status != "ACTIVE":
                    continue
                # Rompimiento alcista sobre resistencia (HIGH) o bajista sobre soporte (LOW)
                if lv.direction_side == "HIGH" and prev5.close <= lv.zone_high and b5.close > lv.zone_high:
                    lv.prev_penetrations += 1
                    lv.last_reaction_utc = t_u
                    if (lv.level_id, "BUY") not in d_fired:
                        d_fired.add((lv.level_id, "BUY"))
                        if decisive:
                            _emit_event("D_BREAKOUT_CONTINUATION", "BUY", b5, lv, b5.close, min(b5.low, lv.zone_low) - tick_size)
                        bo_retest_watch.append({"lv": lv, "dir": "BUY", "touched": False, "ext": b5.close, "deadline": t_u + 900})
                    if lv.category == "CHUNG_BELLOTTI":
                        lv.status = "PENETRATED"
                elif lv.direction_side == "LOW" and prev5.close >= lv.zone_low and b5.close < lv.zone_low:
                    lv.prev_penetrations += 1
                    lv.last_reaction_utc = t_u
                    if (lv.level_id, "SELL") not in d_fired:
                        d_fired.add((lv.level_id, "SELL"))
                        spread_est = max(float(b5.spread) * point, tick_size * 2.0)
                        if decisive:
                            _emit_event("D_BREAKOUT_CONTINUATION", "SELL", b5, lv, b5.close, max(b5.high, lv.zone_high) + spread_est + tick_size)
                        bo_retest_watch.append({"lv": lv, "dir": "SELL", "touched": False, "ext": b5.close, "deadline": t_u + 900})
                    if lv.category == "CHUNG_BELLOTTI":
                        lv.status = "PENETRATED"

        prev_m1 = b

    return events
