"""Detección determinista de pivotes, estructura H1, sesiones y niveles de liquidez."""

from __future__ import annotations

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


@dataclass
class SweepEvidence:
    is_cross: bool
    cross_kind: str  # NORMAL_CROSS | GAP_THROUGH | TOUCH_ONLY | ALREADY_BEYOND | NO_CROSS | INSUFFICIENT_DATA
    extreme: float
    reason: str


def evaluate_causal_sweep(
    level: LiquidityLevel,
    m5: Bar,
    prev_m5: Bar | None,
    tick_size: float,
) -> SweepEvidence:
    """Valida causalmente si una vela M5 barre un nivel de liquidez desde el lado válido previo."""
    if level.available_from_utc > m5.open_time:
        return SweepEvidence(False, "NO_CROSS", m5.close, "Nivel aún no disponible en esta vela")
    if prev_m5 is None:
        return SweepEvidence(False, "INSUFFICIENT_DATA", m5.close, "Sin vela previa para verificar lado causal")

    if level.direction_side == "LOW":
        penetrated = m5.low <= level.price - tick_size + 1e-12
        touched_exact = m5.low <= level.price + 1e-12
        prev_was_valid_side = prev_m5.low > level.price - tick_size + 1e-12 or prev_m5.close >= level.price - 1e-12
        if not penetrated:
            if touched_exact:
                return SweepEvidence(False, "TOUCH_ONLY", m5.low, "Toque exacto al nivel sin penetración mínima de 1 tick")
            return SweepEvidence(False, "NO_CROSS", m5.low, "El precio no alcanzó el nivel")
        if not prev_was_valid_side:
            return SweepEvidence(
                False,
                "ALREADY_BEYOND",
                m5.low,
                f"Precio ya estaba más allá del nivel {level.price} en vela previa (low={prev_m5.low}, close={prev_m5.close})",
            )
        cross_kind = "GAP_THROUGH" if m5.open < level.price - tick_size + 1e-12 else "NORMAL_CROSS"
        return SweepEvidence(True, cross_kind, m5.low, f"Cruce causal {cross_kind} debajo de {level.price}")

    # HIGH
    penetrated = m5.high >= level.price + tick_size - 1e-12
    touched_exact = m5.high >= level.price - 1e-12
    prev_was_valid_side = prev_m5.high < level.price + tick_size - 1e-12 or prev_m5.close <= level.price + 1e-12
    if not penetrated:
        if touched_exact:
            return SweepEvidence(False, "TOUCH_ONLY", m5.high, "Toque exacto al nivel sin penetración mínima de 1 tick")
        return SweepEvidence(False, "NO_CROSS", m5.high, "El precio no alcanzó el nivel")
    if not prev_was_valid_side:
        return SweepEvidence(
            False,
            "ALREADY_BEYOND",
            m5.high,
            f"Precio ya estaba más allá del nivel {level.price} en vela previa (high={prev_m5.high}, close={prev_m5.close})",
        )
    cross_kind = "GAP_THROUGH" if m5.open > level.price + tick_size - 1e-12 else "NORMAL_CROSS"
    return SweepEvidence(True, cross_kind, m5.high, f"Cruce causal {cross_kind} encima de {level.price}")
from .time_utils import (
    TZ_LONDON,
    TZ_NY,
    TZ_TOKYO,
    UTC,
    broker_operational_day,
    session_window_utc,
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
    status: str  # FORMING | COMPLETE | NO_DATA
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


def compute_sessions_and_liquidity(
    symbol: str,
    m5_bars: list[Bar],
    now_utc: int,
    tick_size: float,
    consolidate_ticks: int = 1,
    existing_levels: dict[str, LiquidityLevel] | None = None,
) -> tuple[list[SessionRangeInfo], list[LiquidityLevel]]:
    """Calcula sesiones provisionales/completas, PDH/PDL por jornada broker verificada y niveles de liquidez."""
    closed_m5 = [b for b in sorted(m5_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
    if not closed_m5:
        return [], []

    existing = existing_levels or {}
    sessions: list[SessionRangeInfo] = []
    raw_levels: list[LiquidityLevel] = []

    # 1) PDH / PDL sobre la última jornada operativa completa del broker
    by_op_day: dict[str, list[Bar]] = defaultdict(list)
    for b in closed_m5:
        by_op_day[broker_operational_day(b.open_time)].append(b)

    current_op_day = broker_operational_day(now_utc)
    # Días operativos anteriores con al menos 12 velas M5 (1h real de cotización, soporta sesiones parciales festivas)
    prior_days = sorted(d for d, bs in by_op_day.items() if d < current_op_day and len(bs) >= 12)
    if prior_days:
        last_op = prior_days[-1]
        day_bars = by_op_day[last_op]
        pdh = max(b.high for b in day_bars)
        pdl = min(b.low for b in day_bars)
        # Disponible una vez cerrada esa jornada operativa (el rollover de cierre es la última vela + 5m o inicio del nuevo día)
        formed_at = day_bars[-1].close_time
        for ltype, dside, price in (("PDH", "HIGH", pdh), ("PDL", "LOW", pdl)):
            lid = f"{symbol}:{ltype}:{last_op}"
            prev_lvl = existing.get(lid)
            lvl = LiquidityLevel(
                level_id=lid,
                symbol=symbol,
                level_type=ltype,
                direction_side=dside,
                price=price,
                formed_at_utc=formed_at,
                available_from_utc=formed_at,
                origin_session=f"DIA_PREVIO_{last_op}",
                operational_date=last_op,
                status=prev_lvl.status if prev_lvl else LevelStatus.AVAILABLE,
                reached_at_utc=prev_lvl.reached_at_utc if prev_lvl else None,
                swept_at_utc=prev_lvl.swept_at_utc if prev_lvl else None,
                invalidated_at_utc=prev_lvl.invalidated_at_utc if prev_lvl else None,
                merged_labels=[ltype],
                associated_setups=list(prev_lvl.associated_setups) if prev_lvl else [],
            )
            raw_levels.append(lvl)

    # 2) Sesiones estratégicas (Asia, Londres, Nueva York) con zonas IANA dinámicas
    now_dt_utc = datetime.fromtimestamp(now_utc, tz=UTC)
    candidate_days: list[date] = [now_dt_utc.astimezone(TZ_NY).date() - timedelta(days=offset) for offset in range(4, -1, -1)]

    latest_complete_by_session: dict[str, tuple[SessionRangeInfo, list[LiquidityLevel]]] = {}
    for s_name, s_start, s_end, s_tz in SESSION_DEFS:
        prefix = SESSION_LEVEL_PREFIX[s_name]
        for day_obj in candidate_days:
            start_utc, end_utc = session_window_utc(day_obj, s_start, s_end, s_tz)
            if start_utc > now_utc:
                continue
            in_win = [b for b in closed_m5 if start_utc <= b.open_time < end_utc]
            expected_bars = (end_utc - start_utc) // 300
            if not in_win:
                continue
            high = max(b.high for b in in_win)
            low = min(b.low for b in in_win)
            complete = now_utc >= end_utc
            # Integridad razonable: al menos 60% de las velas esperadas si está completa
            integrity_ok = (len(in_win) >= max(3, int(expected_bars * 0.6))) if complete else True
            status = "COMPLETE" if complete else "FORMING"
            sid = f"{symbol}:{s_name}:{day_obj.isoformat()}"
            s_info = SessionRangeInfo(
                session_id=sid,
                symbol=symbol,
                session_name=s_name,
                operational_date=day_obj.isoformat(),
                start_utc=start_utc,
                end_utc=end_utc,
                high=high,
                low=low,
                status=status,
                bar_count=len(in_win),
                expected_bars=expected_bars,
                integrity_ok=integrity_ok,
            )
            if complete and integrity_ok:
                lvls = []
                for suf, dside, price in (("HIGH", "HIGH", high), ("LOW", "LOW", low)):
                    ltype = f"{prefix}_{suf}"
                    lid = f"{symbol}:{ltype}:{day_obj.isoformat()}"
                    prev_lvl = existing.get(lid)
                    lvls.append(
                        LiquidityLevel(
                            level_id=lid,
                            symbol=symbol,
                            level_type=ltype,
                            direction_side=dside,
                            price=price,
                            formed_at_utc=end_utc,
                            available_from_utc=end_utc,
                            origin_session=f"{s_name}_{day_obj.isoformat()}",
                            operational_date=day_obj.isoformat(),
                            status=prev_lvl.status if prev_lvl else LevelStatus.AVAILABLE,
                            reached_at_utc=prev_lvl.reached_at_utc if prev_lvl else None,
                            swept_at_utc=prev_lvl.swept_at_utc if prev_lvl else None,
                            invalidated_at_utc=prev_lvl.invalidated_at_utc if prev_lvl else None,
                            merged_labels=[ltype],
                            associated_setups=list(prev_lvl.associated_setups) if prev_lvl else [],
                        )
                    )
                latest_complete_by_session[s_name] = (s_info, lvls)
            elif not complete:
                # Sesión en formación: se publica para mostrar en el gráfico como rango provisional
                sessions.append(s_info)

    for s_name, (s_info, lvls) in latest_complete_by_session.items():
        sessions.append(s_info)
        raw_levels.extend(lvls)

    # 3) Niveles adicionales específicos para NAS100 (sesión regular previa 09:30-16:00 NY y overnight previo a 09:30 NY)
    if symbol == "NAS100":
        today_ny = now_dt_utc.astimezone(TZ_NY).date()
        today_rth_start, _ = session_window_utc(today_ny, "09:30", "16:00", TZ_NY)
        # Buscar última sesión RTH previa completa
        prev_rth_days = [today_ny - timedelta(days=k) for k in range(1, 6)]
        for prev_d in prev_rth_days:
            rth_s, rth_e = session_window_utc(prev_d, "09:30", "16:00", TZ_NY)
            if rth_e > now_utc:
                continue
            rth_bars = [b for b in closed_m5 if rth_s <= b.open_time < rth_e]
            if len(rth_bars) >= 12:
                rth_hi = max(b.high for b in rth_bars)
                rth_lo = min(b.low for b in rth_bars)
                for ltype, dside, price in (("PREV_RTH_HIGH", "HIGH", rth_hi), ("PREV_RTH_LOW", "LOW", rth_lo)):
                    lid = f"{symbol}:{ltype}:{prev_d.isoformat()}"
                    prev_lvl = existing.get(lid)
                    raw_levels.append(
                        LiquidityLevel(
                            level_id=lid,
                            symbol=symbol,
                            level_type=ltype,
                            direction_side=dside,
                            price=price,
                            formed_at_utc=rth_e,
                            available_from_utc=rth_e,
                            origin_session=f"RTH_PREVIA_{prev_d.isoformat()}",
                            operational_date=prev_d.isoformat(),
                            status=prev_lvl.status if prev_lvl else LevelStatus.AVAILABLE,
                            reached_at_utc=prev_lvl.reached_at_utc if prev_lvl else None,
                            swept_at_utc=prev_lvl.swept_at_utc if prev_lvl else None,
                            invalidated_at_utc=prev_lvl.invalidated_at_utc if prev_lvl else None,
                            merged_labels=[ltype],
                            associated_setups=list(prev_lvl.associated_setups) if prev_lvl else [],
                        )
                    )
                # Overnight: desde el cierre RTH previo hasta las 09:30 NY de hoy
                if now_utc >= today_rth_start:
                    on_bars = [b for b in closed_m5 if rth_e <= b.open_time < today_rth_start]
                    if len(on_bars) >= 6:
                        on_hi = max(b.high for b in on_bars)
                        on_lo = min(b.low for b in on_bars)
                        for ltype, dside, price in (
                            ("OVERNIGHT_HIGH", "HIGH", on_hi),
                            ("OVERNIGHT_LOW", "LOW", on_lo),
                        ):
                            lid = f"{symbol}:{ltype}:{today_ny.isoformat()}"
                            prev_lvl = existing.get(lid)
                            raw_levels.append(
                                LiquidityLevel(
                                    level_id=lid,
                                    symbol=symbol,
                                    level_type=ltype,
                                    direction_side=dside,
                                    price=price,
                                    formed_at_utc=today_rth_start,
                                    available_from_utc=today_rth_start,
                                    origin_session=f"OVERNIGHT_{today_ny.isoformat()}",
                                    operational_date=today_ny.isoformat(),
                                    status=prev_lvl.status if prev_lvl else LevelStatus.AVAILABLE,
                                    reached_at_utc=prev_lvl.reached_at_utc if prev_lvl else None,
                                    swept_at_utc=prev_lvl.swept_at_utc if prev_lvl else None,
                                    invalidated_at_utc=prev_lvl.invalidated_at_utc if prev_lvl else None,
                                    merged_labels=[ltype],
                                    associated_setups=list(prev_lvl.associated_setups) if prev_lvl else [],
                                )
                            )
                break

    consolidated = consolidate_levels_within_ticks(raw_levels, tick_size=tick_size, max_ticks=consolidate_ticks)
    sessions.sort(key=lambda s: s.start_utc)
    return sessions, consolidated


def consolidate_levels_within_ticks(
    levels: list[LiquidityLevel],
    tick_size: float,
    max_ticks: int = 1,
) -> list[LiquidityLevel]:
    """Consolida niveles del mismo lado que coinciden dentro de max_ticks conservando sus etiquetas originales."""
    if not levels:
        return []
    tol = max_ticks * tick_size + 1e-12
    result: list[LiquidityLevel] = []

    for side in ("HIGH", "LOW"):
        side_lvls = sorted([l for l in levels if l.direction_side == side], key=lambda x: (x.price, x.available_from_utc))
        for lvl in side_lvls:
            matched: LiquidityLevel | None = None
            for existing in result:
                if existing.direction_side == side and abs(existing.price - lvl.price) <= tol:
                    matched = existing
                    break
            if matched is None:
                result.append(lvl)
            else:
                for lbl in lvl.merged_labels or [lvl.level_type]:
                    if lbl not in matched.merged_labels:
                        matched.merged_labels.append(lbl)
                # Conservar el estado más restrictivo del ciclo de vida del nivel
                priority = {
                    LevelStatus.INVALIDATED: 5,
                    LevelStatus.CONSUMED: 4,
                    LevelStatus.EXPIRED: 3,
                    LevelStatus.SWEPT: 2,
                    LevelStatus.TOUCHED: 1,
                    LevelStatus.REACHED: 1,
                    LevelStatus.AVAILABLE: 0,
                    LevelStatus.FORMING: -1,
                }
                if priority.get(lvl.status, 0) > priority.get(matched.status, 0):
                    matched.status = lvl.status
                    matched.swept_at_utc = lvl.swept_at_utc or matched.swept_at_utc
                    matched.consumed_at_utc = lvl.consumed_at_utc or matched.consumed_at_utc
                    matched.invalidated_at_utc = lvl.invalidated_at_utc or matched.invalidated_at_utc
                    matched.expired_at_utc = lvl.expired_at_utc or matched.expired_at_utc
    return result
