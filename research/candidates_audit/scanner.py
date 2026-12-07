"""Escáner causal corregido para Candidato A (Breakout H1 XAUUSD) y Candidato B (Breakout+Retest Daily PDH/PDL XAUUSD)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from nanoliquidity.models import Bar
from nanoliquidity.time_utils import UTC
from research.candidates_audit.causal_levels import CausalCandidateLevel


def scan_candidates_causal(
    symbol: str,
    m1_bars: list[Bar],
    m5_bars: list[Bar],
    cand_a_levels: list[CausalCandidateLevel],
    cand_b_levels: list[CausalCandidateLevel],
    tick_size: float,
    point: float,
    start_utc: int,
    end_utc: int,
    partition_name: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Escanea Candidato A y Candidato B sin lookahead intravela, respetando expiración estricta y conservando anomalías auditadas.

    Retorna:
      - cand_a_events: todos los eventos brutos Candidato A (`D_BREAKOUT_CONTINUATION` sobre `H1_STRUCTURE`)
      - cand_b_events: todos los eventos brutos Candidato B (`B_BREAKOUT_RETEST` sobre `DAILY PDH/PDL`)
      - defect_rejected: eventos que HABRÍAN disparado bajo los bugs antiguos (disponibilidad contemporánea o nivel expirado) para auditoría comparativa
    """
    m5_by_close = {b.close_time: idx for idx, b in enumerate(m5_bars)}

    # Unificamos el pool por candidato separado (sin mezcla con M15/CB/SESSION)
    a_sorted = sorted(cand_a_levels, key=lambda x: x.available_from_utc)
    b_sorted = sorted(cand_b_levels, key=lambda x: x.available_from_utc)

    d_fired_a: set[tuple[str, str]] = set()
    d_fired_b: set[tuple[str, str]] = set()
    bo_retest_watch: list[dict[str, Any]] = []

    cand_a_events: list[dict[str, Any]] = []
    cand_b_events: list[dict[str, Any]] = []
    defect_rejected: list[dict[str, Any]] = []

    min_sl_pts = max(tick_size * 5.0, 0.25 if symbol == "XAUUSD" else 2.0)
    scan_from = start_utc - 24 * 3600

    # Para velocidad O(N), mantenemos punteros para niveles cuya available_from_utc <= bar.close_time
    # y verificamos causalmente <= bar.open_time antes de aceptar cualquier señal.
    a_ptr = 0
    b_ptr = 0
    a_pool: list[CausalCandidateLevel] = []
    b_pool: list[CausalCandidateLevel] = []

    for b1 in m1_bars:
        t_u = b1.close_time
        if t_u < scan_from:
            continue
        if t_u > end_utc:
            break

        while a_ptr < len(a_sorted) and a_sorted[a_ptr].available_from_utc <= t_u:
            a_pool.append(a_sorted[a_ptr])
            a_ptr += 1
        while b_ptr < len(b_sorted) and b_sorted[b_ptr].available_from_utc <= t_u:
            b_pool.append(b_sorted[b_ptr])
            b_ptr += 1

        # 1) Actualizar watchers activos de retesteo Candidato B en cada barra M1
        next_bw: list[dict[str, Any]] = []
        for bw in bo_retest_watch:
            lv: CausalCandidateLevel = bw["lv"]
            d_dir: str = bw["dir"]

            # Expiración estricta tanto del watcher (15m = 900s) como del nivel DAILY subyacente en CADA barra M1
            setup_expired = t_u > bw["deadline"]
            level_expired = (lv.expires_at_utc is not None) and (t_u >= lv.expires_at_utc)
            if setup_expired or level_expired:
                if b1.low <= lv.zone_high + tick_size * 2.0 or bw["touched"]:
                    if start_utc <= t_u <= end_utc:
                        defect_rejected.append(
                            {
                                "partition": partition_name,
                                "candidate": "CAND_B",
                                "level_id": lv.level_id,
                                "signal_utc": t_u,
                                "reason": "SETUP_DEADLINE_EXPIRED" if setup_expired else "LEVEL_EXPIRED_AT_RETEST",
                                "level_expires_utc": lv.expires_at_utc,
                            }
                        )
                continue

            if d_dir == "BUY":
                if b1.close < lv.zone_low:
                    continue  # Invalida retesteo al perder zona inferior
                if b1.low <= lv.zone_high + tick_size * 2.0:
                    bw["touched"] = True
                    bw["touch_utc"] = bw["touch_utc"] or b1.close_time
                    bw["ext"] = min(bw["ext"], b1.low)
                if bw["touched"] and b1.close > b1.open and b1.close > lv.zone_high:
                    sl_px = bw["ext"] - tick_size
                    if start_utc <= t_u <= end_utc and abs(b1.close - sl_px) >= min_sl_pts:
                        cand_b_events.append(
                            {
                                "event_id": f"{partition_name}:{symbol}:CAND_B:BUY:{t_u}:{len(cand_b_events)+1}",
                                "partition": partition_name,
                                "candidate": "CAND_B",
                                "symbol": symbol,
                                "scenario": "B_BREAKOUT_RETEST",
                                "direction": "BUY",
                                "signal_utc": t_u,
                                "signal_date_utc": datetime.fromtimestamp(t_u, tz=UTC).strftime("%Y-%m-%d"),
                                "signal_ym": datetime.fromtimestamp(t_u, tz=UTC).strftime("%Y-%m"),
                                "signal_bar_close_bid": round(b1.close, 5),
                                "sl_price": round(sl_px, 5),
                                "level_id": lv.level_id,
                                "level_type": lv.level_type,
                                "level_category": lv.category,
                                "level_price": lv.price,
                                "zone_low": lv.zone_low,
                                "zone_high": lv.zone_high,
                                "zone_width_pts": round(lv.zone_high - lv.zone_low, 5),
                                "level_formed_utc": lv.formed_at_utc,
                                "level_retro_formed_utc": lv.retro_formed_at_utc,
                                "level_available_utc": lv.available_from_utc,
                                "level_computed_eval_utc": lv.computed_at_eval_utc,
                                "level_expires_utc": lv.expires_at_utc,
                                "level_age_hours": round((t_u - lv.available_from_utc) / 3600.0, 3),
                                "breakout_m5_open_utc": bw["bo_open_utc"],
                                "breakout_m5_close_utc": bw["bo_close_utc"],
                                "breakout_m5_open": bw["bo_open"],
                                "breakout_m5_high": bw["bo_high"],
                                "breakout_m5_low": bw["bo_low"],
                                "breakout_m5_close": bw["bo_close"],
                                "breakout_candle_coherent": bw["bo_coherent"],
                                "breakout_decisive_abs": bw["bo_decisive_abs"],
                                "retest_touch_utc": bw["touch_utc"],
                                "retest_confirm_utc": t_u,
                                "retest_m1_open": b1.open,
                                "retest_m1_high": b1.high,
                                "retest_m1_low": b1.low,
                                "retest_m1_close": b1.close,
                                "retest_extreme_px": round(bw["ext"], 5),
                                "candle_dir_coherent": True,  # M1 retest siempre requiere b1.close > b1.open
                            }
                        )
                    continue
            else:
                if b1.close > lv.zone_high:
                    continue
                if b1.high >= lv.zone_low - tick_size * 2.0:
                    bw["touched"] = True
                    bw["touch_utc"] = bw["touch_utc"] or b1.close_time
                    bw["ext"] = max(bw["ext"], b1.high)
                if bw["touched"] and b1.close < b1.open and b1.close < lv.zone_low:
                    spread_est = max(float(b1.spread) * point, tick_size * 2.0)
                    sl_px = bw["ext"] + spread_est + tick_size
                    if start_utc <= t_u <= end_utc and abs(b1.close - sl_px) >= min_sl_pts:
                        cand_b_events.append(
                            {
                                "event_id": f"{partition_name}:{symbol}:CAND_B:SELL:{t_u}:{len(cand_b_events)+1}",
                                "partition": partition_name,
                                "candidate": "CAND_B",
                                "symbol": symbol,
                                "scenario": "B_BREAKOUT_RETEST",
                                "direction": "SELL",
                                "signal_utc": t_u,
                                "signal_date_utc": datetime.fromtimestamp(t_u, tz=UTC).strftime("%Y-%m-%d"),
                                "signal_ym": datetime.fromtimestamp(t_u, tz=UTC).strftime("%Y-%m"),
                                "signal_bar_close_bid": round(b1.close, 5),
                                "sl_price": round(sl_px, 5),
                                "level_id": lv.level_id,
                                "level_type": lv.level_type,
                                "level_category": lv.category,
                                "level_price": lv.price,
                                "zone_low": lv.zone_low,
                                "zone_high": lv.zone_high,
                                "zone_width_pts": round(lv.zone_high - lv.zone_low, 5),
                                "level_formed_utc": lv.formed_at_utc,
                                "level_retro_formed_utc": lv.retro_formed_at_utc,
                                "level_available_utc": lv.available_from_utc,
                                "level_computed_eval_utc": lv.computed_at_eval_utc,
                                "level_expires_utc": lv.expires_at_utc,
                                "level_age_hours": round((t_u - lv.available_from_utc) / 3600.0, 3),
                                "breakout_m5_open_utc": bw["bo_open_utc"],
                                "breakout_m5_close_utc": bw["bo_close_utc"],
                                "breakout_m5_open": bw["bo_open"],
                                "breakout_m5_high": bw["bo_high"],
                                "breakout_m5_low": bw["bo_low"],
                                "breakout_m5_close": bw["bo_close"],
                                "breakout_candle_coherent": bw["bo_coherent"],
                                "breakout_decisive_abs": bw["bo_decisive_abs"],
                                "retest_touch_utc": bw["touch_utc"],
                                "retest_confirm_utc": t_u,
                                "retest_m1_open": b1.open,
                                "retest_m1_high": b1.high,
                                "retest_m1_low": b1.low,
                                "retest_m1_close": b1.close,
                                "retest_extreme_px": round(bw["ext"], 5),
                                "candle_dir_coherent": True,  # M1 retest siempre requiere b1.close < b1.open
                            }
                        )
                    continue
            next_bw.append(bw)
        bo_retest_watch = next_bw

        # 2) Evaluación M5 al cierre de barra M5
        idx5 = m5_by_close.get(t_u)
        if idx5 is not None and idx5 >= 1:
            b5 = m5_bars[idx5]
            prev5 = m5_bars[idx5 - 1]
            rng5 = b5.high - b5.low
            body5 = abs(b5.close - b5.open)
            decisive_abs = rng5 > 0 and (body5 / rng5) >= 0.35

            # --- Candidato A: H1_STRUCTURE ---
            next_a_pool: list[CausalCandidateLevel] = []
            for lv in a_pool:
                if lv.expires_at_utc is not None and b5.open_time >= lv.expires_at_utc:
                    continue  # Expirado antes de abrir b5
                next_a_pool.append(lv)

                cross_buy = lv.direction_side == "HIGH" and prev5.close <= lv.zone_high and b5.close > lv.zone_high
                cross_sell = lv.direction_side == "LOW" and prev5.close >= lv.zone_low and b5.close < lv.zone_low
                if not (cross_buy or cross_sell):
                    continue
                d_dir = "BUY" if cross_buy else "SELL"

                # Regla causal estricta: nivel ya disponible ANTES de abrir la vela M5 de cruce
                if lv.available_from_utc > b5.open_time:
                    if start_utc <= t_u <= end_utc and decisive_abs:
                        defect_rejected.append(
                            {
                                "partition": partition_name,
                                "candidate": "CAND_A",
                                "level_id": lv.level_id,
                                "signal_utc": t_u,
                                "reason": "CONTEMPORANEOUS_UNAVAILABLE_BEFORE_M5_OPEN",
                                "level_available_utc": lv.available_from_utc,
                                "m5_open_utc": b5.open_time,
                            }
                        )
                    continue

                # Regla de vigencia estricta hasta el cierre de confirmación
                if lv.expires_at_utc is not None and lv.expires_at_utc <= b5.close_time:
                    if start_utc <= t_u <= end_utc and decisive_abs:
                        defect_rejected.append(
                            {
                                "partition": partition_name,
                                "candidate": "CAND_A",
                                "level_id": lv.level_id,
                                "signal_utc": t_u,
                                "reason": "EXPIRED_BEFORE_M5_CLOSE",
                                "level_expires_utc": lv.expires_at_utc,
                                "m5_close_utc": b5.close_time,
                            }
                        )
                    continue

                if (lv.level_id, d_dir) in d_fired_a:
                    continue
                d_fired_a.add((lv.level_id, d_dir))
                if not decisive_abs:
                    continue

                coherent = (b5.close > b5.open) if d_dir == "BUY" else (b5.close < b5.open)
                spread_est = max(float(b5.spread) * point, tick_size * 2.0)
                sl_px = (min(b5.low, lv.zone_low) - tick_size) if d_dir == "BUY" else (max(b5.high, lv.zone_high) + spread_est + tick_size)

                if start_utc <= t_u <= end_utc and abs(b5.close - sl_px) >= min_sl_pts:
                    cand_a_events.append(
                        {
                            "event_id": f"{partition_name}:{symbol}:CAND_A:{d_dir}:{t_u}:{len(cand_a_events)+1}",
                            "partition": partition_name,
                            "candidate": "CAND_A",
                            "symbol": symbol,
                            "scenario": "D_BREAKOUT_CONTINUATION",
                            "direction": d_dir,
                            "signal_utc": t_u,
                            "signal_date_utc": datetime.fromtimestamp(t_u, tz=UTC).strftime("%Y-%m-%d"),
                            "signal_ym": datetime.fromtimestamp(t_u, tz=UTC).strftime("%Y-%m"),
                            "signal_bar_close_bid": round(b5.close, 5),
                            "sl_price": round(sl_px, 5),
                            "level_id": lv.level_id,
                            "level_type": lv.level_type,
                            "level_category": lv.category,
                            "level_price": lv.price,
                            "zone_low": lv.zone_low,
                            "zone_high": lv.zone_high,
                            "zone_width_pts": round(lv.zone_high - lv.zone_low, 5),
                            "level_formed_utc": lv.formed_at_utc,
                            "level_retro_formed_utc": lv.retro_formed_at_utc,
                            "level_available_utc": lv.available_from_utc,
                            "level_computed_eval_utc": lv.computed_at_eval_utc,
                            "level_expires_utc": lv.expires_at_utc,
                            "level_age_hours": round((t_u - lv.available_from_utc) / 3600.0, 3),
                            "breakout_m5_open_utc": b5.open_time,
                            "breakout_m5_close_utc": b5.close_time,
                            "breakout_m5_open": b5.open,
                            "breakout_m5_high": b5.high,
                            "breakout_m5_low": b5.low,
                            "breakout_m5_close": b5.close,
                            "breakout_body_ratio": round(body5 / rng5, 4),
                            "candle_dir_coherent": coherent,
                        }
                    )
            a_pool = next_a_pool

            # --- Candidato B: DAILY PDH/PDL ---
            next_b_pool: list[CausalCandidateLevel] = []
            for lv in b_pool:
                if lv.expires_at_utc is not None and b5.open_time >= lv.expires_at_utc:
                    continue
                next_b_pool.append(lv)

                cross_buy = lv.direction_side == "HIGH" and prev5.close <= lv.zone_high and b5.close > lv.zone_high
                cross_sell = lv.direction_side == "LOW" and prev5.close >= lv.zone_low and b5.close < lv.zone_low
                if not (cross_buy or cross_sell):
                    continue
                d_dir = "BUY" if cross_buy else "SELL"

                if lv.available_from_utc > b5.open_time:
                    if start_utc <= t_u <= end_utc:
                        defect_rejected.append(
                            {
                                "partition": partition_name,
                                "candidate": "CAND_B",
                                "level_id": lv.level_id,
                                "signal_utc": t_u,
                                "reason": "CONTEMPORANEOUS_OR_RETRO_PDH_UNAVAILABLE",
                                "level_available_utc": lv.available_from_utc,
                                "m5_open_utc": b5.open_time,
                            }
                        )
                    continue

                if lv.expires_at_utc is not None and lv.expires_at_utc <= b5.close_time:
                    if start_utc <= t_u <= end_utc:
                        defect_rejected.append(
                            {
                                "partition": partition_name,
                                "candidate": "CAND_B",
                                "level_id": lv.level_id,
                                "signal_utc": t_u,
                                "reason": "EXPIRED_DAILY_LEVEL_BEFORE_M5_CLOSE",
                                "level_expires_utc": lv.expires_at_utc,
                                "m5_close_utc": b5.close_time,
                            }
                        )
                    continue

                if (lv.level_id, d_dir) in d_fired_b:
                    continue
                d_fired_b.add((lv.level_id, d_dir))
                coherent_bo = (b5.close > b5.open) if d_dir == "BUY" else (b5.close < b5.open)
                bo_retest_watch.append(
                    {
                        "lv": lv,
                        "dir": d_dir,
                        "touched": False,
                        "touch_utc": None,
                        "ext": b5.close,
                        "deadline": t_u + 900,
                        "bo_open_utc": b5.open_time,
                        "bo_close_utc": b5.close_time,
                        "bo_open": b5.open,
                        "bo_high": b5.high,
                        "bo_low": b5.low,
                        "bo_close": b5.close,
                        "bo_coherent": coherent_bo,
                        "bo_decisive_abs": decisive_abs,
                    }
                )
            b_pool = next_b_pool

    return cand_a_events, cand_b_events, defect_rejected
