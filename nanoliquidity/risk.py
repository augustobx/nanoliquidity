"""Cálculo de lotaje, validación RR neto >= 4R y presupuesto diario atómico."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any

from .clock import Clock, RealClock
from .db import Database
from .models import LevelStatus, LiquidityLevel, ModalityId, QuoteTick, Side, SymbolSpec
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


def select_nearest_liquidity_target(
    direction: Side,
    entry_price: float,
    levels: list[LiquidityLevel],
    now_utc: int,
) -> LiquidityLevel | None:
    """Selecciona el nivel de liquidez principal MÁS CERCANO en la dirección de la operación.

    Está prohibido ignorar un nivel intermedio más cercano para justificar artificialmente 4R.
    """
    if direction == Side.BUY:
        candidates = [
            l
            for l in levels
            if l.direction_side == "HIGH"
            and l.status == LevelStatus.AVAILABLE
            and l.available_from_utc <= now_utc
            and l.price > entry_price
        ]
        return min(candidates, key=lambda l: l.price) if candidates else None

    candidates = [
        l
        for l in levels
        if l.direction_side == "LOW"
        and l.status == LevelStatus.AVAILABLE
        and l.available_from_utc <= now_utc
        and l.price < entry_price
    ]
    return max(candidates, key=lambda l: l.price) if candidates else None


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
) -> TradePlan:
    """Evalúa viabilidad económica, lotaje, target de liquidez real y RR neto mínimo 4R."""
    ex_cfg = cfg["execution"]
    risk_cfg = cfg["risk"]
    min_rr = float(risk_cfg["min_net_rr"])
    tick = spec.trade_tick_size

    is_buy = direction == Side.BUY
    order_type = 0 if is_buy else 1  # MT5 ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1
    entry_price = snap_price(quote.ask if is_buy else quote.bid, tick, up=is_buy)
    sl_price = snap_price(sl_price_raw, tick, up=not is_buy)
    spread = quote.ask - quote.bid
    spread_ticks = round(spread / tick, 2) if tick > 0 else 0.0

    def reject(msg: str, target: LiquidityLevel | None = None, tp_p: float = 0.0) -> TradePlan:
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
        )

    if quote.bid <= 0 or quote.ask <= quote.bid or tick <= 0:
        return reject("Cotización inválida o spread negativo")

    sl_dist = abs(entry_price - sl_price)
    if sl_dist <= 0 or (is_buy and sl_price >= quote.bid) or (not is_buy and sl_price <= quote.ask):
        return reject("SL estructural inválido respecto al precio ejecutable")

    max_spread_ticks = int(ex_cfg["max_spread_ticks"][spec.symbol])
    if spread_ticks > max_spread_ticks:
        return reject(f"Spread excesivo ({spread_ticks} ticks > máximo {max_spread_ticks} ticks)")

    max_spread_frac = float(ex_cfg["max_spread_fraction_of_sl"])
    if spread / sl_dist > max_spread_frac:
        return reject(f"Spread supera el {max_spread_frac * 100:.0f}% de la distancia al SL")

    min_stop_dist = max(spec.trade_stops_level, spec.trade_freeze_level) * spec.point
    actual_stop_dist = (quote.bid - sl_price) if is_buy else (sl_price - quote.ask)
    if actual_stop_dist <= min_stop_dist + 1e-12:
        return reject(f"Distancia al SL ({actual_stop_dist:.5f}) inferior al mínimo del broker ({min_stop_dist:.5f})")

    # 1) Seleccionar objetivo de liquidez real MÁS CERCANO antes de validar RR
    target = select_nearest_liquidity_target(direction, entry_price, levels, now_utc)
    if target is None:
        return reject("Sin nivel objetivo de liquidez verificable en la dirección de la operación")

    tp_margin = int(ex_cfg["tp_margin_ticks"]) * tick
    tp_raw = (target.price - tp_margin) if is_buy else (target.price + tp_margin)
    tp_price = snap_price(tp_raw, tick, up=not is_buy)

    if (is_buy and tp_price <= entry_price) or (not is_buy and tp_price >= entry_price):
        return reject("El objetivo de liquidez no deja margen técnico positivo respecto a la entrada", target, tp_price)

    tp_dist_from_quote = (tp_price - quote.bid) if is_buy else (quote.ask - tp_price)
    if tp_dist_from_quote <= min_stop_dist + 1e-12:
        return reject("Distancia al TP inferior al mínimo permitido por el broker", target, tp_price)

    # 2) Calcular riesgo unitario (1.0 lote) usando funciones reales del broker + costos
    slip_ticks = int(ex_cfg["slippage_buffer_ticks"][spec.symbol])
    slip_price_delta = slip_ticks * tick
    worst_entry = snap_price(entry_price + (slip_price_delta if is_buy else -slip_price_delta), tick, up=is_buy)

    unit_live_loss = gw.calc_profit(order_type, spec.broker_symbol, 1.0, entry_price, sl_price)
    unit_worst_loss = gw.calc_profit(order_type, spec.broker_symbol, 1.0, worst_entry, sl_price)
    unit_live_gain = gw.calc_profit(order_type, spec.broker_symbol, 1.0, entry_price, tp_price)
    if (
        unit_live_loss is None
        or unit_worst_loss is None
        or unit_live_gain is None
        or not all(math.isfinite(v) for v in (unit_live_loss, unit_worst_loss, unit_live_gain))
        or unit_live_loss >= 0
        or unit_worst_loss >= 0
        or unit_live_gain <= 0
    ):
        return reject("Fallo al calcular P/L unitario con el broker", target, tp_price)

    comm_per_lot = float(ex_cfg["commission_round_trip_per_lot"][spec.symbol])
    swap_days = int(ex_cfg.get("predictable_swap_days", 0))
    # Estimación conservadora de swap si swap_days > 0 y el swap es negativo
    raw_swap_rate = spec.swap_long if is_buy else spec.swap_short
    swap_per_lot = 0.0
    swap_is_estimate = swap_days > 0
    if swap_days > 0 and raw_swap_rate < 0:
        # En modo puntos (swap_mode=1) o moneda, aproximar usando tick_value si es puntos
        if spec.swap_mode == 1:
            swap_per_lot = abs(raw_swap_rate) * spec.trade_tick_value * swap_days
        else:
            swap_per_lot = abs(raw_swap_rate) * swap_days

    unit_worst_cost = -unit_worst_loss + comm_per_lot + swap_per_lot
    if unit_worst_cost <= 0:
        return reject("Costo de riesgo unitario inválido", target, tp_price)

    max_allowed_risk = min(float(risk_cfg["max_risk_per_trade_usd"]), risk_budget_for_trade_usd)
    raw_volume = min(spec.volume_max, max_allowed_risk / unit_worst_cost)
    volume = snap_volume_down(raw_volume, spec.volume_step)
    if volume < spec.volume_min:
        return reject(
            f"Volumen mínimo ({spec.volume_min}) supera el riesgo autorizado (USD {max_allowed_risk:.2f}; mínimo costaría USD {unit_worst_cost * spec.volume_min:.2f})",
            target,
            tp_price,
        )

    # 3) Calcular riesgo y beneficio exactos para el volumen redondeado
    actual_loss = gw.calc_profit(order_type, spec.broker_symbol, volume, entry_price, sl_price)
    worst_loss = gw.calc_profit(order_type, spec.broker_symbol, volume, worst_entry, sl_price)
    actual_gain = gw.calc_profit(order_type, spec.broker_symbol, volume, entry_price, tp_price)
    worst_gain = gw.calc_profit(order_type, spec.broker_symbol, volume, worst_entry, tp_price)
    if (
        actual_loss is None
        or worst_loss is None
        or actual_gain is None
        or worst_gain is None
        or actual_loss >= 0
        or worst_loss >= 0
        or actual_gain <= 0
    ):
        return reject("Fallo en cálculo final de beneficio/riesgo del broker", target, tp_price)

    commission_usd = round(comm_per_lot * volume, 4)
    swap_est_usd = round(swap_per_lot * volume, 4)
    slippage_reserve_usd = round(max(0.0, (-worst_loss) - (-actual_loss)), 4)

    risk_live_usd = round(-actual_loss + commission_usd + swap_est_usd, 4)
    reserved_risk_usd = round(-worst_loss + commission_usd + swap_est_usd, 4)
    net_tp_worst_usd = round(worst_gain - commission_usd - swap_est_usd, 4)
    net_tp_live_usd = round(actual_gain - commission_usd - swap_est_usd, 4)

    if reserved_risk_usd > max_allowed_risk + 1e-6:
        return reject(
            f"Riesgo reservado (USD {reserved_risk_usd:.2f}) excede límite disponible (USD {max_allowed_risk:.2f})",
            target,
            tp_price,
        )

    if reserved_risk_usd <= 0:
        return reject("Riesgo reservado calculado <= 0", target, tp_price)

    expected_rr = round(net_tp_worst_usd / reserved_risk_usd, 4)
    if expected_rr + 1e-6 < min_rr:
        return reject(
            f"RR neto insuficiente ({expected_rr:.2f}R < {min_rr:.2f}R mínimo hacia {target.level_type} en {target.price})",
            target,
            tp_price,
        )

    margin_req = gw.calc_margin(order_type, spec.broker_symbol, volume, entry_price)
    if margin_req is None or not math.isfinite(margin_req):
        return reject("No se pudo calcular el margen requerido con el broker", target, tp_price)
    if margin_req > free_margin_usd * 0.85:
        return reject(
            f"Margen libre insuficiente (requiere USD {margin_req:.2f}, libre USD {free_margin_usd:.2f})",
            target,
            tp_price,
        )

    return TradePlan(
        approved=True,
        reason=(
            f"Plan validado hacia {target.level_type} ({target.price}): vol={volume}, "
            f"riesgo=USD {risk_live_usd:.2f} (reserva USD {reserved_risk_usd:.2f}), "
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
            "SELECT amount_usd FROM risk_reservations WHERE status='PENDING'"
        )
        pending_usd = sum(float(r["amount_usd"]) for r in pending_res)

        used = round(realized_losses + open_reserved + pending_usd, 4)
        remaining = round(max(0.0, daily_budget - used), 4)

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
        )

    def max_available_for_new_trade(self, snap: BudgetSnapshot, modality: str, equity_usd: float) -> tuple[bool, float, str]:
        risk_cfg = self.cfg["risk"]
        if equity_usd < float(risk_cfg["min_equity_usd"]):
            return False, 0.0, f"Equidad (USD {equity_usd:.2f}) inferior al mínimo configurado (USD {risk_cfg['min_equity_usd']:.2f})"
        if snap.open_positions_total >= int(risk_cfg["max_positions_total"]):
            return False, 0.0, "Límite global de 3 posiciones simultáneas alcanzado"
        if snap.open_positions_by_modality.get(modality, 0) >= int(risk_cfg["max_positions_per_modality"]):
            return False, 0.0, f"La modalidad {modality} ya tiene 1 posición abierta"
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
            if len(open_rows) >= int(risk_cfg["max_positions_total"]):
                return False, None, "Límite global de posiciones simultáneas alcanzado"
            if any(r["modality"] == modality for r in open_rows):
                return False, None, f"{modality} ya posee una posición abierta"

            pend_rows = conn.execute(
                "SELECT modality, amount_usd FROM risk_reservations WHERE status='PENDING'"
            ).fetchall()
            if any(r["modality"] == modality for r in pend_rows):
                return False, None, f"{modality} ya tiene una orden en tránsito"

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
