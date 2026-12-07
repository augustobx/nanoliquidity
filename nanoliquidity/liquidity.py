"""Detección determinista de pivotes, estructura H1, sesiones, niveles M15, Equal Highs/Lows y ciclo de liquidez V1.2."""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from .models import (
    Bar,
    H1StructureSnapshot,
    LevelStatus,
    LiquidityLevel,
    Pivot,
    StructureBias,
)
from .time_utils import (
    TZ_LONDON,
    TZ_NY,
    TZ_TOKYO,
    UTC,
    broker_operational_day,
    expected_operational_day_window_utc,
    session_window_utc,
    us_known_early_close_ny,
    us_observed_holiday,
)


SESSION_DEFS = [
    ("ASIA", "09:00", "15:00", TZ_TOKYO),
    ("LONDRES", "08:00", "11:00", TZ_LONDON),
    ("NUEVA_YORK", "08:30", "11:30", TZ_NY),
]

SESSION_LEVEL_PREFIX = {
    "ASIA": "ASIA",
    "LONDRES": "LONDON",
    "NUEVA_YORK": "NY",
}


def advance_smc_liquidity_after_bar(
    levels: list[LiquidityLevel], bar: Bar, tick_size: float,
) -> None:
    """Update observed liquidity after the strategy has evaluated this closed M5 bar.

    A touch alone is not a sweep. A penetrating wick spends the liquidity;
    a close through the outer boundary consumes it. Never update a zone before
    its availability or revive a terminal state. This is not an ORB decision.
    """
    if bar.timeframe != "M5" or tick_size <= 0:
        return
    for lv in levels:
        if lv.symbol != bar.symbol or lv.available_from_utc > bar.open_time:
            continue
        if lv.status not in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED, LevelStatus.SWEPT):
            continue
        if lv.expires_at_utc is not None and bar.close_time >= lv.expires_at_utc:
            lv.status = LevelStatus.EXPIRED
            lv.expired_at_utc = lv.expires_at_utc
            continue
        lo, hi = lv.effective_zone()
        if lv.direction_side == "HIGH":
            touched = bar.high >= lo - 1e-12
            swept = bar.high >= hi + tick_size - 1e-12
            consumed = bar.close >= hi + tick_size - 1e-12
        elif lv.direction_side == "LOW":
            touched = bar.low <= hi + 1e-12
            swept = bar.low <= lo - tick_size + 1e-12
            consumed = bar.close <= lo - tick_size + 1e-12
        else:
            continue
        if consumed:
            lv.status = LevelStatus.CONSUMED
            lv.consumed_at_utc = lv.consumed_at_utc or bar.close_time
            lv.invalidation_reason = "CONSUMED_BY_M5_CLOSE"
        elif swept:
            lv.status = LevelStatus.SWEPT
            lv.swept_at_utc = lv.swept_at_utc or bar.close_time
        elif touched and lv.status == LevelStatus.AVAILABLE:
            lv.status = LevelStatus.TOUCHED
            lv.reached_at_utc = lv.reached_at_utc or bar.close_time


@dataclass
class SweepEvidence:
    is_cross: bool
    cross_kind: str  # NORMAL_CROSS | GAP_THROUGH | TOUCH_ONLY | ALREADY_BEYOND | NO_CROSS | INSUFFICIENT_DATA
    extreme: float
    reason: str


def evaluate_causal_sweep(
    level: LiquidityLevel,
    candle: Bar,
    prev_candle: Bar | None,
    tick_size: float,
) -> SweepEvidence:
    """Valida causalmente si una vela barre el límite exterior de un nivel o zona desde el lado válido previo."""
    if level.available_from_utc > candle.open_time:
        return SweepEvidence(False, "NO_CROSS", candle.close, "Nivel aún no disponible en esta vela")
    if level.expires_at_utc is not None and candle.close_time >= level.expires_at_utc:
        return SweepEvidence(False, "EXPIRED", candle.close, "Nivel expirado antes de confirmación en esta vela")
    if level.status in (LevelStatus.CONSUMED, LevelStatus.EXPIRED, LevelStatus.INVALIDATED):
        return SweepEvidence(False, "NO_CROSS", candle.close, f"Nivel no disponible ({level.status.value})")
    if prev_candle is None:
        return SweepEvidence(False, "INSUFFICIENT_DATA", candle.close, "Sin vela previa para verificar lado causal")

    zlo, zhi = level.effective_zone()
    if level.direction_side == "LOW":
        boundary = zlo  # Para Equal Lows / niveles LOW el barrido penetra el límite exterior inferior
        penetrated = candle.low <= boundary - tick_size + 1e-12
        touched_exact = candle.low <= max(zlo, zhi) + 1e-12
        prev_was_valid_side = prev_candle.low > boundary - tick_size + 1e-12 or prev_candle.close >= boundary - 1e-12
        if not penetrated:
            if touched_exact:
                return SweepEvidence(False, "TOUCH_ONLY", candle.low, "Toque de nivel/zona sin penetración mínima de 1 tick")
            return SweepEvidence(False, "NO_CROSS", candle.low, "El precio no alcanzó el nivel")
        if not prev_was_valid_side:
            return SweepEvidence(
                False,
                "ALREADY_BEYOND",
                candle.low,
                f"Precio ya estaba más allá de {boundary} en vela previa (low={prev_candle.low}, close={prev_candle.close})",
            )
        cross_kind = "GAP_THROUGH" if candle.open < boundary - tick_size + 1e-12 else "NORMAL_CROSS"
        return SweepEvidence(True, cross_kind, candle.low, f"Cruce causal {cross_kind} debajo de {boundary}")

    # HIGH: para Equal Highs / niveles HIGH el barrido penetra el límite exterior superior (zhi)
    boundary = zhi
    penetrated = candle.high >= boundary + tick_size - 1e-12
    touched_exact = candle.high >= min(zlo, zhi) - 1e-12
    prev_was_valid_side = prev_candle.high < boundary + tick_size - 1e-12 or prev_candle.close <= boundary + 1e-12
    if not penetrated:
        if touched_exact:
            return SweepEvidence(False, "TOUCH_ONLY", candle.high, "Toque de nivel/zona sin penetración mínima de 1 tick")
        return SweepEvidence(False, "NO_CROSS", candle.high, "El precio no alcanzó el nivel")
    if not prev_was_valid_side:
        return SweepEvidence(
            False,
            "ALREADY_BEYOND",
            candle.high,
            f"Precio ya estaba más allá de {boundary} en vela previa (high={prev_candle.high}, close={prev_candle.close})",
        )
    cross_kind = "GAP_THROUGH" if candle.open > boundary + tick_size - 1e-12 else "NORMAL_CROSS"
    return SweepEvidence(True, cross_kind, candle.high, f"Cruce causal {cross_kind} encima de {boundary}")


@dataclass
class SessionRangeInfo:
    session_id: str
    symbol: str
    session_name: str
    operational_date: str
    start_utc: int
    end_utc: int
    high: float | None
    low: float | None
    status: str  # FORMING | COMPLETE | INCOMPLETE_DATA | HOLIDAY_NO_SESSION | NO_DATA
    bar_count: int
    expected_bars: int
    integrity_ok: bool


def detect_pivots(
    bars: list[Bar],
    left: int = 2,
    right: int = 2,
    as_of_utc: int | None = None,
) -> list[Pivot]:
    """Identifica pivotes estructurales sin repintado usando velas cerradas (left=2, right=2)."""
    closed = [b for b in bars if as_of_utc is None or b.close_time <= as_of_utc]
    n = len(closed)
    if n < left + right + 1:
        return []

    pivots: list[Pivot] = []
    for i in range(left, n - right):
        center = closed[i]
        confirmed_at = closed[i + right].close_time
        if as_of_utc is not None and confirmed_at > as_of_utc:
            continue

        neighbors = closed[i - left : i] + closed[i + 1 : i + right + 1]
        if all(center.high > nb.high for nb in neighbors):
            pivots.append(
                Pivot(
                    symbol=center.symbol,
                    timeframe=center.timeframe,
                    kind="HIGH",
                    price=center.high,
                    bar_open_time=center.open_time,
                    bar_close_time=center.close_time,
                    confirmed_at_utc=confirmed_at,
                )
            )
        if all(center.low < nb.low for nb in neighbors):
            pivots.append(
                Pivot(
                    symbol=center.symbol,
                    timeframe=center.timeframe,
                    kind="LOW",
                    price=center.low,
                    bar_open_time=center.open_time,
                    bar_close_time=center.close_time,
                    confirmed_at_utc=confirmed_at,
                )
            )
    return sorted(pivots, key=lambda p: (p.confirmed_at_utc, p.bar_open_time, p.kind))


def classify_h1_structure(
    h1_bars: list[Bar],
    as_of_utc: int,
    left: int = 2,
    right: int = 2,
) -> H1StructureSnapshot:
    """Clasifica la estructura direccional H1 con los últimos dos swing highs y dos swing lows confirmados."""
    symbol = h1_bars[0].symbol if h1_bars else ""
    pivots = detect_pivots(h1_bars, left=left, right=right, as_of_utc=as_of_utc)
    sh = [p for p in pivots if p.kind == "HIGH" and p.confirmed_at_utc <= as_of_utc]
    sl = [p for p in pivots if p.kind == "LOW" and p.confirmed_at_utc <= as_of_utc]

    if len(sh) < 2 or len(sl) < 2:
        return H1StructureSnapshot(
            symbol=symbol,
            as_of_utc=as_of_utc,
            bias=StructureBias.INDETERMINATE,
            swing_highs=sh[-2:],
            swing_lows=sl[-2:],
            reason=f"Pivotes confirmados insuficientes (SH={len(sh)}, SL={len(sl)})",
        )

    last_sh = sh[-2:]
    last_sl = sl[-2:]
    hh = last_sh[1].price > last_sh[0].price
    hl = last_sl[1].price > last_sl[0].price
    lh = last_sh[1].price < last_sh[0].price
    ll = last_sl[1].price < last_sl[0].price

    if hh and hl:
        bias = StructureBias.BULLISH
        reason = f"Alcista: HH ({last_sh[0].price} -> {last_sh[1].price}) y HL ({last_sl[0].price} -> {last_sl[1].price})"
    elif lh and ll:
        bias = StructureBias.BEARISH
        reason = f"Bajista: LH ({last_sh[0].price} -> {last_sh[1].price}) y LL ({last_sl[0].price} -> {last_sl[1].price})"
    else:
        bias = StructureBias.SIDEWAYS
        reason = (
            f"Lateral/Mixta: SH ({last_sh[0].price} -> {last_sh[1].price}), "
            f"SL ({last_sl[0].price} -> {last_sl[1].price})"
        )

    return H1StructureSnapshot(
        symbol=symbol,
        as_of_utc=as_of_utc,
        bias=bias,
        swing_highs=last_sh,
        swing_lows=last_sl,
        reason=reason,
    )


def _restore_or_init_level(
    existing: dict[str, LiquidityLevel],
    *,
    level_id: str,
    symbol: str,
    level_type: str,
    direction_side: str,
    price: float,
    formed_at_utc: int,
    available_from_utc: int,
    origin_session: str,
    operational_date: str,
    category: str,
    liquidity_scope: str = "EXTERNAL",
    zone_low: float | None = None,
    zone_high: float | None = None,
    confirmed_at_utc: int | None = None,
    expires_at_utc: int | None = None,
    constituent_pivots: list[dict[str, Any]] | None = None,
) -> LiquidityLevel:
    prev = existing.get(level_id)
    if prev is not None:
        return LiquidityLevel(
            level_id=level_id,
            symbol=symbol,
            level_type=level_type,
            direction_side=direction_side,
            price=price,
            formed_at_utc=formed_at_utc,
            available_from_utc=available_from_utc,
            origin_session=origin_session,
            operational_date=operational_date,
            status=prev.status,
            reached_at_utc=prev.reached_at_utc,
            swept_at_utc=prev.swept_at_utc,
            consumed_at_utc=prev.consumed_at_utc,
            invalidated_at_utc=prev.invalidated_at_utc,
            expired_at_utc=prev.expired_at_utc,
            invalidation_reason=prev.invalidation_reason,
            merged_labels=list(prev.merged_labels) if prev.merged_labels else [level_type],
            associated_setups=list(prev.associated_setups),
            category=category,
            liquidity_scope=liquidity_scope,
            zone_low=zone_low if zone_low is not None else prev.zone_low,
            zone_high=zone_high if zone_high is not None else prev.zone_high,
            confirmed_at_utc=confirmed_at_utc or prev.confirmed_at_utc or formed_at_utc,
            expires_at_utc=expires_at_utc if expires_at_utc is not None else prev.expires_at_utc,
            constituent_pivots=list(constituent_pivots or prev.constituent_pivots or []),
            last_left_zone_at_utc=prev.last_left_zone_at_utc,
        )
    return LiquidityLevel(
        level_id=level_id,
        symbol=symbol,
        level_type=level_type,
        direction_side=direction_side,
        price=price,
        formed_at_utc=formed_at_utc,
        available_from_utc=available_from_utc,
        origin_session=origin_session,
        operational_date=operational_date,
        status=LevelStatus.AVAILABLE,
        merged_labels=[level_type],
        category=category,
        liquidity_scope=liquidity_scope,
        zone_low=zone_low if zone_low is not None else price,
        zone_high=zone_high if zone_high is not None else price,
        confirmed_at_utc=confirmed_at_utc or formed_at_utc,
        expires_at_utc=expires_at_utc,
        constituent_pivots=list(constituent_pivots or []),
    )


def compute_m15_structural_and_equal_levels(
    symbol: str,
    m15_bars: list[Bar],
    now_utc: int,
    tick_size: float,
    existing_levels: dict[str, LiquidityLevel] | None = None,
    ttl_hours: int = 24,
    eq_min_pivots: int = 2,
    eq_min_sep_bars: int = 3,
    eq_max_sep_bars: int = 48,
    eq_tol_pct: float = 0.05,
    eq_median_lookback: int = 20,
) -> list[LiquidityLevel]:
    """Construye niveles M15_SWING_* y agrupaciones M15_EQUAL_* sin lookahead ni reactivación de expirados."""
    closed_m15 = [b for b in sorted(m15_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
    if len(closed_m15) < 5:
        return []

    existing = existing_levels or {}
    ttl_sec = max(1, int(ttl_hours)) * 3600
    pivots = detect_pivots(closed_m15, left=2, right=2, as_of_utc=now_utc)
    if not pivots:
        return []

    open_to_idx = {b.open_time: i for i, b in enumerate(closed_m15)}
    out: list[LiquidityLevel] = []

    # 1) Pivotes estructurales individuales M15 vigentes (confirmados y dentro de TTL)
    active_pivots: list[Pivot] = []
    for p in pivots:
        exp_utc = p.confirmed_at_utc + ttl_sec
        if now_utc >= exp_utc:
            # Si existía en memoria, marcar EXPIRADO y jamás reactivarlo
            lid = f"{symbol}:M15_{'SH' if p.kind == 'HIGH' else 'SL'}:{p.bar_open_time}"
            if lid in existing and existing[lid].status not in (LevelStatus.CONSUMED, LevelStatus.INVALIDATED):
                existing[lid].status = LevelStatus.EXPIRED
                existing[lid].expired_at_utc = existing[lid].expired_at_utc or exp_utc
            continue

        # Descartar si el precio ya consumió el pivote M15 entre su barra origen y confirmación
        broken_before_confirm = any(
            (b.close > p.price + 1e-12 if p.kind == "HIGH" else b.close < p.price - 1e-12)
            for b in closed_m15
            if p.bar_open_time < b.open_time and b.close_time <= p.confirmed_at_utc
        )
        if broken_before_confirm:
            continue

        active_pivots.append(p)
        ltype = "M15_SWING_HIGH" if p.kind == "HIGH" else "M15_SWING_LOW"
        lid = f"{symbol}:M15_{'SH' if p.kind == 'HIGH' else 'SL'}:{p.bar_open_time}"
        op_date = broker_operational_day(p.confirmed_at_utc)
        lvl = _restore_or_init_level(
            existing,
            level_id=lid,
            symbol=symbol,
            level_type=ltype,
            direction_side=p.kind,
            price=p.price,
            formed_at_utc=p.bar_open_time,
            available_from_utc=p.confirmed_at_utc,
            origin_session=f"M15_ESTRUCTURA_{op_date}",
            operational_date=op_date,
            category="M15_STRUCTURE",
            liquidity_scope="INTERNAL",
            zone_low=p.price,
            zone_high=p.price,
            confirmed_at_utc=p.confirmed_at_utc,
            expires_at_utc=exp_utc,
            constituent_pivots=[{"price": p.price, "origin_utc": p.bar_open_time, "confirmed_utc": p.confirmed_at_utc}],
        )
        if now_utc >= exp_utc and lvl.status == LevelStatus.AVAILABLE:
            lvl.status = LevelStatus.EXPIRED
            lvl.expired_at_utc = exp_utc
        out.append(lvl)

    # 2) Agrupaciones Equal Highs / Equal Lows por lado con tolerancia causal de rango mediano M15
    for kind in ("HIGH", "LOW"):
        side_pivs = [p for p in pivots if p.kind == kind]
        n_sp = len(side_pivs)
        used_clusters: set[tuple[int, ...]] = set()
        for i in range(n_sp):
            p0 = side_pivs[i]
            idx0 = open_to_idx.get(p0.bar_open_time)
            if idx0 is None:
                continue
            cluster: list[Pivot] = [p0]
            for j in range(i + 1, n_sp):
                pj = side_pivs[j]
                idxj = open_to_idx.get(pj.bar_open_time)
                if idxj is None:
                    continue
                if idxj - idx0 > eq_max_sep_bars:
                    break
                last_idx = open_to_idx[cluster[-1].bar_open_time]
                if idxj - last_idx < eq_min_sep_bars:
                    continue
                # Tolerancia técnica causal medida estrictamente hasta pj.confirmed_at_utc (cero lookahead)
                ci_end = open_to_idx.get(pj.bar_open_time, idxj) + 3
                look_slice = closed_m15[max(0, ci_end - eq_median_lookback) : ci_end]
                rngs = [max(0.0, b.high - b.low) for b in look_slice if (b.high - b.low) > 0]
                med_rng = statistics.median(rngs) if rngs else 0.0
                tol = max(2.0 * tick_size, float(eq_tol_pct) * med_rng)

                cand_prices = [x.price for x in cluster] + [pj.price]
                if (max(cand_prices) - min(cand_prices)) <= tol + 1e-12:
                    cluster.append(pj)

            if len(cluster) >= max(2, int(eq_min_pivots)):
                sig = tuple(p.bar_open_time for p in cluster)
                if sig in used_clusters:
                    continue
                used_clusters.add(sig)
                conf_ts = max(p.confirmed_at_utc for p in cluster)
                exp_ts = conf_ts + ttl_sec
                if now_utc >= exp_ts:
                    continue
                zlo = round(min(p.price for p in cluster), 6)
                zhi = round(max(p.price for p in cluster), 6)
                ref_px = zhi if kind == "HIGH" else zlo
                ltype = "M15_EQUAL_HIGHS" if kind == "HIGH" else "M15_EQUAL_LOWS"
                lid = f"{symbol}:{'EQH' if kind == 'HIGH' else 'EQL'}:{cluster[0].bar_open_time}_{cluster[-1].bar_open_time}"
                op_date = broker_operational_day(conf_ts)
                piv_meta = [{"price": p.price, "origin_utc": p.bar_open_time, "confirmed_utc": p.confirmed_at_utc} for p in cluster]
                lvl = _restore_or_init_level(
                    existing,
                    level_id=lid,
                    symbol=symbol,
                    level_type=ltype,
                    direction_side=kind,
                    price=ref_px,
                    formed_at_utc=cluster[0].bar_open_time,
                    available_from_utc=conf_ts,
                    origin_session=f"M15_EQ_{op_date}",
                    operational_date=op_date,
                    category="M15_EQUAL_LEVELS",
                    zone_low=zlo,
                    zone_high=zhi,
                    confirmed_at_utc=conf_ts,
                    expires_at_utc=exp_ts,
                    constituent_pivots=piv_meta,
                )
                out.append(lvl)

    return out


def compute_htf_swing_levels(
    symbol: str,
    bars: list[Bar],
    timeframe: str,
    now_utc: int,
    existing_levels: dict[str, LiquidityLevel] | None = None,
    ttl_hours: int = 72,
) -> list[LiquidityLevel]:
    """Calcula pivotes externos H1 o H4 causales (2+2) con disponibilidad post-confirmación y expiración."""
    closed = [b for b in sorted(bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
    if len(closed) < 6:
        return []
    existing = existing_levels or {}
    ttl_sec = ttl_hours * 3600
    pivs = detect_pivots(closed, left=2, right=2, as_of_utc=now_utc)
    out: list[LiquidityLevel] = []
    for p in pivs:
        exp_utc = p.confirmed_at_utc + ttl_sec
        if now_utc - exp_utc > 24 * 3600:
            continue
        # Verificar si ya fue roto al cierre antes de confirmarse o expiró antes de ahora
        broken_before_confirm = any(
            (b.close > p.price + 1e-12 if p.kind == "HIGH" else b.close < p.price - 1e-12)
            for b in closed
            if p.bar_open_time < b.open_time and b.close_time <= p.confirmed_at_utc
        )
        if broken_before_confirm:
            continue
        ltype = f"{timeframe}_SWING_{p.kind}"
        lid = f"{symbol}:{timeframe}_{'SH' if p.kind == 'HIGH' else 'SL'}:{p.bar_open_time}"
        op_date = broker_operational_day(p.confirmed_at_utc)
        lvl = _restore_or_init_level(
            existing,
            level_id=lid,
            symbol=symbol,
            level_type=ltype,
            direction_side=p.kind,
            price=p.price,
            formed_at_utc=p.bar_open_time,
            available_from_utc=p.confirmed_at_utc,
            origin_session=f"{timeframe}_ESTRUCTURA_{op_date}",
            operational_date=op_date,
            category=f"{timeframe}_STRUCTURE",
            liquidity_scope="EXTERNAL",
            zone_low=p.price,
            zone_high=p.price,
            confirmed_at_utc=p.confirmed_at_utc,
            expires_at_utc=exp_utc,
            constituent_pivots=[{"price": p.price, "origin_utc": p.bar_open_time, "confirmed_utc": p.confirmed_at_utc}],
        )
        if now_utc >= exp_utc and lvl.status == LevelStatus.AVAILABLE:
            lvl.status = LevelStatus.EXPIRED
            lvl.expired_at_utc = exp_utc
        out.append(lvl)
    return out


def compute_sessions_and_liquidity(
    symbol: str,
    m5_bars: list[Bar],
    now_utc: int,
    tick_size: float,
    consolidate_ticks: int = 1,
    existing_levels: dict[str, LiquidityLevel] | None = None,
    m15_bars: list[Bar] | None = None,
    calendar_holidays: set[date] | None = None,
    cfg: dict[str, Any] | None = None,
    h1_bars: list[Bar] | None = None,
    h4_bars: list[Bar] | None = None,
) -> tuple[list[SessionRangeInfo], list[LiquidityLevel]]:
    """Calcula sesiones con integridad verificada (>=95%), PDH/PDL completos, swings M15 y Equal Highs/Lows."""
    closed_m5 = [b for b in sorted(m5_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
    if not closed_m5:
        return [], []

    existing = existing_levels or {}
    sessions: list[SessionRangeInfo] = []
    raw_levels: list[LiquidityLevel] = []

    # 1) PDH / PDL únicamente sobre la última jornada operativa verificablemente COMPLETA del broker
    by_op_day: dict[str, list[Bar]] = defaultdict(list)
    for b in closed_m5:
        by_op_day[broker_operational_day(b.open_time)].append(b)

    current_op_day = broker_operational_day(now_utc)
    cur_op_dt = date.fromisoformat(current_op_day)
    prior_days = sorted(d for d in by_op_day.keys() if d < current_op_day)
    active_daily_op_str = ""
    for op_str in reversed(prior_days):
        day_bars = by_op_day[op_str]
        op_dt = date.fromisoformat(op_str)
        # Impedir reutilizar jornadas antiguas (>4 días calendario) como PDH/PDL del día anterior
        if (cur_op_dt - op_dt).days > 4:
            break
        is_hol, _o_u, _c_u, exp_m5, _rsn = expected_operational_day_window_utc(symbol, op_dt, calendar_holidays)
        if is_hol or exp_m5 <= 0:
            continue
        # Exigir cobertura real >= 80% de la jornada programada
        min_req_m5 = max(36, int(round(0.80 * exp_m5)))
        if len(day_bars) < min_req_m5:
            continue

        pdh = max(b.high for b in day_bars)
        pdl = min(b.low for b in day_bars)
        formed_at = day_bars[-1].close_time
        exp_daily = formed_at + 96 * 3600
        active_daily_op_str = op_str
        for ltype, dside, price in (("PDH", "HIGH", pdh), ("PDL", "LOW", pdl)):
            lid = f"{symbol}:{ltype}:{op_str}"
            lvl_daily = _restore_or_init_level(
                existing,
                level_id=lid,
                symbol=symbol,
                level_type=ltype,
                direction_side=dside,
                price=price,
                formed_at_utc=formed_at,
                available_from_utc=formed_at,
                origin_session=f"DIA_PREVIO_{op_str}",
                operational_date=op_str,
                category="DAILY",
                liquidity_scope="EXTERNAL",
                expires_at_utc=exp_daily,
            )
            if now_utc >= exp_daily and lvl_daily.status == LevelStatus.AVAILABLE:
                lvl_daily.status = LevelStatus.EXPIRED
                lvl_daily.expired_at_utc = exp_daily
            raw_levels.append(lvl_daily)
        break
    # Caducar explícitamente cualquier PDH/PDL previo desplazado o vencido en el diccionario persistido
    for old_lv in existing.values():
        if old_lv.symbol == symbol and old_lv.category == "DAILY" and old_lv.status == LevelStatus.AVAILABLE:
            if (active_daily_op_str and old_lv.operational_date < active_daily_op_str) or (
                old_lv.expires_at_utc is not None and now_utc >= old_lv.expires_at_utc
            ):
                old_lv.status = LevelStatus.EXPIRED
                old_lv.expired_at_utc = old_lv.expired_at_utc or now_utc

    # 2) Sesiones estratégicas (Asia, Londres, Nueva York) con cobertura >= 95% de barras esperadas
    now_dt_utc = datetime.fromtimestamp(now_utc, tz=UTC)
    candidate_days: list[date] = [now_dt_utc.astimezone(TZ_NY).date() - timedelta(days=offset) for offset in range(4, -1, -1)]

    latest_valid_by_session: dict[str, tuple[SessionRangeInfo, list[LiquidityLevel]]] = {}
    latest_forming_by_session: dict[str, SessionRangeInfo] = {}
    for s_name, s_start, s_end, s_tz in SESSION_DEFS:
        prefix = SESSION_LEVEL_PREFIX[s_name]
        for day_obj in candidate_days:
            start_utc, end_utc = session_window_utc(day_obj, s_start, s_end, s_tz)
            if start_utc > now_utc:
                continue

            obs_hol = us_observed_holiday(day_obj)
            is_hol_day = (obs_hol is not None and obs_hol != "FIN_DE_SEMANA") or bool(calendar_holidays and day_obj in calendar_holidays)
            eff_end = end_utc
            early_map = us_known_early_close_ny(day_obj)
            if early_map and symbol in early_map and s_name == "NUEVA_YORK":
                eh, em = (int(x) for x in early_map[symbol].split(":"))
                ec_u = int(datetime.combine(day_obj, datetime.strptime(f"{eh:02d}:{em:02d}", "%H:%M").time(), tzinfo=TZ_NY).astimezone(UTC).timestamp())
                eff_end = min(end_utc, ec_u)

            in_win = [b for b in closed_m5 if start_utc <= b.open_time < eff_end]
            expected_bars = max(1, (eff_end - start_utc) // 300)
            sid = f"{symbol}:{s_name}:{day_obj.isoformat()}"

            if not in_win:
                if is_hol_day and now_utc >= eff_end:
                    latest_forming_by_session[s_name] = SessionRangeInfo(
                        sid, symbol, s_name, day_obj.isoformat(), start_utc, eff_end, None, None, "HOLIDAY_NO_SESSION", 0, expected_bars, False
                    )
                continue

            high = max(b.high for b in in_win)
            low = min(b.low for b in in_win)
            complete = now_utc >= eff_end
            if complete:
                if is_hol_day and len(in_win) < int(round(0.95 * expected_bars)):
                    latest_forming_by_session[s_name] = SessionRangeInfo(
                        sid, symbol, s_name, day_obj.isoformat(), start_utc, eff_end, high, low, "HOLIDAY_NO_SESSION", len(in_win), expected_bars, False
                    )
                    continue
                # Regla estricta V1.2: >= 95% de las velas esperadas en la ventana (rechaza el 60% histórico)
                min_req_s = max(1, int(round(0.95 * expected_bars)))
                integrity_ok = len(in_win) >= min_req_s
                status = "COMPLETE" if integrity_ok else "INCOMPLETE_DATA"
                s_info = SessionRangeInfo(
                    session_id=sid,
                    symbol=symbol,
                    session_name=s_name,
                    operational_date=day_obj.isoformat(),
                    start_utc=start_utc,
                    end_utc=eff_end,
                    high=high,
                    low=low,
                    status=status,
                    bar_count=len(in_win),
                    expected_bars=expected_bars,
                    integrity_ok=integrity_ok,
                )
                if integrity_ok:
                    lvls = [
                        _restore_or_init_level(
                            existing,
                            level_id=f"{symbol}:{prefix}_{suf}:{day_obj.isoformat()}",
                            symbol=symbol,
                            level_type=f"{prefix}_{suf}",
                            direction_side=dside,
                            price=price,
                            formed_at_utc=eff_end,
                            available_from_utc=eff_end,
                            origin_session=f"{s_name}_{day_obj.isoformat()}",
                            operational_date=day_obj.isoformat(),
                            category="SESSION",
                        )
                        for suf, dside, price in (("HIGH", "HIGH", high), ("LOW", "LOW", low))
                    ]
                    latest_valid_by_session[s_name] = (s_info, lvls)
                else:
                    # Publicar sesión incompleta para transparencia, SIN generar niveles disponibles!
                    latest_forming_by_session[s_name] = s_info
            else:
                latest_forming_by_session[s_name] = SessionRangeInfo(
                    sid, symbol, s_name, day_obj.isoformat(), start_utc, eff_end, high, low, "FORMING", len(in_win), expected_bars, True
                )

    for s_name, (s_info, lvls) in latest_valid_by_session.items():
        sessions.append(s_info)
        raw_levels.extend(lvls)
    for s_name, f_info in latest_forming_by_session.items():
        if not any(s.session_id == f_info.session_id for s in sessions):
            sessions.append(f_info)

    # 3) Niveles específicos NAS100 (sesión RTH previa y overnight con cobertura verificada)
    if symbol == "NAS100":
        today_ny = now_dt_utc.astimezone(TZ_NY).date()
        today_rth_start, _ = session_window_utc(today_ny, "09:30", "16:00", TZ_NY)
        for prev_d in [today_ny - timedelta(days=k) for k in range(1, 6)]:
            rth_s, rth_e = session_window_utc(prev_d, "09:30", "16:00", TZ_NY)
            early_prev = us_known_early_close_ny(prev_d)
            if early_prev and "NAS100" in early_prev:
                eh, em = (int(x) for x in early_prev["NAS100"].split(":"))
                rth_e = min(rth_e, int(datetime.combine(prev_d, datetime.strptime(f"{eh:02d}:{em:02d}", "%H:%M").time(), tzinfo=TZ_NY).astimezone(UTC).timestamp()))
            if rth_e > now_utc:
                continue
            rth_exp = max(1, (rth_e - rth_s) // 300)
            rth_bars = [b for b in closed_m5 if rth_s <= b.open_time < rth_e]
            if len(rth_bars) >= int(round(0.85 * rth_exp)):
                rth_hi = max(b.high for b in rth_bars)
                rth_lo = min(b.low for b in rth_bars)
                for ltype, dside, price in (("PREV_RTH_HIGH", "HIGH", rth_hi), ("PREV_RTH_LOW", "LOW", rth_lo)):
                    raw_levels.append(
                        _restore_or_init_level(
                            existing,
                            level_id=f"{symbol}:{ltype}:{prev_d.isoformat()}",
                            symbol=symbol,
                            level_type=ltype,
                            direction_side=dside,
                            price=price,
                            formed_at_utc=rth_e,
                            available_from_utc=rth_e,
                            origin_session=f"RTH_PREVIA_{prev_d.isoformat()}",
                            operational_date=prev_d.isoformat(),
                            category="SESSION",
                        )
                    )
                if now_utc >= today_rth_start:
                    on_bars = [b for b in closed_m5 if rth_e <= b.open_time < today_rth_start]
                    if len(on_bars) >= 36:
                        on_hi = max(b.high for b in on_bars)
                        on_lo = min(b.low for b in on_bars)
                        for ltype, dside, price in (("OVERNIGHT_HIGH", "HIGH", on_hi), ("OVERNIGHT_LOW", "LOW", on_lo)):
                            raw_levels.append(
                                _restore_or_init_level(
                                    existing,
                                    level_id=f"{symbol}:{ltype}:{today_ny.isoformat()}",
                                    symbol=symbol,
                                    level_type=ltype,
                                    direction_side=dside,
                                    price=price,
                                    formed_at_utc=today_rth_start,
                                    available_from_utc=today_rth_start,
                                    origin_session=f"OVERNIGHT_{today_ny.isoformat()}",
                                    operational_date=today_ny.isoformat(),
                                    category="SESSION",
                                )
                            )
                break

    # 4) Niveles estructurales M15 y Equal Highs/Lows (para oro y análisis multi-nivel)
    if m15_bars:
        sl_cfg = (cfg or {}).get("strategy_liquidity") or {}
        m15_lvls = compute_m15_structural_and_equal_levels(
            symbol=symbol,
            m15_bars=m15_bars,
            now_utc=now_utc,
            tick_size=tick_size,
            existing_levels=existing,
            ttl_hours=int(sl_cfg.get("m15_level_ttl_hours", 24)),
            eq_min_pivots=int(sl_cfg.get("eq_min_pivots", 2)),
            eq_min_sep_bars=int(sl_cfg.get("eq_min_bar_separation", 3)),
            eq_max_sep_bars=int(sl_cfg.get("eq_max_bar_separation", 48)),
            eq_tol_pct=float(sl_cfg.get("eq_tolerance_range_pct", 0.05)),
            eq_median_lookback=int(sl_cfg.get("eq_median_lookback_bars", 20)),
        )
        raw_levels.extend(m15_lvls)

    # 5) Pivotes externos H1 y H4 para modelos SMC / ICT (disponibles tras confirmación 2+2)
    if h1_bars:
        raw_levels.extend(compute_htf_swing_levels(symbol, h1_bars, "H1", now_utc, existing, ttl_hours=72))
    if h4_bars:
        raw_levels.extend(compute_htf_swing_levels(symbol, h4_bars, "H4", now_utc, existing, ttl_hours=168))

    consolidated = consolidate_levels_within_ticks(raw_levels, tick_size=tick_size, max_ticks=consolidate_ticks)
    sessions.sort(key=lambda s: s.start_utc)
    return sessions, consolidated


def consolidate_levels_within_ticks(
    levels: list[LiquidityLevel],
    tick_size: float,
    max_ticks: int = 1,
) -> list[LiquidityLevel]:
    """Consolida niveles coincidentes del mismo lado conservando etiquetas, zonas y la categoría principal."""
    if not levels:
        return []
    tol = max_ticks * tick_size + 1e-12
    cat_rank = {"H4_STRUCTURE": 6, "DAILY": 5, "H1_STRUCTURE": 4, "SESSION": 3, "M15_EQUAL_LEVELS": 2, "M15_STRUCTURE": 1}
    status_priority = {
        LevelStatus.INVALIDATED: 5,
        LevelStatus.CONSUMED: 4,
        LevelStatus.EXPIRED: 3,
        LevelStatus.SWEPT: 2,
        LevelStatus.TOUCHED: 1,
        LevelStatus.REACHED: 1,
        LevelStatus.AVAILABLE: 0,
        LevelStatus.FORMING: -1,
    }
    result: list[LiquidityLevel] = []

    for side in ("HIGH", "LOW"):
        side_lvls = sorted(
            [l for l in levels if l.direction_side == side],
            key=lambda x: (-cat_rank.get(x.category, 0), x.price, x.available_from_utc),
        )
        for lvl in side_lvls:
            zlo_n, zhi_n = lvl.effective_zone()
            matched: LiquidityLevel | None = None
            for existing in result:
                if existing.direction_side != side:
                    continue
                zlo_e, zhi_e = existing.effective_zone()
                if abs(existing.price - lvl.price) <= tol or (zlo_n <= zhi_e + tol and zhi_n >= zlo_e - tol and lvl.category == existing.category):
                    matched = existing
                    break
            if matched is None:
                result.append(lvl)
            else:
                for lbl in lvl.merged_labels or [lvl.level_type]:
                    if lbl not in matched.merged_labels:
                        matched.merged_labels.append(lbl)
                # Conservar rango envolvente de zona si agrupa niveles equivalentes o un swing dentro de PDH/Session
                ez_lo, ez_hi = matched.effective_zone()
                matched.zone_low = min(ez_lo, zlo_n)
                matched.zone_high = max(ez_hi, zhi_n)
                if cat_rank.get(lvl.category, 0) > cat_rank.get(matched.category, 0):
                    matched.category = lvl.category
                if status_priority.get(lvl.status, 0) > status_priority.get(matched.status, 0):
                    matched.status = lvl.status
                    matched.swept_at_utc = lvl.swept_at_utc or matched.swept_at_utc
                    matched.consumed_at_utc = lvl.consumed_at_utc or matched.consumed_at_utc
                    matched.invalidated_at_utc = lvl.invalidated_at_utc or matched.invalidated_at_utc
                    matched.expired_at_utc = lvl.expired_at_utc or matched.expired_at_utc
    return result
