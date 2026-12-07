"""Cálculo de lotaje, validación RR neto >= 4R y presupuesto diario atómico."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any

from .clock import Clock, RealClock
from .db import Database
from .models import LevelStatus, LiquidityLevel, ModalityId, QuoteTick, RejectionCode, Side, SymbolSpec
from .mt5_gateway import MT5Gateway
from .time_utils import UTC, arg_day_bounds


def snap_price(value: float, tick_size: float, up: bool = False) -> float:
    """Normaliza un precio exactamente al tick_size del instrumento."""
    step = Decimal(str(tick_size))
    val = Decimal(str(value))
    q = (val / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
    return float(q * step)


def snap_volume_down(volume: float, volume_step: float) -> float:
    """Redondea el volumen hacia abajo al step del broker para nunca superar el riesgo máximo."""
    step = Decimal(str(volume_step))
    val = Decimal(str(volume))
    q = (val / step).to_integral_value(rounding=ROUND_FLOOR)
    return float(q * step)


PRIMARY_OBSTACLE_CATEGORIES = {"DAILY", "SESSION", "M15_EQUAL_LEVELS", "ORB_EXTREME"}
SMC_EXTERNAL_TARGET_CATEGORIES = {"DAILY", "SESSION", "M15_EQUAL_LEVELS", "ORB_EXTREME", "H1_STRUCTURE", "H4_STRUCTURE"}


def _is_valid_active_target(l: LiquidityLevel, now_utc: int) -> bool:
    if l.status != LevelStatus.AVAILABLE or l.available_from_utc > now_utc:
        return False
    if l.expires_at_utc is not None and now_utc >= l.expires_at_utc:
        return False
    return True


def select_nearest_liquidity_target(
    direction: Side,
    entry_price: float,
    levels: list[LiquidityLevel],
    now_utc: int,
) -> LiquidityLevel | None:
    """Selecciona el nivel de liquidez relevante MÁS CERCANO (DAILY/SESSION/M15_EQUAL_LEVELS) en la dirección.

    No convierte cada pivote M15 individual en obstáculo infranqueable, pero nunca salta liquidez principal o Equal Highs/Lows.
    """
    if direction == Side.BUY:
        candidates = [
            l
            for l in levels
            if l.direction_side == "HIGH"
            and l.category in PRIMARY_OBSTACLE_CATEGORIES
            and _is_valid_active_target(l, now_utc)
            and l.price > entry_price
        ]
        return min(candidates, key=lambda l: l.price) if candidates else None

    candidates = [
        l
        for l in levels
        if l.direction_side == "LOW"
        and l.category in PRIMARY_OBSTACLE_CATEGORIES
        and _is_valid_active_target(l, now_utc)
        and l.price < entry_price
    ]
    return max(candidates, key=lambda l: l.price) if candidates else None


def select_smc_structural_target(
    direction: Side,
    entry_price: float,
    levels: list[LiquidityLevel],
    now_utc: int,
) -> LiquidityLevel | None:
    """Selecciona el primer objetivo de liquidez EXTERNA relevante en dirección favorable para SMC (sin saltar liquidez cercana)."""
    if direction == Side.BUY:
        candidates = [
            l
            for l in levels
            if l.direction_side == "HIGH"
            and l.category in SMC_EXTERNAL_TARGET_CATEGORIES
            and getattr(l, "liquidity_scope", "EXTERNAL") == "EXTERNAL"
            and _is_valid_active_target(l, now_utc)
            and l.price > entry_price
        ]
        return min(candidates, key=lambda l: l.price) if candidates else None

    candidates = [
        l
        for l in levels
        if l.direction_side == "LOW"
        and l.category in SMC_EXTERNAL_TARGET_CATEGORIES
        and getattr(l, "liquidity_scope", "EXTERNAL") == "EXTERNAL"
        and _is_valid_active_target(l, now_utc)
        and l.price < entry_price
    ]
    return max(candidates, key=lambda l: l.price) if candidates else None


def collect_intermediate_m15_references(
    direction: Side,
    entry_price: float,
    target_price: float,
    levels: list[LiquidityLevel],
    now_utc: int,
) -> list[dict[str, Any]]:
    """Registra pivotes M15 individuales entre entrada y objetivo como referencias estructurales informativas."""
    refs: list[dict[str, Any]] = []
    for l in levels:
        if l.category != "M15_STRUCTURE" or not _is_valid_active_target(l, now_utc):
            continue
        if direction == Side.BUY and l.direction_side == "HIGH" and entry_price < l.price < target_price:
            refs.append({"level_id": l.level_id, "level_type": l.level_type, "price": l.price, "category": l.category})
        elif direction == Side.SELL and l.direction_side == "LOW" and target_price < l.price < entry_price:
            refs.append({"level_id": l.level_id, "level_type": l.level_type, "price": l.price, "category": l.category})
    refs.sort(key=lambda r: float(r["price"]), reverse=(direction == Side.SELL))
    return refs


@dataclass
class TradePlan:
    approved: bool
    reason: str
    symbol: str
    direction: Side
    entry_price: float
    sl_price: float
    tp_price: float
    target_level: LiquidityLevel | None
    volume: float
    risk_usd: float
    reserved_risk_usd: float
    gross_tp_usd: float
    net_tp_usd: float
    expected_rr: float
    commission_usd: float
    slippage_reserve_usd: float
    estimated_swap_usd: float
    spread_ticks: float
    margin_required_usd: float
    swap_is_estimate: bool
    rejection_code: str = ""
    available_liquidity_rr: float = 0.0
    tp_method: str = "FIXED_4R"
    tp_limit_price: float | None = None
    swap_usd: float = 0.0
    sl_before_margin: float | None = None
    sl_audit: dict[str, Any] = field(default_factory=dict)
    intermediate_structural_refs: list[dict[str, Any]] = field(default_factory=list)


def _solve_fixed_rr_tp_price(
    *,
    gw: MT5Gateway,
    spec: SymbolSpec,
    order_type: int,
    is_buy: bool,
    volume: float,
    base_entry: float,
    target_rr: float,
    reserved_risk_usd: float,
    commission_usd: float,
    swap_est_usd: float,
) -> float | None:
    """Calcula el precio TP normalizado exacto que garantiza >= target_rr R neto."""
    tick = spec.trade_tick_size
    if tick <= 0 or volume <= 0:
        return None
    tv_p = spec.trade_tick_value_profit if spec.trade_tick_value_profit > 0 else spec.trade_tick_value
    if tv_p <= 0:
        return None

    needed_gross = (target_rr * reserved_risk_usd) + commission_usd + swap_est_usd
    needed_ticks = math.ceil(needed_gross / (tv_p * volume))
    if needed_ticks < 1:
        needed_ticks = 1
    raw_tp = base_entry + (needed_ticks * tick if is_buy else -needed_ticks * tick)
    tp_cand = round(snap_price(raw_tp, tick, up=is_buy), spec.digits)

    def net_at(px: float) -> float | None:
        g = gw.calc_profit(order_type, spec.broker_symbol, volume, base_entry, px)
        if g is None or not math.isfinite(g):
            return None
        return g - commission_usd - swap_est_usd

    target_net = (target_rr * reserved_risk_usd) - 1e-6
    # Ajustar hacia arriba si falta algún redondeo del broker
    for _ in range(12):
        nv = net_at(tp_cand)
        if nv is None:
            return None
        if nv >= target_net:
            break
        tp_cand = round(tp_cand + (tick if is_buy else -tick), spec.digits)

    # Ajustar hacia abajo 1 tick mientras siga cumpliendo target_rr para fijar exactamente el 4R más cercano
    for _ in range(4):
        step_back = round(tp_cand - (tick if is_buy else -tick), spec.digits)
        if (is_buy and step_back <= base_entry) or ((not is_buy) and step_back >= base_entry):
            break
        nv_back = net_at(step_back)
        if nv_back is not None and nv_back >= target_net:
            tp_cand = step_back
        else:
            break

    return tp_cand


def evaluate_trade_plan(
    gw: MT5Gateway,
    cfg: dict[str, Any],
    spec: SymbolSpec,
    quote: QuoteTick,
    direction: Side,
    sl_price_raw: float,
    levels: list[LiquidityLevel],
    free_margin_usd: float,
    risk_budget_for_trade_usd: float,
    now_utc: int,
    sl_audit: dict[str, Any] | None = None,
) -> TradePlan:
    """Evalúa viabilidad económica, lotaje, espacio hacia liquidez real y fija TP operativo exacto en 4R neto."""
    ex_cfg = cfg["execution"]
    risk_cfg = cfg["risk"]
    min_rr = float(risk_cfg["min_net_rr"])
    target_rr = float(risk_cfg.get("fixed_target_rr", min_rr))
    tick = spec.trade_tick_size

    is_buy = direction == Side.BUY
    order_type = 0 if is_buy else 1  # MT5 ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1
    entry_price = snap_price(quote.ask if is_buy else quote.bid, tick, up=is_buy)
    sl_price = snap_price(sl_price_raw, tick, up=not is_buy)
    spread = quote.ask - quote.bid
    spread_ticks = round(spread / tick, 2) if tick > 0 else 0.0
    audit_dict = dict(sl_audit or {})

    def reject(
        msg: str,
        code: RejectionCode,
        target: LiquidityLevel | None = None,
        tp_p: float = 0.0,
        avail_rr: float = 0.0,
        tp_lim: float | None = None,
    ) -> TradePlan:
        return TradePlan(
            approved=False,
            reason=msg,
            symbol=spec.symbol,
            direction=direction,
            entry_price=entry_price,
            sl_price=sl_price,
            tp_price=tp_p,
            target_level=target,
            volume=0.0,
            risk_usd=0.0,
            reserved_risk_usd=0.0,
            gross_tp_usd=0.0,
            net_tp_usd=0.0,
            expected_rr=0.0,
            commission_usd=0.0,
            slippage_reserve_usd=0.0,
            estimated_swap_usd=0.0,
            spread_ticks=spread_ticks,
            margin_required_usd=0.0,
            swap_is_estimate=False,
            rejection_code=code.value,
            available_liquidity_rr=avail_rr,
            tp_method="FIXED_4R",
            tp_limit_price=tp_lim,
            swap_usd=0.0,
            sl_before_margin=audit_dict.get("sl_before_margin"),
            sl_audit=audit_dict,
        )

    if quote.bid <= 0 or quote.ask <= quote.bid or tick <= 0:
        return reject("Cotización inválida o spread negativo", RejectionCode.FEED_STALE)

    sl_dist = abs(entry_price - sl_price)
    if sl_dist <= 0 or (is_buy and sl_price >= quote.bid) or (not is_buy and sl_price <= quote.ask):
        return reject("SL estructural inválido respecto al precio ejecutable", RejectionCode.EXECUTION_ERROR)

    max_spread_ticks = int(ex_cfg["max_spread_ticks"][spec.symbol])
    if spread_ticks > max_spread_ticks:
        return reject(
            f"Spread excesivo ({spread_ticks} ticks > máximo {max_spread_ticks} ticks)",
            RejectionCode.SPREAD_TOO_HIGH,
        )

    max_spread_frac = float(ex_cfg["max_spread_fraction_of_sl"])
    if spread / sl_dist > max_spread_frac:
        return reject(
            f"Spread supera el {max_spread_frac * 100:.0f}% de la distancia al SL",
            RejectionCode.SPREAD_TOO_HIGH,
        )

    min_stop_dist = max(spec.trade_stops_level, spec.trade_freeze_level) * spec.point
    actual_stop_dist = (quote.bid - sl_price) if is_buy else (sl_price - quote.ask)
    if actual_stop_dist <= min_stop_dist + 1e-12:
        return reject(
            f"Distancia al SL ({actual_stop_dist:.5f}) inferior al mínimo del broker ({min_stop_dist:.5f})",
            RejectionCode.EXECUTION_ERROR,
        )

    # 1) Seleccionar objetivo de liquidez principal MÁS CERCANO (nunca saltar nivel intermedio)
    target = select_nearest_liquidity_target(direction, entry_price, levels, now_utc)
    if target is None:
        return reject("Sin nivel objetivo de liquidez verificable en la dirección de la operación", RejectionCode.NO_VALID_TARGET)

    interm_refs = collect_intermediate_m15_references(direction, entry_price, target.price, levels, now_utc)
    tp_margin = int(ex_cfg["tp_margin_ticks"]) * tick
    tp_cap_raw = (target.price - tp_margin) if is_buy else (target.price + tp_margin)
    liquidity_tp_cap = round(snap_price(tp_cap_raw, tick, up=not is_buy), spec.digits)

    if (is_buy and liquidity_tp_cap <= entry_price) or (not is_buy and liquidity_tp_cap >= entry_price):
        return reject(
            "El objetivo de liquidez no deja margen técnico positivo respecto a la entrada",
            RejectionCode.INSUFFICIENT_TARGET_SPACE,
            target,
            liquidity_tp_cap,
            tp_lim=liquidity_tp_cap,
        )

    # 2) Calcular riesgo unitario (1.0 lote) usando funciones reales del broker + costos
    slip_ticks = int(ex_cfg["slippage_buffer_ticks"][spec.symbol])
    slip_price_delta = slip_ticks * tick
    worst_entry = snap_price(entry_price + (slip_price_delta if is_buy else -slip_price_delta), tick, up=is_buy)

    unit_live_loss = gw.calc_profit(order_type, spec.broker_symbol, 1.0, entry_price, sl_price)
    unit_worst_loss = gw.calc_profit(order_type, spec.broker_symbol, 1.0, worst_entry, sl_price)
    unit_cap_gain = gw.calc_profit(order_type, spec.broker_symbol, 1.0, worst_entry, liquidity_tp_cap)
    if (
        unit_live_loss is None
        or unit_worst_loss is None
        or unit_cap_gain is None
        or not all(math.isfinite(v) for v in (unit_live_loss, unit_worst_loss, unit_cap_gain))
        or unit_live_loss >= 0
        or unit_worst_loss >= 0
        or unit_cap_gain <= 0
    ):
        return reject("Fallo al calcular P/L unitario con el broker", RejectionCode.EXECUTION_ERROR, target, liquidity_tp_cap, tp_lim=liquidity_tp_cap)

    comm_per_lot = float(ex_cfg["commission_round_trip_per_lot"][spec.symbol])
    swap_days = int(ex_cfg.get("predictable_swap_days", 0))
    raw_swap_rate = spec.swap_long if is_buy else spec.swap_short
    swap_per_lot = 0.0
    swap_is_estimate = swap_days > 0
    if swap_days > 0 and raw_swap_rate < 0:
        if spec.swap_mode == 1 and spec.trade_tick_size > 0:
            tick_per_point = spec.point / spec.trade_tick_size
            swap_per_lot = abs(raw_swap_rate) * tick_per_point * spec.trade_tick_value * swap_days
        else:
            swap_per_lot = abs(raw_swap_rate) * swap_days

    unit_worst_cost = -unit_worst_loss + comm_per_lot + swap_per_lot
    if unit_worst_cost <= 0:
        return reject("Costo de riesgo unitario inválido", RejectionCode.EXECUTION_ERROR, target, liquidity_tp_cap, tp_lim=liquidity_tp_cap)

    max_allowed_risk = min(float(risk_cfg["max_risk_per_trade_usd"]), risk_budget_for_trade_usd)
    raw_volume = min(spec.volume_max, max_allowed_risk / unit_worst_cost)
    volume = snap_volume_down(raw_volume, spec.volume_step)
    if volume < spec.volume_min:
        return reject(
            f"Volumen mínimo ({spec.volume_min}) supera el riesgo autorizado (USD {max_allowed_risk:.2f}; mínimo costaría USD {unit_worst_cost * spec.volume_min:.2f})",
            RejectionCode.MINIMUM_VOLUME_EXCEEDS_RISK,
            target,
            liquidity_tp_cap,
            tp_lim=liquidity_tp_cap,
        )

    # 3) Calcular riesgo exacto y espacio disponible hasta la liquidez objetivo más cercana
    actual_loss = gw.calc_profit(order_type, spec.broker_symbol, volume, entry_price, sl_price)
    worst_loss = gw.calc_profit(order_type, spec.broker_symbol, volume, worst_entry, sl_price)
    cap_worst_gain = gw.calc_profit(order_type, spec.broker_symbol, volume, worst_entry, liquidity_tp_cap)
    if (
        actual_loss is None
        or worst_loss is None
        or cap_worst_gain is None
        or actual_loss >= 0
        or worst_loss >= 0
        or cap_worst_gain <= 0
    ):
        return reject("Fallo en cálculo final de beneficio/riesgo del broker", RejectionCode.EXECUTION_ERROR, target, liquidity_tp_cap, tp_lim=liquidity_tp_cap)

    commission_usd = round(comm_per_lot * volume, 4)
    swap_est_usd = round(swap_per_lot * volume, 4)
    slippage_reserve_usd = round(max(0.0, (-worst_loss) - (-actual_loss)), 4)

    risk_live_usd = round(-actual_loss + commission_usd + swap_est_usd, 4)
    reserved_risk_usd = round(-worst_loss + commission_usd + swap_est_usd, 4)

    if reserved_risk_usd > max_allowed_risk + 1e-6:
        return reject(
            f"Riesgo reservado (USD {reserved_risk_usd:.2f}) excede límite disponible (USD {max_allowed_risk:.2f})",
            RejectionCode.RISK_BUDGET_EXHAUSTED,
            target,
            liquidity_tp_cap,
            tp_lim=liquidity_tp_cap,
        )
    if reserved_risk_usd <= 0:
        return reject("Riesgo reservado calculado <= 0", RejectionCode.EXECUTION_ERROR, target, liquidity_tp_cap, tp_lim=liquidity_tp_cap)

    avail_net_usd = round(cap_worst_gain - commission_usd - swap_est_usd, 4)
    available_liquidity_rr = round(avail_net_usd / reserved_risk_usd, 4)
    if available_liquidity_rr + 1e-6 < target_rr:
        rej_code = RejectionCode.INSUFFICIENT_TARGET_SPACE if available_liquidity_rr < target_rr - 0.25 else RejectionCode.RR_BELOW_4
        return reject(
            f"Espacio insuficiente hasta {target.level_type} en {target.price}: RR disponible {available_liquidity_rr:.2f}R < {target_rr:.2f}R requerido",
            rej_code,
            target,
            liquidity_tp_cap,
            avail_rr=available_liquidity_rr,
            tp_lim=liquidity_tp_cap,
        )

    # 4) Fijar TP operativo EXACTAMENTE en 4R neto (no extender nunca hasta la liquidez lejana)
    tp_price = _solve_fixed_rr_tp_price(
        gw=gw,
        spec=spec,
        order_type=order_type,
        is_buy=is_buy,
        volume=volume,
        base_entry=worst_entry,
        target_rr=target_rr,
        reserved_risk_usd=reserved_risk_usd,
        commission_usd=commission_usd,
        swap_est_usd=swap_est_usd,
    )
    if tp_price is None:
        return reject("No se pudo resolver el precio de TP fijo 4R", RejectionCode.EXECUTION_ERROR, target, liquidity_tp_cap, avail_rr=available_liquidity_rr, tp_lim=liquidity_tp_cap)

    # Verificar que el redondeo no cruce ni invada el nivel objetivo de liquidez
    if (is_buy and tp_price > liquidity_tp_cap + 1e-12) or (not is_buy and tp_price < liquidity_tp_cap - 1e-12):
        return reject(
            f"TP 4R ({tp_price}) invadiría el objetivo intermedio {target.level_type} ({liquidity_tp_cap})",
            RejectionCode.INSUFFICIENT_TARGET_SPACE,
            target,
            tp_price,
            avail_rr=available_liquidity_rr,
            tp_lim=liquidity_tp_cap,
        )

    tp_dist_from_quote = (tp_price - quote.bid) if is_buy else (quote.ask - tp_price)
    if tp_dist_from_quote <= min_stop_dist + 1e-12:
        return reject("Distancia al TP inferior al mínimo permitido por el broker", RejectionCode.EXECUTION_ERROR, target, tp_price, avail_rr=available_liquidity_rr, tp_lim=liquidity_tp_cap)

    actual_gain = gw.calc_profit(order_type, spec.broker_symbol, volume, entry_price, tp_price)
    worst_gain = gw.calc_profit(order_type, spec.broker_symbol, volume, worst_entry, tp_price)
    if actual_gain is None or worst_gain is None or actual_gain <= 0 or worst_gain <= 0:
        return reject("Fallo verificando TP fijo 4R", RejectionCode.EXECUTION_ERROR, target, tp_price, avail_rr=available_liquidity_rr, tp_lim=liquidity_tp_cap)

    net_tp_worst_usd = round(worst_gain - commission_usd - swap_est_usd, 4)
    net_tp_live_usd = round(actual_gain - commission_usd - swap_est_usd, 4)
    expected_rr = round(net_tp_worst_usd / reserved_risk_usd, 4)
    if expected_rr + 1e-6 < min_rr:
        return reject(
            f"RR neto calculado ({expected_rr:.2f}R) inferior al mínimo {min_rr:.2f}R",
            RejectionCode.RR_BELOW_4,
            target,
            tp_price,
            avail_rr=available_liquidity_rr,
            tp_lim=liquidity_tp_cap,
        )

    margin_req = gw.calc_margin(order_type, spec.broker_symbol, volume, entry_price)
    if margin_req is None or not math.isfinite(margin_req):
        return reject("No se pudo calcular el margen requerido con el broker", RejectionCode.EXECUTION_ERROR, target, tp_price, avail_rr=available_liquidity_rr, tp_lim=liquidity_tp_cap)
    if margin_req > free_margin_usd * 0.85:
        return reject(
            f"Margen libre insuficiente (requiere USD {margin_req:.2f}, libre USD {free_margin_usd:.2f})",
            RejectionCode.RISK_BUDGET_EXHAUSTED,
            target,
            tp_price,
            avail_rr=available_liquidity_rr,
            tp_lim=liquidity_tp_cap,
        )

    return TradePlan(
        approved=True,
        reason=(
            f"TP fijo {target_rr:.1f}R validado (espacio hasta {target.level_type} {target.price}: {available_liquidity_rr:.2f}R): "
            f"vol={volume}, riesgo=USD {risk_live_usd:.2f} (reserva USD {reserved_risk_usd:.2f}), "
            f"TP neto=USD {net_tp_live_usd:.2f}, RR neto={expected_rr:.2f}R"
        ),
        symbol=spec.symbol,
        direction=direction,
        entry_price=entry_price,
        sl_price=sl_price,
        tp_price=tp_price,
        target_level=target,
        volume=volume,
        risk_usd=risk_live_usd,
        reserved_risk_usd=reserved_risk_usd,
        gross_tp_usd=round(actual_gain, 4),
        net_tp_usd=net_tp_worst_usd,
        expected_rr=expected_rr,
        commission_usd=commission_usd,
        slippage_reserve_usd=slippage_reserve_usd,
        estimated_swap_usd=swap_est_usd,
        spread_ticks=spread_ticks,
        margin_required_usd=round(margin_req, 2),
        swap_is_estimate=swap_is_estimate,
        rejection_code="",
        available_liquidity_rr=available_liquidity_rr,
        tp_method="FIXED_4R",
        tp_limit_price=liquidity_tp_cap,
        swap_usd=swap_est_usd,
        sl_before_margin=audit_dict.get("sl_before_margin"),
        sl_audit=audit_dict,
        intermediate_structural_refs=interm_refs,
    )


def evaluate_smc_trade_plan(
    gw: MT5Gateway,
    cfg: dict[str, Any],
    spec: SymbolSpec,
    quote: QuoteTick,
    direction: Side,
    entry_limit_price_raw: float,
    sl_price_raw: float,
    levels: list[LiquidityLevel],
    free_margin_usd: float,
    risk_budget_for_trade_usd: float,
    now_utc: int,
    sl_audit: dict[str, Any] | None = None,
) -> TradePlan:
    """Evalúa plan SMC con orden LIMIT en retroceso y TP ESTRUCTURAL (mínimo 2.0R neto, sin forzar 4R)."""
    ex_cfg = cfg["execution"]
    risk_cfg = cfg["risk"]
    smc_cfg = cfg.get("strategy_smc") or {}
    min_rr = float(smc_cfg.get("min_net_rr", 2.0))
    tick = spec.trade_tick_size

    is_buy = direction == Side.BUY
    order_type = 2 if is_buy else 3  # ORDER_TYPE_BUY_LIMIT / SELL_LIMIT
    calc_order_type = 0 if is_buy else 1
    entry_price = snap_price(entry_limit_price_raw, tick, up=not is_buy)
    sl_price = snap_price(sl_price_raw, tick, up=not is_buy)
    spread = quote.ask - quote.bid
    spread_ticks = round(spread / tick, 2) if tick > 0 else 0.0
    audit_dict = dict(sl_audit or {})

    def reject(
        msg: str,
        code: RejectionCode,
        target: LiquidityLevel | None = None,
        tp_p: float = 0.0,
        avail_rr: float = 0.0,
        tp_lim: float | None = None,
    ) -> TradePlan:
        return TradePlan(
            approved=False,
            reason=msg,
            symbol=spec.symbol,
            direction=direction,
            entry_price=entry_price,
            sl_price=sl_price,
            tp_price=tp_p,
            target_level=target,
            volume=0.0,
            risk_usd=0.0,
            reserved_risk_usd=0.0,
            gross_tp_usd=0.0,
            net_tp_usd=0.0,
            expected_rr=0.0,
            commission_usd=0.0,
            slippage_reserve_usd=0.0,
            estimated_swap_usd=0.0,
            spread_ticks=spread_ticks,
            margin_required_usd=0.0,
            swap_is_estimate=False,
            rejection_code=code.value,
            available_liquidity_rr=avail_rr,
            tp_method="STRUCTURAL_SMC",
            tp_limit_price=tp_lim,
            swap_usd=0.0,
            sl_before_margin=audit_dict.get("sl_before_margin"),
            sl_audit=audit_dict,
        )

    if quote.bid <= 0 or quote.ask <= quote.bid or tick <= 0:
        return reject("Cotización inválida o spread negativo", RejectionCode.FEED_STALE)

    # Verificar que la orden limit es realmente pasiva (no perseguir ni emitir tras pasar el retroceso)
    if (is_buy and entry_price >= quote.ask - 1e-12) or ((not is_buy) and entry_price <= quote.bid + 1e-12):
        return reject(
            f"Precio limit ({entry_price}) ya cruzado respecto a cotización actual ({quote.bid}/{quote.ask})",
            RejectionCode.LIMIT_PRICE_ALREADY_CROSSED,
        )

    sl_dist = abs(entry_price - sl_price)
    if sl_dist <= 0 or (is_buy and sl_price >= entry_price) or ((not is_buy) and sl_price <= entry_price):
        return reject("SL estructural inválido respecto a entrada limit", RejectionCode.EXECUTION_ERROR)

    max_spread_ticks = int(ex_cfg["max_spread_ticks"][spec.symbol])
    if spread_ticks > max_spread_ticks:
        return reject(f"Spread excesivo ({spread_ticks} > {max_spread_ticks} ticks)", RejectionCode.SPREAD_TOO_HIGH)
    max_spread_frac = float(ex_cfg["max_spread_fraction_of_sl"])
    if spread / sl_dist > max_spread_frac:
        return reject(f"Spread supera el {max_spread_frac * 100:.0f}% del SL limit", RejectionCode.SPREAD_TOO_HIGH)

    min_stop_dist = max(spec.trade_stops_level, spec.trade_freeze_level) * spec.point
    if sl_dist <= min_stop_dist + 1e-12:
        return reject(f"Distancia al SL ({sl_dist:.5f}) inferior al mínimo del broker ({min_stop_dist:.5f})", RejectionCode.EXECUTION_ERROR)

    # Seleccionar el PRIMER objetivo de liquidez externa disponible (Draw on Liquidity)
    target = select_smc_structural_target(direction, entry_price, levels, now_utc)
    if target is None:
        return reject("Sin liquidez externa objetivo disponible para SMC", RejectionCode.NO_VALID_TARGET)

    interm_refs = collect_intermediate_m15_references(direction, entry_price, target.price, levels, now_utc)
    tp_margin = int(ex_cfg["tp_margin_ticks"]) * tick
    tp_raw = (target.price - tp_margin) if is_buy else (target.price + tp_margin)
    tp_price = round(snap_price(tp_raw, tick, up=not is_buy), spec.digits)
    if (is_buy and tp_price <= entry_price + min_stop_dist) or ((not is_buy) and tp_price >= entry_price - min_stop_dist):
        return reject("Objetivo estructural demasiado cercano a la entrada limit", RejectionCode.INSUFFICIENT_TARGET_SPACE, target, tp_price)
    if (is_buy and quote.bid >= tp_price - 1e-12) or (not is_buy and quote.ask <= tp_price + 1e-12):
        return reject("El TP estructural ya fue alcanzado antes de emitir la orden limit", RejectionCode.TARGET_LIQUIDITY_CONSUMED, target, tp_price)

    unit_loss = gw.calc_profit(calc_order_type, spec.broker_symbol, 1.0, entry_price, sl_price)
    unit_gain = gw.calc_profit(calc_order_type, spec.broker_symbol, 1.0, entry_price, tp_price)
    if unit_loss is None or unit_gain is None or unit_loss >= 0 or unit_gain <= 0:
        return reject("Fallo al calcular P/L unitario SMC", RejectionCode.EXECUTION_ERROR, target, tp_price)

    comm_per_lot = float(ex_cfg["commission_round_trip_per_lot"][spec.symbol])
    swap_days = int(ex_cfg.get("predictable_swap_days", 0))
    raw_swap_rate = spec.swap_long if is_buy else spec.swap_short
    swap_per_lot = 0.0
    swap_is_estimate = swap_days > 0
    if swap_days > 0 and raw_swap_rate < 0:
        if spec.swap_mode == 1 and spec.trade_tick_size > 0:
            swap_per_lot = abs(raw_swap_rate) * (spec.point / spec.trade_tick_size) * spec.trade_tick_value * swap_days
        else:
            swap_per_lot = abs(raw_swap_rate) * swap_days

    unit_risk_cost = -unit_loss + comm_per_lot + swap_per_lot
    max_allowed_risk = min(float(risk_cfg["max_risk_per_trade_usd"]), risk_budget_for_trade_usd)
    raw_volume = min(spec.volume_max, max_allowed_risk / max(unit_risk_cost, 1e-9))
    volume = snap_volume_down(raw_volume, spec.volume_step)
    if volume < spec.volume_min:
        return reject(
            f"Volumen mínimo ({spec.volume_min}) supera riesgo autorizado (USD {max_allowed_risk:.2f})",
            RejectionCode.MINIMUM_VOLUME_EXCEEDS_RISK,
            target,
            tp_price,
        )

    actual_loss = gw.calc_profit(calc_order_type, spec.broker_symbol, volume, entry_price, sl_price)
    actual_gain = gw.calc_profit(calc_order_type, spec.broker_symbol, volume, entry_price, tp_price)
    if actual_loss is None or actual_gain is None or actual_loss >= 0 or actual_gain <= 0:
        return reject("Fallo en cálculo final de beneficio/riesgo SMC", RejectionCode.EXECUTION_ERROR, target, tp_price)

    commission_usd = round(comm_per_lot * volume, 4)
    swap_est_usd = round(swap_per_lot * volume, 4)
    reserved_risk_usd = round(-actual_loss + commission_usd + swap_est_usd, 4)
    net_tp_usd = round(actual_gain - commission_usd - swap_est_usd, 4)
    if reserved_risk_usd > max_allowed_risk + 1e-6:
        return reject(
            f"Riesgo reservado USD {reserved_risk_usd:.2f} supera límite USD {max_allowed_risk:.2f}",
            RejectionCode.RISK_BUDGET_EXHAUSTED,
            target,
            tp_price,
        )
    expected_rr = round(net_tp_usd / max(reserved_risk_usd, 1e-9), 4)
    if expected_rr + 1e-6 < min_rr:
        return reject(
            f"RR neto estructural ({expected_rr:.2f}R) hasta {target.level_type} ({target.price}) inferior al mínimo {min_rr:.2f}R",
            RejectionCode.RR_BELOW_2,
            target,
            tp_price,
            avail_rr=expected_rr,
            tp_lim=tp_price,
        )

    margin_req = gw.calc_margin(order_type, spec.broker_symbol, volume, entry_price)
    if margin_req is None or margin_req > free_margin_usd * 0.85:
        return reject(
            f"Margen insuficiente para orden limit SMC ({margin_req})",
            RejectionCode.RISK_BUDGET_EXHAUSTED,
            target,
            tp_price,
        )

    return TradePlan(
        approved=True,
        reason=(
            f"SMC TP estructural en {target.level_type} ({tp_price}): "
            f"vol={volume}, riesgo=USD {reserved_risk_usd:.2f}, TP neto=USD {net_tp_usd:.2f}, RR neto={expected_rr:.2f}R"
        ),
        symbol=spec.symbol,
        direction=direction,
        entry_price=entry_price,
        sl_price=sl_price,
        tp_price=tp_price,
        target_level=target,
        volume=volume,
        risk_usd=reserved_risk_usd,
        reserved_risk_usd=reserved_risk_usd,
        gross_tp_usd=round(actual_gain, 4),
        net_tp_usd=net_tp_usd,
        expected_rr=expected_rr,
        commission_usd=commission_usd,
        slippage_reserve_usd=0.0,
        estimated_swap_usd=swap_est_usd,
        spread_ticks=spread_ticks,
        margin_required_usd=round(margin_req, 2),
        swap_is_estimate=swap_is_estimate,
        rejection_code="",
        available_liquidity_rr=expected_rr,
        tp_method="STRUCTURAL_SMC",
        tp_limit_price=tp_price,
        swap_usd=swap_est_usd,
        sl_before_margin=audit_dict.get("sl_before_margin"),
        sl_audit=audit_dict,
        intermediate_structural_refs=interm_refs,
    )


@dataclass
class BudgetSnapshot:
    arg_date: str
    daily_budget_usd: float
    realized_losses_today_usd: float
    realized_net_today_usd: float
    open_reserved_risk_usd: float
    pending_reserved_risk_usd: float
    budget_used_usd: float
    budget_remaining_usd: float
    open_positions_total: int
    open_positions_by_modality: dict[str, int]
    correlated_gold_exposure_usd: float
    pending_orders_total: int = 0
    pending_orders_by_modality: dict[str, int] = field(default_factory=dict)
    total_active_exposures: int = 0


class RiskBudgetManager:
    """Gestiona atómicamente el presupuesto diario (00:00 ART), exposición y prioridad alternada V1/V2."""

    def __init__(self, db: Database, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.db = db
        self.cfg = cfg
        self.clock: Clock = clock or db.clock

    def get_budget_snapshot(self, now_utc: int) -> BudgetSnapshot:
        day_start, day_end, arg_date = arg_day_bounds(datetime.fromtimestamp(now_utc, tz=UTC))
        daily_budget = float(self.cfg["risk"]["daily_loss_budget_usd"])

        closed_today = self.db.query_all(
            "SELECT net_pnl FROM positions WHERE status='CLOSED' AND close_time_utc >= ? AND close_time_utc < ?",
            (day_start, day_end),
        )
        # Las ganancias realizadas NO restablecen pérdidas previas del día
        realized_losses = sum(max(0.0, -float(r["net_pnl"])) for r in closed_today)
        realized_net = sum(float(r["net_pnl"]) for r in closed_today)

        open_pos = self.db.query_all(
            "SELECT modality, symbol, risk_usd FROM positions WHERE status='OPEN'"
        )
        open_reserved = sum(float(r["risk_usd"]) for r in open_pos)
        by_mod = {m.value: 0 for m in ModalityId}
        gold_exp = 0.0
        for r in open_pos:
            mod = str(r["modality"])
            by_mod[mod] = by_mod.get(mod, 0) + 1
            if r["symbol"] == "XAUUSD":
                gold_exp += float(r["risk_usd"])

        pending_res = self.db.query_all(
            "SELECT modality, amount_usd FROM risk_reservations WHERE status='PENDING'"
        )
        pending_usd = sum(float(r["amount_usd"]) for r in pending_res)
        pend_by_mod = {m.value: 0 for m in ModalityId}
        for pr in pending_res:
            pm = str(pr["modality"])
            pend_by_mod[pm] = pend_by_mod.get(pm, 0) + 1

        used = round(realized_losses + open_reserved + pending_usd, 4)
        remaining = round(max(0.0, daily_budget - used), 4)
        total_active = len(open_pos) + len(pending_res)

        return BudgetSnapshot(
            arg_date=arg_date,
            daily_budget_usd=daily_budget,
            realized_losses_today_usd=round(realized_losses, 4),
            realized_net_today_usd=round(realized_net, 4),
            open_reserved_risk_usd=round(open_reserved, 4),
            pending_reserved_risk_usd=round(pending_usd, 4),
            budget_used_usd=used,
            budget_remaining_usd=remaining,
            open_positions_total=len(open_pos),
            open_positions_by_modality=by_mod,
            correlated_gold_exposure_usd=round(gold_exp, 4),
            pending_orders_total=len(pending_res),
            pending_orders_by_modality=pend_by_mod,
            total_active_exposures=total_active,
        )

    def max_available_for_new_trade(self, snap: BudgetSnapshot, modality: str, equity_usd: float) -> tuple[bool, float, str]:
        risk_cfg = self.cfg["risk"]
        if equity_usd < float(risk_cfg["min_equity_usd"]):
            return False, 0.0, f"Equidad (USD {equity_usd:.2f}) inferior al mínimo configurado (USD {risk_cfg['min_equity_usd']:.2f})"
        active_tot = snap.open_positions_total + int(getattr(snap, "pending_orders_total", 0))
        if active_tot >= int(risk_cfg["max_positions_total"]):
            return False, 0.0, "Límite global de 3 exposiciones simultáneas (abiertas + pendientes) alcanzado"
        mod_tot = snap.open_positions_by_modality.get(modality, 0) + int(getattr(snap, "pending_orders_by_modality", {}).get(modality, 0))
        if mod_tot >= int(risk_cfg["max_positions_per_modality"]):
            return False, 0.0, f"La modalidad {modality} ya tiene 1 exposición activa (abierta o limit pendiente)"
        max_exp = float(risk_cfg["max_simultaneous_exposure_usd"])
        exp_rem = max_exp - (snap.open_reserved_risk_usd + snap.pending_reserved_risk_usd)
        avail = min(float(risk_cfg["max_risk_per_trade_usd"]), snap.budget_remaining_usd, max(0.0, exp_rem))
        if avail <= 0.0:
            return False, 0.0, f"Presupuesto diario o exposición máxima agotada (restante USD {snap.budget_remaining_usd:.2f})"
        return True, round(avail, 4), "Presupuesto disponible"

    def try_reserve_atomic(
        self,
        modality: str,
        setup_id: str,
        symbol: str,
        amount_usd: float,
        equity_usd: float,
        now_utc: int,
    ) -> tuple[bool, str | None, str]:
        """Comprueba límites y reserva presupuesto atómicamente dentro de una transacción IMMEDIATE."""
        day_start, day_end, _ = arg_day_bounds(datetime.fromtimestamp(now_utc, tz=UTC))
        risk_cfg = self.cfg["risk"]
        daily_budget = float(risk_cfg["daily_loss_budget_usd"])
        max_exp = float(risk_cfg["max_simultaneous_exposure_usd"])

        with self.db.transaction(immediate=True) as conn:
            if equity_usd < float(risk_cfg["min_equity_usd"]):
                return False, None, "Equidad por debajo del mínimo configurado"

            closed_rows = conn.execute(
                "SELECT net_pnl FROM positions WHERE status='CLOSED' AND close_time_utc >= ? AND close_time_utc < ?",
                (day_start, day_end),
            ).fetchall()
            realized_losses = sum(max(0.0, -float(r["net_pnl"])) for r in closed_rows)

            open_rows = conn.execute(
                "SELECT modality, risk_usd FROM positions WHERE status='OPEN'"
            ).fetchall()
            pend_rows = conn.execute(
                "SELECT modality, amount_usd FROM risk_reservations WHERE status='PENDING'"
            ).fetchall()
            if (len(open_rows) + len(pend_rows)) >= int(risk_cfg["max_positions_total"]):
                return False, None, "Límite global de 3 exposiciones simultáneas (abiertas + órdenes pendientes) alcanzado"
            if any(r["modality"] == modality for r in open_rows):
                return False, None, f"{modality} ya posee una posición abierta"
            if any(r["modality"] == modality for r in pend_rows):
                return False, None, f"{modality} ya tiene una orden pendiente/en tránsito"

            open_risk = sum(float(r["risk_usd"]) for r in open_rows)
            pend_risk = sum(float(r["amount_usd"]) for r in pend_rows)
            simultaneous = open_risk + pend_risk

            if simultaneous + amount_usd > max_exp + 1e-6:
                return False, None, f"Supera exposición simultánea máxima (USD {max_exp:.2f})"
            if realized_losses + simultaneous + amount_usd > daily_budget + 1e-6:
                return False, None, f"Supera presupuesto diario global (USD {daily_budget:.2f})"

            res_id = f"RES-{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO risk_reservations(reservation_id, modality, setup_id, symbol, amount_usd, status, created_utc)
                VALUES(?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (res_id, modality, setup_id, symbol, amount_usd, self.clock.iso_now()),
            )
            return True, res_id, "Reserva atómica confirmada"

    def release_reservation(self, reservation_id: str, new_status: str = "RELEASED", position_id: int | None = None) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                UPDATE risk_reservations
                SET status = ?, position_id = COALESCE(?, position_id), released_utc = ?
                WHERE reservation_id = ?
                """,
                (new_status, position_id, self.clock.iso_now(), reservation_id),
            )

    def order_gold_modalities_by_priority(self, candidates: list[ModalityId]) -> list[ModalityId]:
        """Aplica política determinista de prioridad alternada cuando V1 y V2 compiten por presupuesto."""
        if len(candidates) <= 1:
            return candidates
        with self.db.transaction(immediate=True) as conn:
            row = conn.execute("SELECT priority_next_gold FROM engine_state WHERE id=1").fetchone()
            first = row["priority_next_gold"] if row else ModalityId.GOLD_LIQUIDITY_TREND.value
            if first == ModalityId.GOLD_LIQUIDITY_FREE.value:
                ordered = [ModalityId.GOLD_LIQUIDITY_FREE, ModalityId.GOLD_LIQUIDITY_TREND]
                next_val = ModalityId.GOLD_LIQUIDITY_TREND.value
            else:
                ordered = [ModalityId.GOLD_LIQUIDITY_TREND, ModalityId.GOLD_LIQUIDITY_FREE]
                next_val = ModalityId.GOLD_LIQUIDITY_FREE.value
            conn.execute("UPDATE engine_state SET priority_next_gold = ? WHERE id=1", (next_val,))
            return [m for m in ordered if m in candidates]
