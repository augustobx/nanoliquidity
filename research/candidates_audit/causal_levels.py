"""Construcción estrictamente causal de niveles H1_STRUCTURE y DAILY (PDH/PDL) para XAUUSD."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from nanoliquidity.liquidity import compute_sessions_and_liquidity, detect_pivots
from nanoliquidity.models import Bar, LiquidityLevel
from nanoliquidity.time_utils import broker_operational_day


@dataclass
class CausalCandidateLevel:
    level_id: str
    symbol: str
    candidate: str  # CAND_A | CAND_B
    level_type: str  # H1_SWING_HIGH | H1_SWING_LOW | PDH | PDL
    category: str    # H1_STRUCTURE | DAILY
    direction_side: str  # HIGH | LOW
    price: float
    zone_low: float
    zone_high: float
    formed_at_utc: int
    available_from_utc: int          # Momento real en que la barra de confirmación o evaluación H4 lo hace utilizable
    retro_formed_at_utc: int         # Marca temporal original del día/barra origen (para auditoría de retroactividad)
    computed_at_eval_utc: int        # Timestamp exacto de la evaluación periódica H4 / cierre pivote
    expires_at_utc: int | None
    operational_date: str
    origin_session: str
    causal_note: str


def _m15_causal_tol_fn(m15_bars: list[Bar], tick_size: float):
    m15_highs = np.array([b.high for b in m15_bars], dtype=np.float64) if m15_bars else np.zeros(0)
    m15_lows = np.array([b.low for b in m15_bars], dtype=np.float64) if m15_bars else np.zeros(0)
    m15_times = np.array([b.close_time for b in m15_bars], dtype=np.int64) if m15_bars else np.zeros(0, dtype="int64")
    m15_ranges = pd.Series(m15_highs - m15_lows).rolling(20, min_periods=5).median().to_numpy() if len(m15_bars) else np.zeros(0)

    def _cur_tol(ts_u: int) -> float:
        if len(m15_times) == 0:
            return tick_size * 5.0
        idx = bisect_right(m15_times, ts_u) - 1
        if idx >= 0 and np.isfinite(m15_ranges[idx]) and m15_ranges[idx] > 0:
            return max(tick_size * 2.0, 0.15 * float(m15_ranges[idx]))
        return tick_size * 5.0

    return _cur_tol


def build_causal_h1_levels(
    symbol: str,
    h1_bars: list[Bar],
    m15_bars: list[Bar],
    tick_size: float,
    start_utc: int,
    end_utc: int,
    ttl_hours: int = 72,
) -> list[CausalCandidateLevel]:
    """Construye pivotes H1 (2+2) estrictamente causales: utilizables únicamente después de confirmed_at_utc."""
    if len(h1_bars) < 10:
        return []
    tol_fn = _m15_causal_tol_fn(m15_bars, tick_size)
    pivs = detect_pivots(h1_bars, left=2, right=2, as_of_utc=h1_bars[-1].close_time)
    out: list[CausalCandidateLevel] = []
    ttl_sec = ttl_hours * 3600
    for p in pivs:
        if p.confirmed_at_utc < start_utc - ttl_sec or p.confirmed_at_utc > end_utc:
            continue
        tol = tol_fn(p.confirmed_at_utc)
        lid = f"NL:{symbol}:H1_{p.kind}:{p.bar_open_time}"
        out.append(
            CausalCandidateLevel(
                level_id=lid,
                symbol=symbol,
                candidate="CAND_A",
                level_type=f"H1_SWING_{p.kind}",
                category="H1_STRUCTURE",
                direction_side=p.kind,
                price=round(p.price, 4),
                zone_low=round(p.price - tol, 4),
                zone_high=round(p.price + tol, 4),
                formed_at_utc=p.bar_open_time,
                available_from_utc=p.confirmed_at_utc,
                retro_formed_at_utc=p.bar_open_time,
                computed_at_eval_utc=p.confirmed_at_utc,
                expires_at_utc=p.confirmed_at_utc + ttl_sec,
                operational_date=broker_operational_day(p.confirmed_at_utc),
                origin_session="H1",
                causal_note="Pivot H1 (2+2) disponible estrictamente tras cierre de vela i+2.",
            )
        )
    return sorted(out, key=lambda x: x.available_from_utc)


def build_causal_daily_pdh_pdl_levels(
    symbol: str,
    m5_bars: list[Bar],
    m15_bars: list[Bar],
    h4_bars: list[Bar],
    tick_size: float,
    start_utc: int,
    end_utc: int,
    cal_holidays: set[date] | None = None,
) -> tuple[list[CausalCandidateLevel], list[dict[str, Any]]]:
    """Construye niveles PDH/PDL mediante evaluaciones periódicas H4 SIN disponibilidad retrospectiva ni persistencia infinita.

    Reglas causales corregidas:
    1) Solo en cada cierre H4 `ts`, `compute_sessions_and_liquidity` calcula el PDH/PDL de la última jornada operativa completa.
    2) Si `ts > lv.formed_at_utc`, la disponibilidad real `available_from_utc` es `ts` (cuando se calculó en H4), NO `formed_at_utc` retroactivo.
    3) Cada par PDH/PDL (`op_str`) expira causalmente en el instante `computed_at_eval_utc` en que el par de la jornada siguiente se vuelve disponible
       (o tras 48h hábiles / 96h calendario como tope si hubiese cierre largo), reflejando fielmente que V1.2 mantiene vigente solo el PDH/PDL activo actual.
    4) Devolvemos además `retro_audit_rows` documentando la diferencia entre `formed_at_utc` retroactivo y `computed_at_eval_utc`.
    """
    if not m5_bars or not h4_bars:
        return [], []

    tol_fn = _m15_causal_tol_fn(m15_bars, tick_size)
    m5_closed_t = np.array([b.close_time for b in m5_bars], dtype=np.int64)
    eval_times = sorted({int(b.close_time) for b in h4_bars if start_utc - 7 * 86400 <= b.close_time <= end_utc})
    existing_map: dict[str, LiquidityLevel] = {}

    first_seen: dict[str, CausalCandidateLevel] = {}
    retro_audit: list[dict[str, Any]] = []

    for ts in eval_times:
        i5 = bisect_right(m5_closed_t, ts)
        if i5 < 20:
            continue
        w5 = m5_bars[max(0, i5 - 650) : i5]
        _, comp_lvls = compute_sessions_and_liquidity(
            symbol,
            w5,
            ts,
            tick_size,
            consolidate_ticks=1,
            existing_levels=existing_map,
            m15_bars=None,
            calendar_holidays=cal_holidays,
        )
        for lv in comp_lvls:
            existing_map[lv.level_id] = lv
            if lv.category != "DAILY":
                continue
            if lv.level_id not in first_seen:
                # Disponibilidad real: nunca anterior al momento ts de la evaluación H4 que la descubrió
                eff_avail = max(int(lv.available_from_utc), int(ts))
                tol = tol_fn(eff_avail)
                delay_sec = eff_avail - int(lv.formed_at_utc)
                c_lv = CausalCandidateLevel(
                    level_id=lv.level_id,
                    symbol=symbol,
                    candidate="CAND_B",
                    level_type=lv.level_type,
                    category="DAILY",
                    direction_side=lv.direction_side,
                    price=round(lv.price, 4),
                    zone_low=round(lv.price - tol, 4),
                    zone_high=round(lv.price + tol, 4),
                    formed_at_utc=int(lv.formed_at_utc),
                    available_from_utc=eff_avail,
                    retro_formed_at_utc=int(lv.formed_at_utc),
                    computed_at_eval_utc=int(ts),
                    expires_at_utc=None,  # Se asigna al aparecer la siguiente jornada operativa completa
                    operational_date=lv.operational_date,
                    origin_session=lv.origin_session,
                    causal_note=(
                        f"Calculado en eval H4 ts={ts} (delay={delay_sec}s tras cierre día {lv.operational_date})."
                    ),
                )
                first_seen[lv.level_id] = c_lv
                retro_audit.append(
                    {
                        "level_id": lv.level_id,
                        "level_type": lv.level_type,
                        "operational_date": lv.operational_date,
                        "formed_at_utc": int(lv.formed_at_utc),
                        "computed_at_eval_utc": int(ts),
                        "retroactive_delay_sec": int(delay_sec),
                    }
                )

    # Fijar expiración causal cuando se calcula el siguiente PDH / PDL completo (y tope 96h)
    ordered = sorted(first_seen.values(), key=lambda x: (x.available_from_utc, x.level_type))
    for ltype in ("PDH", "PDL"):
        side_lvls = [x for x in ordered if x.level_type == ltype]
        for idx, cur in enumerate(side_lvls):
            if idx + 1 < len(side_lvls):
                nxt = side_lvls[idx + 1]
                cur.expires_at_utc = min(nxt.available_from_utc, cur.available_from_utc + 96 * 3600)
            else:
                # Última jornada observada: expira al cierre de su siguiente día operativo (+48h max / +96h fin de semana)
                cur.expires_at_utc = cur.available_from_utc + 48 * 3600

    return ordered, retro_audit
