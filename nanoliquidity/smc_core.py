"""Núcleo estructural SMC / ICT V1.3 — Strictly causal, closed-bar, single implementation for XAUUSD and NAS100.

Fuentes e identificación de decisiones mecánicas:
- ICT Mentorship 2022 (https://www.youtube.com/watch?v=Bkt8B3kLATQ): Liquidez, barrido, MSS, desplazamiento, FVG, entrada en retroceso, Draw on Liquidity.
- Oukhouya, Noureddine & Imad, 2026 (DOI: 10.31449/inf.v50i13.12899): Definición de cuerpo para Order Block, FVG, desplazamientos, rupturas y Premium/Discount (sin ML ni programación lineal).
- Decisiones mecánicas experimentales propias de NanoLiquidity: ATR(14) causal con mínimo 1.0 ATR para desplazamiento, pivotes 2+2, TTL de 24h para zonas M5 y reglas deterministas de mitigación/invalidación.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from typing import Any

from .liquidity import detect_pivots
from .models import (
    Bar,
    LevelStatus,
    LiquidityLevel,
    Pivot,
    StructureBias,
    ZoneStatus,
)
from .time_utils import TIMEFRAME_SECONDS


@dataclass(frozen=True)
class LabeledSwing:
    pivot: Pivot
    label: str  # SH | SL | HH | HL | LH | LL
    scope: str  # EXTERNAL (H1/H4) | INTERNAL (M5/M15)


@dataclass
class SMCStructureEvent:
    event_id: str
    symbol: str
    timeframe: str
    kind: str  # BOS | CHOCH | MSS
    direction: str  # BUY | SELL
    scope: str  # EXTERNAL | INTERNAL
    broken_swing_price: float
    broken_swing_open_utc: int
    broken_swing_confirmed_utc: int
    break_bar_open_utc: int
    confirmed_at_utc: int
    break_close_price: float
    displacement_ratio: float
    is_displacement: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "kind": self.kind,
            "direction": self.direction,
            "scope": self.scope,
            "broken_swing_price": self.broken_swing_price,
            "broken_swing_open_utc": self.broken_swing_open_utc,
            "broken_swing_confirmed_utc": self.broken_swing_confirmed_utc,
            "break_bar_open_utc": self.break_bar_open_utc,
            "confirmed_at_utc": self.confirmed_at_utc,
            "break_close_price": self.break_close_price,
            "displacement_ratio": round(self.displacement_ratio, 4),
            "is_displacement": self.is_displacement,
            "reason": self.reason,
        }


@dataclass
class SMCStructureContext:
    symbol: str
    timeframe: str
    scope: str  # EXTERNAL | INTERNAL
    as_of_utc: int
    bias: StructureBias
    labeled_swings: list[LabeledSwing]
    swing_highs: list[LabeledSwing]
    swing_lows: list[LabeledSwing]
    events: list[SMCStructureEvent]
    last_event: SMCStructureEvent | None
    reason: str


@dataclass
class FairValueGap:
    zone_id: str
    symbol: str
    timeframe: str
    direction: str  # BUY | SELL
    formed_at_utc: int        # close de vela 1 (inicio formación)
    available_from_utc: int   # estrictamente close de vela 3 (c3.close_time)
    expires_at_utc: int
    zone_low: float
    zone_high: float
    midpoint: float
    size: float
    bar1_open_utc: int
    bar2_open_utc: int
    bar3_open_utc: int
    displacement_ratio: float = 0.0
    associated_break_id: str = ""
    status: ZoneStatus = ZoneStatus.AVAILABLE
    first_touch_utc: int | None = None
    mitigated_at_utc: int | None = None
    invalidated_at_utc: int | None = None
    expired_at_utc: int | None = None
    invalidation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "zone_kind": "FVG",
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "direction": self.direction,
            "formed_at_utc": self.formed_at_utc,
            "available_from_utc": self.available_from_utc,
            "expires_at_utc": self.expires_at_utc,
            "zone_low": self.zone_low,
            "zone_high": self.zone_high,
            "midpoint": self.midpoint,
            "size": self.size,
            "displacement_ratio": round(self.displacement_ratio, 4),
            "associated_break_id": self.associated_break_id,
            "status": self.status.value,
            "first_touch_utc": self.first_touch_utc,
            "mitigated_at_utc": self.mitigated_at_utc,
            "invalidated_at_utc": self.invalidated_at_utc,
            "expired_at_utc": self.expired_at_utc,
            "invalidation_reason": self.invalidation_reason,
        }


@dataclass
class OrderBlock:
    zone_id: str
    symbol: str
    timeframe: str
    direction: str  # BUY | SELL
    formed_at_utc: int         # cierre de la vela origen contraria
    available_from_utc: int    # estrictamente tras confirmar ruptura + desplazamiento asociado
    expires_at_utc: int
    zone_low: float            # límite inferior del CUERPO (según Oukhouya et al. 2026)
    zone_high: float           # límite superior del CUERPO
    midpoint: float
    wick_low: float            # mínimo completo de la vela OB (para auditoría e invalidación)
    wick_high: float           # máximo completo de la vela OB
    ob_bar_open_utc: int
    displacement_ratio: float
    associated_break_id: str
    status: ZoneStatus = ZoneStatus.AVAILABLE
    first_touch_utc: int | None = None
    mitigated_at_utc: int | None = None
    invalidated_at_utc: int | None = None
    expired_at_utc: int | None = None
    invalidation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "zone_kind": "OB",
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "direction": self.direction,
            "formed_at_utc": self.formed_at_utc,
            "available_from_utc": self.available_from_utc,
            "expires_at_utc": self.expires_at_utc,
            "zone_low": self.zone_low,
            "zone_high": self.zone_high,
            "midpoint": self.midpoint,
            "wick_low": self.wick_low,
            "wick_high": self.wick_high,
            "displacement_ratio": round(self.displacement_ratio, 4),
            "associated_break_id": self.associated_break_id,
            "status": self.status.value,
            "first_touch_utc": self.first_touch_utc,
            "mitigated_at_utc": self.mitigated_at_utc,
            "invalidated_at_utc": self.invalidated_at_utc,
            "expired_at_utc": self.expired_at_utc,
            "invalidation_reason": self.invalidation_reason,
        }


@dataclass(frozen=True)
class DealingRange:
    symbol: str
    timeframe: str
    as_of_utc: int
    direction_context: str  # BULLISH | BEARISH | RANGE
    range_low: float
    range_high: float
    equilibrium: float
    ote_buy_low: float    # 79% retroceso desde high (0.21 desde low)
    ote_buy_high: float   # 62% retroceso desde high (0.38 desde low)
    ote_sell_low: float   # 62% retroceso desde low
    ote_sell_high: float  # 79% retroceso desde low
    low_confirmed_utc: int
    high_confirmed_utc: int

    def classify_price(self, price: float, side: str | None = None) -> dict[str, Any]:
        span = self.range_high - self.range_low
        if span <= 0:
            return {"zone": "EQUILIBRIUM", "pct_from_low": 50.0, "in_discount": False, "in_premium": False, "in_ote": False}
        pct_low = 100.0 * (price - self.range_low) / span
        in_disc = price < self.equilibrium - 1e-12
        in_prem = price > self.equilibrium + 1e-12
        zone = "DISCOUNT" if in_disc else ("PREMIUM" if in_prem else "EQUILIBRIUM")
        if side == "BUY":
            in_ote = self.ote_buy_low <= price <= self.ote_buy_high
        elif side == "SELL":
            in_ote = self.ote_sell_low <= price <= self.ote_sell_high
        else:
            in_ote = (self.ote_buy_low <= price <= self.ote_buy_high) or (self.ote_sell_low <= price <= self.ote_sell_high)
        return {
            "zone": zone,
            "pct_from_low": round(pct_low, 2),
            "in_discount": in_disc,
            "in_premium": in_prem,
            "in_ote": in_ote,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "as_of_utc": self.as_of_utc,
            "direction_context": self.direction_context,
            "range_low": self.range_low,
            "range_high": self.range_high,
            "equilibrium": self.equilibrium,
            "ote_buy_low": self.ote_buy_low,
            "ote_buy_high": self.ote_buy_high,
            "ote_sell_low": self.ote_sell_low,
            "ote_sell_high": self.ote_sell_high,
            "low_confirmed_utc": self.low_confirmed_utc,
            "high_confirmed_utc": self.high_confirmed_utc,
        }


def build_causal_h4_bars(h1_bars: list[Bar], as_of_utc: int) -> list[Bar]:
    """Construye velas H4 cerradas causalmente a partir de H1 cerradas sin exponer ninguna hora futura."""
    closed_h1 = [b for b in sorted(h1_bars, key=lambda x: x.open_time) if b.close_time <= as_of_utc]
    if not closed_h1:
        return []
    buckets: dict[int, list[Bar]] = {}
    for b in closed_h1:
        b_open = (b.open_time // 14400) * 14400
        buckets.setdefault(b_open, []).append(b)
    out: list[Bar] = []
    for h4_open in sorted(buckets.keys()):
        h4_close = h4_open + 14400
        if h4_close > as_of_utc:
            continue  # Vela H4 todavía en formación en as_of_utc
        grp = buckets[h4_open]
        out.append(
            Bar(
                symbol=grp[0].symbol,
                timeframe="H4",
                open_time=h4_open,
                close_time=h4_close,
                open=grp[0].open,
                high=max(x.high for x in grp),
                low=min(x.low for x in grp),
                close=grp[-1].close,
                tick_volume=sum(int(x.tick_volume) for x in grp),
                spread=int(grp[-1].spread),
            )
        )
    return out


def compute_causal_atr(bars: list[Bar], period: int = 14) -> list[float]:
    """Calcula ATR causal de Wilder sobre velas cerradas: atr[i] usa exclusivamente bars[0..i]."""
    n = len(bars)
    if n == 0:
        return []
    trs: list[float] = []
    for i, b in enumerate(bars):
        if i == 0:
            tr = max(0.0, b.high - b.low)
        else:
            pc = bars[i - 1].close
            tr = max(b.high - b.low, abs(b.high - pc), abs(b.low - pc))
        trs.append(tr)

    atrs: list[float] = [0.0] * n
    if n <= period:
        running = 0.0
        for i in range(n):
            running += trs[i]
            atrs[i] = running / (i + 1)
        return atrs

    first_atr = sum(trs[:period]) / float(period)
    for i in range(period):
        atrs[i] = sum(trs[: i + 1]) / float(i + 1)
    atrs[period - 1] = first_atr
    prev = first_atr
    for i in range(period, n):
        prev = ((prev * (period - 1)) + trs[i]) / float(period)
        atrs[i] = prev
    return atrs


def evaluate_displacement(
    bar: Bar,
    atr_value: float,
    min_atr_mult: float = 1.0,
    expected_direction: str | None = None,
) -> tuple[bool, float]:
    """Evalúa desplazamiento objetivo: abs(close - open) / ATR >= min_atr_mult y cierre coherente."""
    if atr_value <= 1e-12:
        return False, 0.0
    body = bar.close - bar.open
    ratio = abs(body) / atr_value
    if ratio + 1e-12 < min_atr_mult:
        return False, ratio
    if expected_direction == "BUY" and body <= 0:
        return False, ratio
    if expected_direction == "SELL" and body >= 0:
        return False, ratio
    if abs(body) <= 1e-12:
        return False, ratio
    return True, ratio


def analyze_smc_structure(
    bars: list[Bar],
    timeframe: str,
    as_of_utc: int,
    *,
    left: int = 2,
    right: int = 2,
    atr_period: int = 14,
    displacement_min_atr: float = 1.0,
) -> SMCStructureContext:
    """Analiza pivotes causales (HH/HL/LH/LL), contexto direccional y eventos BOS/CHoCH/MSS."""
    closed = [b for b in sorted(bars, key=lambda x: x.open_time) if b.close_time <= as_of_utc]
    sym = closed[0].symbol if closed else ""
    scope = "EXTERNAL" if timeframe in ("H1", "H4") else "INTERNAL"
    if len(closed) < left + right + 1:
        return SMCStructureContext(
            symbol=sym,
            timeframe=timeframe,
            scope=scope,
            as_of_utc=as_of_utc,
            bias=StructureBias.INDETERMINATE,
            labeled_swings=[],
            swing_highs=[],
            swing_lows=[],
            events=[],
            last_event=None,
            reason=f"Velas cerradas insuficientes en {timeframe} ({len(closed)})",
        )

    pivs = detect_pivots(closed, left=left, right=right, as_of_utc=as_of_utc)
    atrs = compute_causal_atr(closed, period=atr_period)

    labeled: list[LabeledSwing] = []
    sh_list: list[LabeledSwing] = []
    sl_list: list[LabeledSwing] = []

    for p in pivs:
        if p.kind == "HIGH":
            if not sh_list:
                lbl = "SH"
            elif p.price > sh_list[-1].pivot.price + 1e-12:
                lbl = "HH"
            elif p.price < sh_list[-1].pivot.price - 1e-12:
                lbl = "LH"
            else:
                lbl = "SH"
            ls = LabeledSwing(pivot=p, label=lbl, scope=scope)
            sh_list.append(ls)
            labeled.append(ls)
        else:
            if not sl_list:
                lbl = "SL"
            elif p.price > sl_list[-1].pivot.price + 1e-12:
                lbl = "HL"
            elif p.price < sl_list[-1].pivot.price - 1e-12:
                lbl = "LL"
            else:
                lbl = "SL"
            ls = LabeledSwing(pivot=p, label=lbl, scope=scope)
            sl_list.append(ls)
            labeled.append(ls)

    # Eventos causales BOS / CHoCH / MSS bar a bar usando únicamente swings ya confirmados antes de abrir la vela
    events: list[SMCStructureEvent] = []
    trend_dir = "UNDETERMINED"  # BULLISH | BEARISH | UNDETERMINED
    active_sh: Pivot | None = None
    active_sl: Pivot | None = None
    broken_high_ids: set[int] = set()
    broken_low_ids: set[int] = set()
    piv_idx = 0

    for i, b in enumerate(closed):
        # Incorporar swings cuya confirmación ocurrió antes de abrir esta vela (sin repintar dentro de la vela)
        while piv_idx < len(pivs) and pivs[piv_idx].confirmed_at_utc <= b.open_time:
            pv = pivs[piv_idx]
            if pv.kind == "HIGH":
                active_sh = pv
            else:
                active_sl = pv
            piv_idx += 1

        atr_i = atrs[i] if i < len(atrs) else 0.0

        # Verificar ruptura alcista por CIERRE (una mecha aislada no cuenta)
        if active_sh is not None and active_sh.bar_open_time not in broken_high_ids and b.close > active_sh.price + 1e-12:
            broken_high_ids.add(active_sh.bar_open_time)
            is_disp, ratio = evaluate_displacement(b, atr_i, displacement_min_atr, "BUY")
            if trend_dir == "BEARISH":
                kind = "MSS" if is_disp else "CHOCH"
            else:
                kind = "BOS"
            ev = SMCStructureEvent(
                event_id=f"{sym}:{timeframe}:{kind}:BUY:{b.close_time}",
                symbol=sym,
                timeframe=timeframe,
                kind=kind,
                direction="BUY",
                scope=scope,
                broken_swing_price=active_sh.price,
                broken_swing_open_utc=active_sh.bar_open_time,
                broken_swing_confirmed_utc=active_sh.confirmed_at_utc,
                break_bar_open_utc=b.open_time,
                confirmed_at_utc=b.close_time,
                break_close_price=b.close,
                displacement_ratio=ratio,
                is_displacement=is_disp,
                reason=f"{kind} BUY en {timeframe}: cierre {b.close} > swing high {active_sh.price} (ATR x{ratio:.2f})",
            )
            events.append(ev)
            trend_dir = "BULLISH"

        # Verificar ruptura bajista por CIERRE
        if active_sl is not None and active_sl.bar_open_time not in broken_low_ids and b.close < active_sl.price - 1e-12:
            broken_low_ids.add(active_sl.bar_open_time)
            is_disp, ratio = evaluate_displacement(b, atr_i, displacement_min_atr, "SELL")
            if trend_dir == "BULLISH":
                kind = "MSS" if is_disp else "CHOCH"
            else:
                kind = "BOS"
            ev = SMCStructureEvent(
                event_id=f"{sym}:{timeframe}:{kind}:SELL:{b.close_time}",
                symbol=sym,
                timeframe=timeframe,
                kind=kind,
                direction="SELL",
                scope=scope,
                broken_swing_price=active_sl.price,
                broken_swing_open_utc=active_sl.bar_open_time,
                broken_swing_confirmed_utc=active_sl.confirmed_at_utc,
                break_bar_open_utc=b.open_time,
                confirmed_at_utc=b.close_time,
                break_close_price=b.close,
                displacement_ratio=ratio,
                is_displacement=is_disp,
                reason=f"{kind} SELL en {timeframe}: cierre {b.close} < swing low {active_sl.price} (ATR x{ratio:.2f})",
            )
            events.append(ev)
            trend_dir = "BEARISH"

    # Clasificación estructural final basada en los 2 últimos swings confirmados + evento estructural vigente
    if len(sh_list) < 2 or len(sl_list) < 2:
        if trend_dir == "BULLISH":
            bias = StructureBias.BULLISH
        elif trend_dir == "BEARISH":
            bias = StructureBias.BEARISH
        else:
            bias = StructureBias.INDETERMINATE
        reason = f"Swings {timeframe} limitados (SH={len(sh_list)}, SL={len(sl_list)}, último evento={events[-1].kind if events else 'NINGUNO'})"
    else:
        hh = sh_list[-1].pivot.price > sh_list[-2].pivot.price
        hl = sl_list[-1].pivot.price > sl_list[-2].pivot.price
        lh = sh_list[-1].pivot.price < sh_list[-2].pivot.price
        ll = sl_list[-1].pivot.price < sl_list[-2].pivot.price
        if hh and hl:
            bias = StructureBias.BULLISH
            reason = f"{timeframe} ALCISTA ({sh_list[-1].label} {sh_list[-1].pivot.price}, {sl_list[-1].label} {sl_list[-1].pivot.price})"
        elif lh and ll:
            bias = StructureBias.BEARISH
            reason = f"{timeframe} BAJISTA ({sh_list[-1].label} {sh_list[-1].pivot.price}, {sl_list[-1].label} {sl_list[-1].pivot.price})"
        else:
            bias = StructureBias.SIDEWAYS
            reason = f"{timeframe} RANGO ({sh_list[-1].label}/{sl_list[-1].label})"

    return SMCStructureContext(
        symbol=sym,
        timeframe=timeframe,
        scope=scope,
        as_of_utc=as_of_utc,
        bias=bias,
        labeled_swings=labeled,
        swing_highs=sh_list,
        swing_lows=sl_list,
        events=events,
        last_event=events[-1] if events else None,
        reason=reason,
    )


def _is_valid_ohlc_bar(b: Bar, symbol: str, timeframe: str, tf_sec: int) -> bool:
    """Valida integridad temporal y OHLC básica de una vela individual."""
    if b.symbol != symbol or b.timeframe != timeframe:
        return False
    if b.close_time != b.open_time + tf_sec:
        return False
    o = b.open
    h = b.high
    l = b.low
    c = b.close
    if not (o > 0.0 and h > 0.0 and l > 0.0 and c > 0.0 and math.isfinite(o) and math.isfinite(h) and math.isfinite(l) and math.isfinite(c)):
        return False
    lo_oc = o if o < c else c
    hi_oc = o if o > c else c
    if l > lo_oc + 1e-12 or h + 1e-12 < hi_oc:
        return False
    return True


@dataclass(frozen=True)
class OpeningGap:
    gap_id: str
    symbol: str
    timeframe: str
    direction: str  # UP | DOWN
    prev_close_utc: int
    curr_open_utc: int
    duration_sec: int
    prev_close: float
    curr_open: float
    gap_low: float
    gap_high: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "gap_id": self.gap_id,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "direction": self.direction,
            "prev_close_utc": self.prev_close_utc,
            "curr_open_utc": self.curr_open_utc,
            "duration_sec": self.duration_sec,
            "prev_close": self.prev_close,
            "curr_open": self.curr_open,
            "gap_low": self.gap_low,
            "gap_high": self.gap_high,
        }


def detect_opening_gaps_in_bars(
    bars: list[Bar],
    symbol: str,
    timeframe: str,
    as_of_utc: int,
    *,
    tick_size: float = 0.01,
) -> list[OpeningGap]:
    """Registra separadamente gaps de apertura reales entre velas no consecutivas o con salto de precio."""
    tf_sec = TIMEFRAME_SECONDS.get(timeframe, 0)
    if tf_sec <= 0:
        return []
    closed = [b for b in sorted(bars, key=lambda x: x.open_time) if b.close_time <= as_of_utc and _is_valid_ohlc_bar(b, symbol, timeframe, tf_sec)]
    gaps: list[OpeningGap] = []
    for prev, curr in zip(closed, closed[1:]):
        diff = int(curr.open_time - prev.close_time)
        price_jump = abs(float(curr.open) - float(prev.close))
        if diff > 0 or price_jump >= tick_size - 1e-12:
            if price_jump < tick_size - 1e-12 and diff == 0:
                continue
            lo = round(min(float(prev.close), float(curr.open)), 6)
            hi = round(max(float(prev.close), float(curr.open)), 6)
            gaps.append(
                OpeningGap(
                    gap_id=f"GAP:{symbol}:{timeframe}:{prev.close_time}:{curr.open_time}",
                    symbol=symbol,
                    timeframe=timeframe,
                    direction="UP" if curr.open >= prev.close else "DOWN",
                    prev_close_utc=int(prev.close_time),
                    curr_open_utc=int(curr.open_time),
                    duration_sec=max(0, diff),
                    prev_close=float(prev.close),
                    curr_open=float(curr.open),
                    gap_low=lo,
                    gap_high=hi,
                )
            )
    return gaps


def detect_fvgs_in_bars(
    bars: list[Bar],
    symbol: str,
    timeframe: str,
    as_of_utc: int,
    *,
    atr_period: int = 14,
    ttl_hours: int = 24,
    tick_size: float = 0.01,
) -> list[FairValueGap]:
    """Detecta FVGs causales de 3 velas estrictamente consecutivas y cerradas. Disponibles solo al cierre de vela 3."""
    tf_sec = TIMEFRAME_SECONDS.get(timeframe, 0)
    if tf_sec <= 0:
        return []
    closed = [b for b in sorted(bars, key=lambda x: x.open_time) if b.close_time <= as_of_utc]
    if len(closed) < 3:
        return []
    atrs = compute_causal_atr(closed, period=atr_period)
    ttl_sec = ttl_hours * 3600
    fvgs: list[FairValueGap] = []
    for i in range(2, len(closed)):
        b1, b2, b3 = closed[i - 2], closed[i - 1], closed[i]
        # Exigir continuidad temporal estricta sin saltos, fines de semana ni huecos de datos
        if not (
            _is_valid_ohlc_bar(b1, symbol, timeframe, tf_sec)
            and _is_valid_ohlc_bar(b2, symbol, timeframe, tf_sec)
            and _is_valid_ohlc_bar(b3, symbol, timeframe, tf_sec)
        ):
            continue
        if b2.open_time != b1.close_time or b3.open_time != b2.close_time:
            continue

        atr2 = atrs[i - 1]
        disp_ratio = abs(b2.close - b2.open) / atr2 if atr2 > 1e-12 else 0.0
        # FVG Alcista: Low(vela 3) > High(vela 1) y vela central coherente o alcista
        if b3.low > b1.high + tick_size - 1e-12:
            zlo = round(b1.high, 6)
            zhi = round(b3.low, 6)
            mid = round(0.5 * (zlo + zhi), 6)
            fvgs.append(
                FairValueGap(
                    zone_id=f"FVG:{symbol}:{timeframe}:BUY:{b3.close_time}",
                    symbol=symbol,
                    timeframe=timeframe,
                    direction="BUY",
                    formed_at_utc=b1.close_time,
                    available_from_utc=b3.close_time,
                    expires_at_utc=b3.close_time + ttl_sec,
                    zone_low=zlo,
                    zone_high=zhi,
                    midpoint=mid,
                    size=round(zhi - zlo, 6),
                    bar1_open_utc=b1.open_time,
                    bar2_open_utc=b2.open_time,
                    bar3_open_utc=b3.open_time,
                    displacement_ratio=disp_ratio,
                )
            )
        # FVG Bajista: High(vela 3) < Low(vela 1)
        if b3.high < b1.low - tick_size + 1e-12:
            zlo = round(b3.high, 6)
            zhi = round(b1.low, 6)
            mid = round(0.5 * (zlo + zhi), 6)
            fvgs.append(
                FairValueGap(
                    zone_id=f"FVG:{symbol}:{timeframe}:SELL:{b3.close_time}",
                    symbol=symbol,
                    timeframe=timeframe,
                    direction="SELL",
                    formed_at_utc=b1.close_time,
                    available_from_utc=b3.close_time,
                    expires_at_utc=b3.close_time + ttl_sec,
                    zone_low=zlo,
                    zone_high=zhi,
                    midpoint=mid,
                    size=round(zhi - zlo, 6),
                    bar1_open_utc=b1.open_time,
                    bar2_open_utc=b2.open_time,
                    bar3_open_utc=b3.open_time,
                    displacement_ratio=disp_ratio,
                )
            )
    return fvgs


def detect_order_block_for_break(
    bars: list[Bar],
    break_bar_open_utc: int,
    direction: str,
    symbol: str,
    timeframe: str,
    associated_break_id: str,
    displacement_ratio: float,
    *,
    available_from_utc: int,
    ttl_hours: int = 24,
    lookback_bars: int = 4,
) -> OrderBlock | None:
    """Identifica el Order Block como la última vela contraria inmediatamente anterior al desplazamiento.

    Usa el cuerpo de la vela para zone_low/zone_high (Oukhouya et al. 2026) y registra wick_low/wick_high completo.
    Solo queda disponible en `available_from_utc` (confirmación del desplazamiento + ruptura).
    """
    idx_map = {b.open_time: i for i, b in enumerate(bars)}
    idx = idx_map.get(break_bar_open_utc)
    if idx is None or idx <= 0:
        return None
    ttl_sec = ttl_hours * 3600

    # Buscar hacia atrás la última vela de dirección contraria inmediatamente previa al impulso
    start_k = max(0, idx - lookback_bars)
    for k in range(idx - 1, start_k - 1, -1):
        cand = bars[k]
        is_bearish = cand.close < cand.open - 1e-12
        is_bullish = cand.close > cand.open + 1e-12
        if (direction == "BUY" and is_bearish) or (direction == "SELL" and is_bullish):
            body_lo = round(min(cand.open, cand.close), 6)
            body_hi = round(max(cand.open, cand.close), 6)
            mid = round(0.5 * (body_lo + body_hi), 6)
            return OrderBlock(
                zone_id=f"OB:{symbol}:{timeframe}:{direction}:{cand.open_time}:{available_from_utc}",
                symbol=symbol,
                timeframe=timeframe,
                direction=direction,
                formed_at_utc=cand.close_time,
                available_from_utc=available_from_utc,
                expires_at_utc=available_from_utc + ttl_sec,
                zone_low=body_lo,
                zone_high=body_hi,
                midpoint=mid,
                wick_low=round(cand.low, 6),
                wick_high=round(cand.high, 6),
                ob_bar_open_utc=cand.open_time,
                displacement_ratio=displacement_ratio,
                associated_break_id=associated_break_id,
            )
    return None


def compute_dealing_range(
    struct_ctx: SMCStructureContext,
    as_of_utc: int,
) -> DealingRange | None:
    """Construye el dealing range con los extremos estructurales confirmados y relacionados entre sí."""
    if not struct_ctx.swing_highs or not struct_ctx.swing_lows:
        return None
    last_sh = struct_ctx.swing_highs[-1].pivot
    last_sl = struct_ctx.swing_lows[-1].pivot
    r_low = min(last_sl.price, last_sh.price)
    r_high = max(last_sl.price, last_sh.price)
    span = r_high - r_low
    if span <= 1e-12:
        return None
    eq = round(0.5 * (r_low + r_high), 6)
    ote_buy_lo = round(r_high - 0.79 * span, 6)
    ote_buy_hi = round(r_high - 0.62 * span, 6)
    ote_sell_lo = round(r_low + 0.62 * span, 6)
    ote_sell_hi = round(r_low + 0.79 * span, 6)
    dir_ctx = "BULLISH" if struct_ctx.bias == StructureBias.BULLISH else ("BEARISH" if struct_ctx.bias == StructureBias.BEARISH else "RANGE")
    return DealingRange(
        symbol=struct_ctx.symbol,
        timeframe=struct_ctx.timeframe,
        as_of_utc=as_of_utc,
        direction_context=dir_ctx,
        range_low=round(r_low, 6),
        range_high=round(r_high, 6),
        equilibrium=eq,
        ote_buy_low=ote_buy_lo,
        ote_buy_high=ote_buy_hi,
        ote_sell_low=ote_sell_lo,
        ote_sell_high=ote_sell_hi,
        low_confirmed_utc=last_sl.confirmed_at_utc,
        high_confirmed_utc=last_sh.confirmed_at_utc,
    )


def update_zone_lifecycle(
    zone: FairValueGap | OrderBlock,
    bars: list[Bar],
    now_utc: int,
    tick_size: float = 0.01,
) -> None:
    """Actualiza estrictamente el ciclo de vida de una zona FVG u OB con velas posteriores a su disponibilidad."""
    if zone.status in (ZoneStatus.MITIGATED, ZoneStatus.INVALIDATED, ZoneStatus.EXPIRED):
        return
    if now_utc < zone.available_from_utc:
        zone.status = ZoneStatus.FORMING
        return
    if zone.status == ZoneStatus.FORMING:
        zone.status = ZoneStatus.AVAILABLE

    closed_after = [
        b
        for b in sorted(bars, key=lambda x: x.open_time)
        if b.open_time >= zone.available_from_utc and b.close_time <= now_utc
    ]
    inv_lo = getattr(zone, "wick_low", zone.zone_low) if isinstance(zone, OrderBlock) else zone.zone_low
    inv_hi = getattr(zone, "wick_high", zone.zone_high) if isinstance(zone, OrderBlock) else zone.zone_high

    for b in closed_after:
        if b.close_time >= zone.expires_at_utc:
            zone.status = ZoneStatus.EXPIRED
            zone.expired_at_utc = zone.expires_at_utc
            return
        if zone.direction == "BUY":
            # Invalidación por cierre debajo del extremo inferior
            if b.close < inv_lo - tick_size + 1e-12:
                zone.status = ZoneStatus.INVALIDATED
                zone.invalidated_at_utc = b.close_time
                zone.invalidation_reason = f"Cierre {b.close} por debajo de límite inferior {inv_lo}"
                return
            # Toque en zona alcista (b.low entra por debajo de zone_high)
            if b.low <= zone.zone_high + 1e-12:
                if zone.first_touch_utc is None:
                    zone.first_touch_utc = b.close_time
                    zone.status = ZoneStatus.PARTIALLY_MITIGATED
                if b.low <= zone.midpoint + 1e-12:
                    zone.status = ZoneStatus.MITIGATED
                    zone.mitigated_at_utc = b.close_time
                    return
        else:
            if b.close > inv_hi + tick_size - 1e-12:
                zone.status = ZoneStatus.INVALIDATED
                zone.invalidated_at_utc = b.close_time
                zone.invalidation_reason = f"Cierre {b.close} por encima de límite superior {inv_hi}"
                return
            if b.high >= zone.zone_low - 1e-12:
                if zone.first_touch_utc is None:
                    zone.first_touch_utc = b.close_time
                    zone.status = ZoneStatus.PARTIALLY_MITIGATED
                if b.high >= zone.midpoint - 1e-12:
                    zone.status = ZoneStatus.MITIGATED
                    zone.mitigated_at_utc = b.close_time
                    return

    if now_utc >= zone.expires_at_utc and zone.status in (ZoneStatus.AVAILABLE, ZoneStatus.PARTIALLY_MITIGATED):
        zone.status = ZoneStatus.EXPIRED
        zone.expired_at_utc = zone.expires_at_utc


def classify_liquidity_inventory(levels: list[LiquidityLevel], now_utc: int) -> dict[str, list[dict[str, Any]]]:
    """Clasifica liquidez disponible/barrida/consumida distinguiendo interna vs externa."""
    out: dict[str, list[dict[str, Any]]] = {
        "external_available": [],
        "internal_available": [],
        "swept": [],
        "consumed": [],
        "expired": [],
    }
    for lv in levels:
        d = lv.to_dict()
        expired_now = lv.expires_at_utc is not None and now_utc >= lv.expires_at_utc
        if lv.status == LevelStatus.EXPIRED or expired_now:
            out["expired"].append(d)
        elif lv.status == LevelStatus.SWEPT:
            out["swept"].append(d)
        elif lv.status in (LevelStatus.CONSUMED, LevelStatus.INVALIDATED):
            out["consumed"].append(d)
        elif lv.status == LevelStatus.AVAILABLE and lv.available_from_utc <= now_utc:
            if getattr(lv, "liquidity_scope", "EXTERNAL") == "INTERNAL":
                out["internal_available"].append(d)
            else:
                out["external_available"].append(d)
    return out
