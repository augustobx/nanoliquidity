"""Motor A (V1.2): XAUUSD Liquidity Hunter — Liquidez relevante (PDH/PDL, Sesiones, M15, EQH/EQL) -> Barrido o Rechazo -> Confirmación M1 directa."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from .clock import Clock, RealClock
from .liquidity import classify_h1_structure, evaluate_causal_sweep
from .models import (
    Bar,
    ENGINE_VERSION,
    H1StructureSnapshot,
    LevelStatus,
    LiquidityLevel,
    ModalityId,
    Pivot,
    RejectionCode,
    SetupState,
    Side,
    StructureBias,
)
from .time_utils import is_xauusd_active_session_session_name


@dataclass
class LiquidityTransition:
    ts_utc: str
    symbol: str
    modality: str
    setup_id: str
    from_state: str
    to_state: str
    reason: str
    candles: list[dict[str, Any]]
    prices: dict[str, Any]
    decision_data: dict[str, Any]
    rejection_code: str = ""


@dataclass
class LiquiditySetup:
    setup_id: str
    symbol: str
    direction: Side
    state: SetupState
    source_level: LiquidityLevel
    sweep_bar: Bar  # Vela M1 donde inició el barrido o rechazo
    sweep_extreme: float
    mss_level: float  # Precio de ruptura requerido (high/low de vela reclaim/rechazo)
    mss_pivot_time: int
    reclaim_deadline_bar_time: int
    setup_type: str = "LIQUIDITY_SWEEP"  # LIQUIDITY_SWEEP | LIQUIDITY_REJECTION
    cross_kind: str = "NORMAL_CROSS"
    wick_ratio: float | None = None
    reclaim_bar: Bar | None = None
    mss_deadline_bar_time: int | None = None
    mss_bar: Bar | None = None
    mss_confirmed_at_utc: int | None = None
    retest_deadline_utc: int | None = None
    confirmation_deadline_utc: int | None = None
    had_candidate_structure: bool = False
    retest_bar: Bar | None = None
    trigger_bar: Bar | None = None
    confirmation_pivot: Pivot | None = None
    sl_price: float | None = None
    sl_audit: dict[str, Any] = field(default_factory=dict)
    shared_key: str = ""
    human_status: str = ""
    invalid_reason: str = ""
    rejection_code: str = ""
    last_processed_m5_time: int = 0
    last_processed_m1_time: int = 0
    created_utc: str = ""
    updated_utc: str = ""
    transitions: list[LiquidityTransition] = field(default_factory=list)


@dataclass
class SharedLiquiditySignal:
    setup_id: str
    shared_key: str
    symbol: str
    direction: Side
    source_level: LiquidityLevel
    sweep_bar: Bar
    sweep_extreme: float
    reclaim_bar: Bar
    mss_level: float
    mss_bar: Bar
    trigger_bar: Bar
    sl_price: float
    h1_snapshot: H1StructureSnapshot
    session_name: str
    human_reason: str
    setup_type: str = "LIQUIDITY_SWEEP"
    wick_ratio: float | None = None
    confirmation_pivot: Pivot | None = None
    cross_kind: str = "NORMAL_CROSS"
    sl_audit: dict[str, Any] = field(default_factory=dict)


def check_h1_filter(modality: ModalityId, direction: Side, h1_bias: StructureBias) -> tuple[bool, str]:
    """Aplica el filtro direccional H1 exclusivamente para V1 GOLD_LIQUIDITY_TREND (sin asimetrías BUY/SELL)."""
    if modality == ModalityId.GOLD_LIQUIDITY_FREE:
        return True, f"V2 sin filtro direccional H1 (contexto registrado: {h1_bias.value})"
    if h1_bias == StructureBias.INDETERMINATE:
        return False, "V1 bloqueada: estructura H1 indeterminada por datos o pivotes insuficientes"
    if h1_bias == StructureBias.SIDEWAYS:
        return False, "V1 bloqueada: estructura H1 lateral (solo opera en tendencia confirmada)"
    if direction == Side.BUY and h1_bias != StructureBias.BULLISH:
        return False, "V1 bloqueada: setup BUY rechazado porque estructura H1 es BAJISTA"
    if direction == Side.SELL and h1_bias != StructureBias.BEARISH:
        return False, "V1 bloqueada: setup SELL rechazado porque estructura H1 es ALCISTA"
    return True, f"V1 alineada con estructura H1 {h1_bias.value}"


class LiquidityHunterEngine:
    """Motor único V1.2 para XAUUSD: barridos y rechazos directos confirmados en M1 (sin pivotes/retesteos redundantes)."""

    def __init__(self, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.clock: Clock = clock or RealClock()
        self.active_setups: dict[str, LiquiditySetup] = {}
        self.consumed_level_ids: set[str] = set()
        self.emitted_shared_keys: set[str] = set()
        self.last_m1_time: int = 0
        self.last_m5_time: int = 0
        self._cached_h1: tuple[int, H1StructureSnapshot] | None = None

    def _compute_sl_with_audit(
        self,
        direction: Side,
        extreme_price: float,
        tick_size: float,
        observed_spread_px: float = 0.0,
        setup_type: str = "LIQUIDITY_SWEEP",
    ) -> tuple[float, dict[str, Any]]:
        buf_ticks = int(self.cfg["execution"]["sl_buffer_ticks"])
        buf_px = buf_ticks * tick_size
        spread_adj = max(0.0, float(observed_spread_px)) if direction == Side.SELL else 0.0
        total_margin = buf_px + spread_adj
        raw = extreme_price - total_margin if direction == Side.BUY else extreme_price + total_margin
        steps = round(raw / tick_size) if tick_size > 0 else raw
        sl_final = round((steps * tick_size) if tick_size > 0 else raw, 8)
        label_src = "barrido" if setup_type == "LIQUIDITY_SWEEP" else "rechazo"
        audit = {
            "basis": "ASK_SPREAD_PLUS_BUFFER" if direction == Side.SELL else "BID_DIRECT_BUFFER",
            "setup_type": setup_type,
            "extreme_origin": extreme_price,
            "sweep_extreme_bid": extreme_price,
            "spread_added": round(spread_adj, 6),
            "buffer_ticks": buf_ticks,
            "margin_applied": round(total_margin, 6),
            "sl_before_margin": extreme_price,
            "sl_final": sl_final,
            "sl_justification": (
                f"SL estructural detrás del extremo del {label_src} ({extreme_price}) + {buf_ticks} tick(s)"
                + (f" + spread Ask ({spread_adj:.4f})" if spread_adj > 0 else "")
            ),
        }
        return sl_final, audit

    def _transition(
        self,
        setup: LiquiditySetup,
        new_state: SetupState,
        reason: str,
        candles: list[Bar] | None = None,
        prices: dict[str, Any] | None = None,
        decision_data: dict[str, Any] | None = None,
        ts_utc: str | None = None,
        rejection_code: str = "",
    ) -> LiquidityTransition:
        now_iso = ts_utc or self.clock.iso_now()
        if rejection_code:
            setup.rejection_code = rejection_code
        tr = LiquidityTransition(
            ts_utc=now_iso,
            symbol=setup.symbol,
            modality="SHARED_GOLD_LIQUIDITY",
            setup_id=setup.setup_id,
            from_state=setup.state.value,
            to_state=new_state.value,
            reason=reason,
            candles=[
                {
                    "tf": c.timeframe,
                    "open_time": c.open_time,
                    "close_time": c.close_time,
                    "o": c.open,
                    "h": c.high,
                    "l": c.low,
                    "c": c.close,
                }
                for c in (candles or [])
            ],
            prices=prices or {},
            decision_data={**(decision_data or {}), "setup_type": setup.setup_type},
            rejection_code=rejection_code,
        )
        setup.state = new_state
        setup.human_status = reason
        setup.updated_utc = now_iso
        setup.transitions.append(tr)
        return tr

    @staticmethod
    def _set_level_status(lvl: LiquidityLevel, status: LevelStatus, ts_utc: int, reason: str = "") -> None:
        lvl.status = status
        if status == LevelStatus.CONSUMED:
            lvl.consumed_at_utc = ts_utc
        elif status == LevelStatus.INVALIDATED:
            lvl.invalidated_at_utc = ts_utc
        elif status == LevelStatus.EXPIRED:
            lvl.expired_at_utc = ts_utc
        elif status == LevelStatus.SWEPT:
            lvl.swept_at_utc = ts_utc
        elif status == LevelStatus.TOUCHED:
            lvl.reached_at_utc = ts_utc
        if reason:
            lvl.invalidation_reason = reason

    @staticmethod
    def _has_active_setup_on_level(active_setups: dict[str, LiquiditySetup], level_id: str) -> bool:
        return any(
            s.source_level.level_id == level_id
            and s.state not in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.READY_TO_EXECUTE, SetupState.POSITION_CLOSED)
            for s in active_setups.values()
        )

    def process_closed_bars(
        self,
        m5_bars: list[Bar],
        m1_bars: list[Bar],
        h1_bars: list[Bar],
        levels: list[LiquidityLevel],
        tick_size: float,
        now_utc: int,
        observed_spread_px: float = 0.0,
    ) -> tuple[list[SharedLiquiditySignal], list[LiquidityTransition], H1StructureSnapshot]:
        """Procesa velas M1 cerradas cronológicamente bajo reglas V1.2 de barrido o rechazo directo."""
        sl_cfg = self.cfg["strategy_liquidity"]
        reclaim_max_m1 = int(sl_cfg.get("reclaim_max_m1_bars", 3))
        confirm_max_m1 = int(sl_cfg.get("confirmation_max_m1_bars", 3))
        wick_ratio_min = float(sl_cfg.get("rejection_min_wick_ratio", 0.50))
        touch_tol = int(self.cfg["execution"]["retest_tolerance_ticks"]) * tick_size

        closed_m1 = [b for b in m1_bars if b.close_time <= now_utc]
        closed_h1 = [b for b in h1_bars if b.close_time <= now_utc]

        if len(closed_m1) > 1 and closed_m1[0].open_time > closed_m1[-1].open_time:
            closed_m1.sort(key=lambda x: x.open_time)
        if len(closed_h1) > 1 and closed_h1[0].open_time > closed_h1[-1].open_time:
            closed_h1.sort(key=lambda x: x.open_time)

        last_h1_close = closed_h1[-1].close_time if closed_h1 else 0
        if self._cached_h1 is not None and self._cached_h1[0] == last_h1_close and last_h1_close > 0:
            h1_snap = self._cached_h1[1]
        else:
            h1_snap = classify_h1_structure(
                closed_h1,
                as_of_utc=now_utc,
                left=int(sl_cfg["h1_pivot_left"]),
                right=int(sl_cfg["h1_pivot_right"]),
            )
            if last_h1_close > 0:
                self._cached_h1 = (last_h1_close, h1_snap)

        emitted_signals: list[SharedLiquiditySignal] = []
        transitions: list[LiquidityTransition] = []

        if self.last_m1_time == 0 and closed_m1:
            scan_start_m1 = closed_m1[-1].open_time
        else:
            scan_start_m1 = self.last_m1_time + 1

        earliest_active = min(
            (
                s.last_processed_m1_time + 1
                for s in self.active_setups.values()
                if s.state
                not in (
                    SetupState.SETUP_INVALIDATED,
                    SetupState.SETUP_EXPIRED,
                    SetupState.READY_TO_EXECUTE,
                    SetupState.VALIDATING_TRADE,
                    SetupState.POSITION_OPEN,
                    SetupState.POSITION_CLOSED,
                )
            ),
            default=scan_start_m1,
        )
        slice_from = min(scan_start_m1, earliest_active)

        for idx_m1, m1 in enumerate(closed_m1):
            if m1.open_time < slice_from:
                continue
            prev_m1 = closed_m1[idx_m1 - 1] if idx_m1 > 0 else None

            # 0) Vencimiento TTL de niveles M15 / Equal Highs-Lows y seguimiento de alejamiento de zona
            for lvl in levels:
                if lvl.expires_at_utc is not None and m1.open_time >= lvl.expires_at_utc:
                    if lvl.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED):
                        self._set_level_status(lvl, LevelStatus.EXPIRED, m1.open_time, RejectionCode.LEVEL_EXPIRED.value)
                    continue
                if lvl.available_from_utc > m1.open_time:
                    continue
                if lvl.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED):
                    zlo, zhi = lvl.effective_zone()
                    if lvl.direction_side == "LOW" and m1.close > zhi + touch_tol:
                        lvl.last_left_zone_at_utc = m1.close_time
                    elif lvl.direction_side == "HIGH" and m1.close < zlo - touch_tol:
                        lvl.last_left_zone_at_utc = m1.close_time

            # 1) Avanzar setups existentes (WAITING_RECLAIM -> WAITING_CONFIRMATION -> señal)
            for sid, setup in list(self.active_setups.items()):
                if setup.state in (
                    SetupState.SETUP_INVALIDATED,
                    SetupState.SETUP_EXPIRED,
                    SetupState.READY_TO_EXECUTE,
                    SetupState.VALIDATING_TRADE,
                    SetupState.POSITION_OPEN,
                    SetupState.POSITION_CLOSED,
                ):
                    continue
                if m1.open_time <= setup.last_processed_m1_time:
                    continue
                if m1.open_time > setup.sweep_bar.open_time:
                    setup.last_processed_m1_time = m1.open_time
                    sig = self._advance_setup_with_m1(
                        setup=setup,
                        m1=m1,
                        reclaim_max_m1=reclaim_max_m1,
                        confirm_max_m1=confirm_max_m1,
                        tick_size=tick_size,
                        observed_spread_px=observed_spread_px,
                        closed_h1=closed_h1,
                        transitions=transitions,
                    )
                    if sig is not None:
                        emitted_signals.append(sig)

            # 2) Detectar nuevos eventos en vela M1 recién cerrada (BARRIDO prioritario, si no RECHAZO)
            if m1.open_time >= scan_start_m1:
                new_sigs = self._detect_sweep_or_rejection_on_m1(
                    m1=m1,
                    prev_m1=prev_m1,
                    levels=levels,
                    tick_size=tick_size,
                    touch_tol=touch_tol,
                    wick_ratio_min=wick_ratio_min,
                    reclaim_max_m1=reclaim_max_m1,
                    confirm_max_m1=confirm_max_m1,
                    transitions=transitions,
                )
                emitted_signals.extend(new_sigs)

        if closed_m1:
            self.last_m1_time = max(self.last_m1_time, closed_m1[-1].open_time)
        if m5_bars:
            closed_m5 = [b for b in m5_bars if b.close_time <= now_utc]
            if closed_m5:
                self.last_m5_time = max(self.last_m5_time, closed_m5[-1].open_time)

        # Expiración por tiempo si la ventana venció sin que llegara una vela posterior (hueco / cierre)
        for setup in list(self.active_setups.values()):
            if setup.state == SetupState.WAITING_RECLAIM and now_utc >= setup.reclaim_deadline_bar_time + 60:
                setup.invalid_reason = RejectionCode.RECLAIM_TIMEOUT.value
                transitions.append(
                    self._transition(setup, SetupState.SETUP_EXPIRED, "Setup expirado por tiempo límite de recuperación M1.", rejection_code=RejectionCode.RECLAIM_TIMEOUT.value)
                )
            elif setup.state == SetupState.WAITING_CONFIRMATION and setup.confirmation_deadline_utc is not None and now_utc >= setup.confirmation_deadline_utc + 60:
                setup.invalid_reason = RejectionCode.CONFIRMATION_TIMEOUT.value
                transitions.append(
                    self._transition(setup, SetupState.SETUP_EXPIRED, "Setup expirado por tiempo límite de confirmación M1.", rejection_code=RejectionCode.CONFIRMATION_TIMEOUT.value)
                )

        return emitted_signals, transitions, h1_snap

    def _advance_setup_with_m1(
        self,
        *,
        setup: LiquiditySetup,
        m1: Bar,
        reclaim_max_m1: int,
        confirm_max_m1: int,
        tick_size: float,
        observed_spread_px: float,
        closed_h1: list[Bar],
        transitions: list[LiquidityTransition],
    ) -> SharedLiquiditySignal | None:
        zlo, zhi = setup.source_level.effective_zone()
        sweep_boundary = zlo if setup.direction == Side.BUY else zhi
        reject_boundary = zhi if setup.direction == Side.BUY else zlo
        active_boundary = sweep_boundary if setup.setup_type == "LIQUIDITY_SWEEP" else reject_boundary

        if setup.state == SetupState.WAITING_RECLAIM:
            # Actualizar extremo completo alcanzado durante la espera de recuperación (sin congelar antes de tiempo)
            if setup.direction == Side.BUY:
                setup.sweep_extreme = min(setup.sweep_extreme, m1.low)
                reclaimed = m1.close > sweep_boundary
            else:
                setup.sweep_extreme = max(setup.sweep_extreme, m1.high)
                reclaimed = m1.close < sweep_boundary

            if reclaimed:
                setup.reclaim_bar = m1
                req_lvl = m1.high if setup.direction == Side.BUY else m1.low
                setup.mss_level = req_lvl
                setup.confirmation_deadline_utc = m1.open_time + confirm_max_m1 * 60
                setup.retest_deadline_utc = setup.confirmation_deadline_utc
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.RECLAIM_CONFIRMED,
                        f"Recuperación M1 confirmada al cierre {m1.close} sobre {sweep_boundary}. Extremo estructural fijado en {setup.sweep_extreme}.",
                        candles=[m1],
                        prices={"reclaim_close": m1.close, "sweep_extreme": setup.sweep_extreme},
                    )
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_CONFIRMATION,
                        f"Esperando confirmación M1 {'alcista' if setup.direction == Side.BUY else 'bajista'} con cierre >/< {req_lvl} dentro de {confirm_max_m1} velas M1.",
                        candles=[m1],
                    )
                )
                return None

            if m1.open_time >= setup.reclaim_deadline_bar_time:
                setup.invalid_reason = RejectionCode.RECLAIM_TIMEOUT.value
                self._set_level_status(setup.source_level, LevelStatus.CONSUMED, m1.close_time, RejectionCode.RECLAIM_TIMEOUT.value)
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        f"Setup expirado: no hubo recuperación M1 dentro de {reclaim_max_m1} velas tras barrido.",
                        candles=[m1],
                        rejection_code=RejectionCode.RECLAIM_TIMEOUT.value,
                    )
                )
            return None

        if setup.state == SetupState.WAITING_CONFIRMATION:
            assert setup.reclaim_bar is not None
            # Invalidación si tras recuperar el nivel rompe nuevamente el extremo estructural antes de entrar
            if (setup.direction == Side.BUY and m1.low < setup.sweep_extreme - 1e-12) or (
                setup.direction == Side.SELL and m1.high > setup.sweep_extreme + 1e-12
            ):
                setup.invalid_reason = RejectionCode.SETUP_EXTREME_INVALIDATED.value
                self._set_level_status(setup.source_level, LevelStatus.CONSUMED, m1.close_time, RejectionCode.SETUP_EXTREME_INVALIDATED.value)
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_INVALIDATED,
                        f"Setup invalidado: el precio rompió el extremo estructural ({setup.sweep_extreme}) antes de confirmar.",
                        candles=[m1],
                        prices={"m1_low": m1.low, "m1_high": m1.high, "extreme": setup.sweep_extreme},
                        rejection_code=RejectionCode.SETUP_EXTREME_INVALIDATED.value,
                    )
                )
                return None

            deadline = setup.confirmation_deadline_utc or (setup.reclaim_bar.open_time + confirm_max_m1 * 60)
            req_lvl = setup.reclaim_bar.high if setup.direction == Side.BUY else setup.reclaim_bar.low
            if setup.direction == Side.BUY:
                confirm_ok = m1.close > m1.open and m1.close > req_lvl and m1.close > active_boundary
            else:
                confirm_ok = m1.close < m1.open and m1.close < req_lvl and m1.close < active_boundary

            if confirm_ok:
                setup.mss_bar = m1
                setup.mss_confirmed_at_utc = m1.close_time
                setup.trigger_bar = m1
                spread_est = observed_spread_px if observed_spread_px > 0 else (max(0, int(m1.spread)) * tick_size)
                sl_px, sl_audit = self._compute_sl_with_audit(
                    setup.direction,
                    setup.sweep_extreme,
                    tick_size,
                    spread_est,
                    setup_type=setup.setup_type,
                )
                setup.sl_price = sl_px
                setup.sl_audit = sl_audit
                self._set_level_status(setup.source_level, LevelStatus.CONSUMED, m1.close_time, f"CONSUMED_BY_{setup.setup_type}")
                self.consumed_level_ids.add(setup.source_level.level_id)

                transitions.append(
                    self._transition(
                        setup,
                        SetupState.CONFIRMATION_DETECTED,
                        f"Confirmación M1 directa ({setup.setup_type}) en cierre {m1.close} superando {req_lvl}.",
                        candles=[m1],
                        prices={"trigger_close": m1.close, "req_break": req_lvl, "sl": sl_px},
                        decision_data={"sl_audit": sl_audit, "engine_version": ENGINE_VERSION},
                    )
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.VALIDATING_TRADE,
                        f"Confirmación M1 completa en {m1.close} (SL {sl_px}). Validando TP fijo 4R y riesgo.",
                        candles=[m1],
                        prices={"trigger_close": m1.close, "sl": sl_px},
                    )
                )
                h1_at_confirm = classify_h1_structure(
                    closed_h1,
                    as_of_utc=m1.close_time,
                    left=int(self.cfg["strategy_liquidity"]["h1_pivot_left"]),
                    right=int(self.cfg["strategy_liquidity"]["h1_pivot_right"]),
                )
                lbls = "/".join(setup.source_level.merged_labels or [setup.source_level.level_type])
                tipo_txt = "Barrido" if setup.setup_type == "LIQUIDITY_SWEEP" else f"Rechazo ({round((setup.wick_ratio or 0)*100)}% mecha)"
                reason_txt = (
                    f"{tipo_txt} de {lbls} ({setup.source_level.price}), "
                    f"extremo {setup.sweep_extreme}, confirmación M1 directa en {m1.close}."
                )
                if setup.shared_key not in self.emitted_shared_keys:
                    self.emitted_shared_keys.add(setup.shared_key)
                    return SharedLiquiditySignal(
                        setup_id=setup.setup_id,
                        shared_key=setup.shared_key,
                        symbol=setup.symbol,
                        direction=setup.direction,
                        source_level=setup.source_level,
                        sweep_bar=setup.sweep_bar,
                        sweep_extreme=setup.sweep_extreme,
                        reclaim_bar=setup.reclaim_bar,
                        mss_level=req_lvl,
                        mss_bar=m1,
                        trigger_bar=m1,
                        sl_price=sl_px,
                        h1_snapshot=h1_at_confirm,
                        session_name=is_xauusd_active_session_session_name(m1.close_time),
                        human_reason=reason_txt,
                        setup_type=setup.setup_type,
                        wick_ratio=setup.wick_ratio,
                        cross_kind=setup.cross_kind,
                        sl_audit=sl_audit,
                    )
                return None

            if m1.open_time >= deadline:
                setup.invalid_reason = RejectionCode.CONFIRMATION_TIMEOUT.value
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        f"Setup expirado: venció la ventana de {confirm_max_m1} velas M1 sin confirmación direccional.",
                        candles=[m1],
                        rejection_code=RejectionCode.CONFIRMATION_TIMEOUT.value,
                    )
                )
        return None

    def _detect_sweep_or_rejection_on_m1(
        self,
        *,
        m1: Bar,
        prev_m1: Bar | None,
        levels: list[LiquidityLevel],
        tick_size: float,
        touch_tol: float,
        wick_ratio_min: float,
        reclaim_max_m1: int,
        confirm_max_m1: int,
        transitions: list[LiquidityTransition],
    ) -> list[SharedLiquiditySignal]:
        # Ordenar niveles priorizando categoría principal para nunca duplicar evento sobre niveles próximos
        cat_prio = {"DAILY": 4, "SESSION": 3, "M15_EQUAL_LEVELS": 2, "M15_STRUCTURE": 1}
        ordered_levels = sorted(levels, key=lambda lv: (-cat_prio.get(lv.category, 0), lv.available_from_utc))
        triggered_dirs_this_bar: set[tuple[str, int]] = set()

        for lvl in ordered_levels:
            if lvl.category not in cat_prio:
                continue
            if lvl.status not in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED):
                continue
            if lvl.level_id in self.consumed_level_ids:
                continue
            if lvl.available_from_utc > m1.open_time:
                continue
            if lvl.expires_at_utc is not None and m1.close_time >= lvl.expires_at_utc:
                continue
            if self._has_active_setup_on_level(self.active_setups, lvl.level_id):
                continue

            direction = Side.BUY if lvl.direction_side == "LOW" else Side.SELL
            dedup_bar_key = (direction.value, m1.open_time)
            if dedup_bar_key in triggered_dirs_this_bar:
                continue

            zlo, zhi = lvl.effective_zone()
            ev = evaluate_causal_sweep(lvl, m1, prev_m1, tick_size)

            if ev.cross_kind == "ALREADY_BEYOND":
                self._set_level_status(lvl, LevelStatus.CONSUMED, m1.close_time, RejectionCode.CROSS_NOT_CONFIRMED.value)
                self.consumed_level_ids.add(lvl.level_id)
                continue

            # Descartar gaps anómalos con discontinuidad real > 5 minutos sin vela previa contigua
            if ev.cross_kind == "GAP_THROUGH" and (prev_m1 is None or (m1.open_time - prev_m1.open_time) > 300):
                self._set_level_status(lvl, LevelStatus.CONSUMED, m1.close_time, RejectionCode.SWEEP_NOT_CONFIRMED.value)
                self.consumed_level_ids.add(lvl.level_id)
                continue

            lbls = "/".join(lvl.merged_labels or [lvl.level_type])
            now_iso = self.clock.iso_now()

            # A) LIQUIDITY_SWEEP (prioritario si hay penetración >= 1 tick del límite exterior)
            if ev.is_cross:
                sweep_bound = zlo if direction == Side.BUY else zhi
                reclaimed_same = (m1.close > sweep_bound) if direction == Side.BUY else (m1.close < sweep_bound)
                setup_id = f"LIQ-{m1.symbol}-{direction.value}-{m1.open_time}-{uuid.uuid4().hex[:6]}"
                shared_key = f"{m1.symbol}:{lvl.level_id}:{direction.value}:{m1.open_time}:SWEEP"

                self._set_level_status(lvl, LevelStatus.SWEPT, m1.close_time)
                lvl.associated_setups.append(setup_id)
                self.consumed_level_ids.add(lvl.level_id)
                triggered_dirs_this_bar.add(dedup_bar_key)

                setup = LiquiditySetup(
                    setup_id=setup_id,
                    symbol=m1.symbol,
                    direction=direction,
                    state=SetupState.WAITING_LIQUIDITY_SWEEP,
                    source_level=lvl,
                    sweep_bar=m1,
                    sweep_extreme=ev.extreme,
                    mss_level=sweep_bound,
                    mss_pivot_time=m1.open_time,
                    reclaim_deadline_bar_time=m1.open_time + reclaim_max_m1 * 60,
                    setup_type="LIQUIDITY_SWEEP",
                    cross_kind=ev.cross_kind,
                    shared_key=shared_key,
                    last_processed_m1_time=m1.open_time,
                    created_utc=now_iso,
                    updated_utc=now_iso,
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SWEEP_DETECTED,
                        f"Barrido M1 causal ({ev.cross_kind}) {direction.value} de {lbls} ({sweep_bound}) con extremo {ev.extreme}.",
                        candles=[m1],
                        prices={"level": sweep_bound, "sweep_extreme": ev.extreme},
                        decision_data={"level_id": lvl.level_id, "category": lvl.category, "cross_kind": ev.cross_kind, "engine_version": ENGINE_VERSION},
                    )
                )
                if reclaimed_same:
                    setup.reclaim_bar = m1
                    req_lvl = m1.high if direction == Side.BUY else m1.low
                    setup.mss_level = req_lvl
                    setup.confirmation_deadline_utc = m1.open_time + confirm_max_m1 * 60
                    setup.retest_deadline_utc = setup.confirmation_deadline_utc
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.RECLAIM_CONFIRMED,
                            f"Recuperación M1 inmediata al cierre {m1.close} sobre {sweep_bound}.",
                            candles=[m1],
                            prices={"reclaim_close": m1.close, "req_break": req_lvl},
                        )
                    )
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.WAITING_CONFIRMATION,
                            f"Esperando confirmación M1 {'alcista' if direction == Side.BUY else 'bajista'} en las próximas {confirm_max_m1} velas M1.",
                            candles=[m1],
                        )
                    )
                else:
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.WAITING_RECLAIM,
                            f"Esperando recuperación M1 de {lbls} dentro de {reclaim_max_m1} velas M1.",
                            candles=[m1],
                        )
                    )
                self.active_setups[setup_id] = setup
                continue

            # B) LIQUIDITY_REJECTION directa (solo si NO fue barrido, rango > 0, mecha >= 50% y aproximación válida)
            rng = m1.high - m1.low
            if rng <= 1e-12 or prev_m1 is None:
                continue

            # Si el nivel ya fue tocado antes, exigir que el precio haya abandonado previamente la zona antes de permitir nuevo rechazo
            if lvl.status == LevelStatus.TOUCHED and lvl.reached_at_utc is not None:
                if lvl.last_left_zone_at_utc is None or lvl.last_left_zone_at_utc <= lvl.reached_at_utc:
                    continue

            if direction == Side.BUY:
                first_bound = zhi
                touched = m1.low <= (first_bound + touch_tol) and m1.low >= (zlo - 1e-12)
                approached_valid = prev_m1.close > (first_bound - tick_size) or m1.open >= (first_bound - tick_size)
                closed_valid = m1.close > first_bound
                wick = min(m1.open, m1.close) - m1.low
            else:
                first_bound = zlo
                touched = m1.high >= (first_bound - touch_tol) and m1.high <= (zhi + 1e-12)
                approached_valid = prev_m1.close < (first_bound + tick_size) or m1.open <= (first_bound + tick_size)
                closed_valid = m1.close < first_bound
                wick = m1.high - max(m1.open, m1.close)

            if not touched or not approached_valid:
                continue

            self._set_level_status(lvl, LevelStatus.TOUCHED, m1.close_time)
            wick_ratio = max(0.0, wick / rng)
            if not closed_valid or wick_ratio + 1e-12 < wick_ratio_min:
                # Registrar intento descartado por mecha insuficiente si cerró del lado válido sin suficiente rechazo
                if closed_valid and wick_ratio + 1e-12 < wick_ratio_min:
                    rej_sid = f"REJ-FAIL-{m1.symbol}-{direction.value}-{m1.open_time}-{uuid.uuid4().hex[:6]}"
                    fail_setup = LiquiditySetup(
                        setup_id=rej_sid,
                        symbol=m1.symbol,
                        direction=direction,
                        state=SetupState.REJECTION_DETECTED,
                        source_level=lvl,
                        sweep_bar=m1,
                        sweep_extreme=m1.low if direction == Side.BUY else m1.high,
                        mss_level=first_bound,
                        mss_pivot_time=m1.open_time,
                        reclaim_deadline_bar_time=m1.open_time,
                        setup_type="LIQUIDITY_REJECTION",
                        wick_ratio=round(wick_ratio, 4),
                        invalid_reason=RejectionCode.REJECTION_WICK_TOO_SMALL.value,
                        rejection_code=RejectionCode.REJECTION_WICK_TOO_SMALL.value,
                        shared_key=f"{m1.symbol}:{lvl.level_id}:{direction.value}:{m1.open_time}:WICKFAIL",
                        last_processed_m1_time=m1.open_time,
                        created_utc=now_iso,
                        updated_utc=now_iso,
                    )
                    transitions.append(
                        self._transition(
                            fail_setup,
                            SetupState.SETUP_INVALIDATED,
                            f"Rechazo descartado en {lbls} ({first_bound}): mecha {wick_ratio*100:.1f}% < {wick_ratio_min*100:.0f}% requerido.",
                            candles=[m1],
                            prices={"wick_ratio": round(wick_ratio, 4), "min_wick_ratio": wick_ratio_min},
                            rejection_code=RejectionCode.REJECTION_WICK_TOO_SMALL.value,
                        )
                    )
                    self.active_setups[rej_sid] = fail_setup
                continue

            # Rechazo válido detectado! Esperar vela M1 de confirmación alcista/bajista
            extreme = m1.low if direction == Side.BUY else m1.high
            req_lvl = m1.high if direction == Side.BUY else m1.low
            setup_id = f"REJ-{m1.symbol}-{direction.value}-{m1.open_time}-{uuid.uuid4().hex[:6]}"
            shared_key = f"{m1.symbol}:{lvl.level_id}:{direction.value}:{m1.open_time}:REJECTION"
            lvl.associated_setups.append(setup_id)
            triggered_dirs_this_bar.add(dedup_bar_key)

            setup = LiquiditySetup(
                setup_id=setup_id,
                symbol=m1.symbol,
                direction=direction,
                state=SetupState.SCANNING,
                source_level=lvl,
                sweep_bar=m1,
                sweep_extreme=extreme,
                mss_level=req_lvl,
                mss_pivot_time=m1.open_time,
                reclaim_deadline_bar_time=m1.open_time,
                confirmation_deadline_utc=m1.open_time + confirm_max_m1 * 60,
                retest_deadline_utc=m1.open_time + confirm_max_m1 * 60,
                setup_type="LIQUIDITY_REJECTION",
                cross_kind="DIRECT_REJECTION",
                wick_ratio=round(wick_ratio, 4),
                reclaim_bar=m1,
                shared_key=shared_key,
                last_processed_m1_time=m1.open_time,
                created_utc=now_iso,
                updated_utc=now_iso,
            )
            transitions.append(
                self._transition(
                    setup,
                    SetupState.REJECTION_DETECTED,
                    f"Rechazo M1 de {lbls} ({first_bound}) con mecha de {wick_ratio*100:.1f}% y extremo en {extreme}.",
                    candles=[m1],
                    prices={"level": first_bound, "extreme": extreme, "wick_ratio": round(wick_ratio, 4)},
                    decision_data={"level_id": lvl.level_id, "category": lvl.category, "wick_ratio": round(wick_ratio, 4), "engine_version": ENGINE_VERSION},
                )
            )
            transitions.append(
                self._transition(
                    setup,
                    SetupState.WAITING_CONFIRMATION,
                    f"Esperando confirmación {'alcista' if direction == Side.BUY else 'bajista'} en las próximas {confirm_max_m1} velas M1 (ruptura de {req_lvl}).",
                    candles=[m1],
                )
            )
            self.active_setups[setup_id] = setup

        return []
