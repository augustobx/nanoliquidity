"""Motor A: XAUUSD Liquidity Hunter (compartido por V1 GOLD_LIQUIDITY_TREND y V2 GOLD_LIQUIDITY_FREE)."""

from __future__ import annotations

import uuid
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any

from .clock import Clock, RealClock
from .liquidity import classify_h1_structure, detect_pivots
from .models import (
    Bar,
    H1StructureSnapshot,
    LevelStatus,
    LiquidityLevel,
    ModalityId,
    SetupState,
    Side,
    StructureBias,
)
from .time_utils import UTC, is_xauusd_active_session_session_name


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


@dataclass
class LiquiditySetup:
    setup_id: str
    symbol: str
    direction: Side
    state: SetupState
    source_level: LiquidityLevel
    sweep_bar: Bar
    sweep_extreme: float
    mss_level: float
    mss_pivot_time: int
    reclaim_deadline_bar_time: int
    reclaim_bar: Bar | None = None
    mss_deadline_bar_time: int | None = None
    mss_bar: Bar | None = None
    mss_confirmed_at_utc: int | None = None
    retest_deadline_utc: int | None = None
    retest_bar: Bar | None = None
    trigger_bar: Bar | None = None
    sl_price: float | None = None
    shared_key: str = ""
    human_status: str = ""
    invalid_reason: str = ""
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


def check_h1_filter(modality: ModalityId, direction: Side, h1_bias: StructureBias) -> tuple[bool, str]:
    """Aplica el filtro direccional H1 exclusivamente para V1 GOLD_LIQUIDITY_TREND."""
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
    """Motor único compartiendo detección de barrido, recuperación, MSS, retroceso y gatillo M1 para XAUUSD."""

    def __init__(self, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.clock: Clock = clock or RealClock()
        self.active_setups: dict[str, LiquiditySetup] = {}
        self.consumed_level_ids: set[str] = set()
        self.emitted_shared_keys: set[str] = set()
        self.last_m5_time: int = 0
        self._cached_h1: tuple[int, H1StructureSnapshot] | None = None
        self._cached_m5_pivots: tuple[int, list[Any]] | None = None

    def _sl_price(self, direction: Side, sweep_extreme: float, tick_size: float) -> float:
        buf = int(self.cfg["execution"]["sl_buffer_ticks"]) * tick_size
        raw = sweep_extreme - buf if direction == Side.BUY else sweep_extreme + buf
        # Redondeo al tick size fuera de la invalidación
        steps = round(raw / tick_size)
        return round(steps * tick_size, 8)

    def _transition(
        self,
        setup: LiquiditySetup,
        new_state: SetupState,
        reason: str,
        candles: list[Bar] | None = None,
        prices: dict[str, Any] | None = None,
        decision_data: dict[str, Any] | None = None,
        ts_utc: str | None = None,
    ) -> LiquidityTransition:
        now_iso = ts_utc or self.clock.iso_now()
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
            decision_data=decision_data or {},
        )
        setup.state = new_state
        setup.human_status = reason
        setup.updated_utc = now_iso
        setup.transitions.append(tr)
        return tr

    def _nearest_target_price(
        self, direction: Side, ref_price: float, levels: list[LiquidityLevel], now_utc: int
    ) -> LiquidityLevel | None:
        if direction == Side.BUY:
            cands = [
                l
                for l in levels
                if l.direction_side == "HIGH"
                and l.status == LevelStatus.AVAILABLE
                and l.available_from_utc <= now_utc
                and l.price > ref_price
            ]
            return min(cands, key=lambda l: l.price) if cands else None
        cands = [
            l
            for l in levels
            if l.direction_side == "LOW"
            and l.status == LevelStatus.AVAILABLE
            and l.available_from_utc <= now_utc
            and l.price < ref_price
        ]
        return max(cands, key=lambda l: l.price) if cands else None

    def process_closed_bars(
        self,
        m5_bars: list[Bar],
        m1_bars: list[Bar],
        h1_bars: list[Bar],
        levels: list[LiquidityLevel],
        tick_size: float,
        now_utc: int,
    ) -> tuple[list[SharedLiquiditySignal], list[LiquidityTransition], H1StructureSnapshot]:
        """Procesa velas cerradas cronológicamente y devuelve señales compartidas confirmadas y transiciones."""
        sl_cfg = self.cfg["strategy_liquidity"]
        ex_cfg = self.cfg["execution"]
        reclaim_max_bars = int(sl_cfg["reclaim_max_m5_bars"])
        mss_max_bars = int(sl_cfg["mss_max_m5_bars"])
        retest_win_sec = int(sl_cfg["retest_window_minutes"]) * 60
        retest_tol = int(ex_cfg["retest_tolerance_ticks"]) * tick_size

        closed_m5 = [b for b in m5_bars if b.close_time <= now_utc]
        closed_m1 = [b for b in m1_bars if b.close_time <= now_utc]
        closed_h1 = [b for b in h1_bars if b.close_time <= now_utc]

        # Asegurar orden cronológico si el proveedor no lo garantiza
        if len(closed_m5) > 1 and closed_m5[0].open_time > closed_m5[-1].open_time:
            closed_m5.sort(key=lambda x: x.open_time)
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

        last_m5_close = closed_m5[-1].close_time if closed_m5 else 0
        if self._cached_m5_pivots is not None and self._cached_m5_pivots[0] == last_m5_close and last_m5_close > 0:
            m5_pivots = self._cached_m5_pivots[1]
        else:
            m5_pivots = detect_pivots(
                closed_m5,
                left=int(sl_cfg["m5_pivot_left"]),
                right=int(sl_cfg["m5_pivot_right"]),
                as_of_utc=now_utc,
            )
            if last_m5_close > 0:
                self._cached_m5_pivots = (last_m5_close, m5_pivots)

        emitted_signals: list[SharedLiquiditySignal] = []
        transitions: list[LiquidityTransition] = []

        # Evaluar únicamente velas M5 nuevas o necesarias para setups activos (incremental O(1) por tick)
        if self.last_m5_time == 0 and closed_m5:
            scan_m5_start = closed_m5[-1].open_time
        else:
            scan_m5_start = self.last_m5_time + 1

        earliest_active_m5 = min(
            (
                s.last_processed_m5_time + 1
                for s in self.active_setups.values()
                if s.state
                not in (
                    SetupState.SETUP_INVALIDATED,
                    SetupState.SETUP_EXPIRED,
                    SetupState.READY_TO_EXECUTE,
                    SetupState.POSITION_OPEN,
                    SetupState.POSITION_CLOSED,
                )
            ),
            default=scan_m5_start,
        )
        slice_from_t = min(scan_m5_start, earliest_active_m5)
        m5_opens = [b.open_time for b in closed_m5]
        start_idx = bisect_right(m5_opens, slice_from_t - 1) if closed_m5 else 0

        for m5 in closed_m5[start_idx:]:
            # 1) Avanzar setups ya existentes hasta m5.close_time
            for sid, setup in list(self.active_setups.items()):
                if setup.state in (
                    SetupState.SETUP_INVALIDATED,
                    SetupState.SETUP_EXPIRED,
                    SetupState.READY_TO_EXECUTE,
                    SetupState.POSITION_OPEN,
                    SetupState.POSITION_CLOSED,
                ):
                    continue
                if m5.open_time <= setup.last_processed_m5_time:
                    continue
                if m5.open_time > setup.sweep_bar.open_time:
                    setup.last_processed_m5_time = m5.open_time
                    self._advance_setup_with_m5(
                        setup, m5, levels, reclaim_max_bars, mss_max_bars, retest_win_sec, transitions
                    )

            # 2) Detectar nuevos barridos solo en scan_m5
            if m5.open_time >= scan_m5_start:
                self._detect_new_sweeps(m5, levels, m5_pivots, tick_size, reclaim_max_bars, mss_max_bars, transitions)

        if closed_m5:
            self.last_m5_time = max(self.last_m5_time, closed_m5[-1].open_time)

        # 3) Procesar velas M1 cerradas para setups esperando retroceso/gatillo
        for sid, setup in list(self.active_setups.items()):
            if setup.state not in (
                SetupState.MSS_CONFIRMED,
                SetupState.WAITING_RETEST,
                SetupState.RETEST_DETECTED,
                SetupState.WAITING_TRIGGER,
            ):
                continue
            assert setup.mss_confirmed_at_utc is not None
            assert setup.retest_deadline_utc is not None

            if now_utc > setup.retest_deadline_utc:
                # Verificar si alguna vela M1 dentro de la ventana disparó antes de vencer
                in_win_m1 = [
                    b
                    for b in closed_m1
                    if b.close_time > setup.mss_confirmed_at_utc
                    and b.close_time <= setup.retest_deadline_utc
                    and b.open_time > setup.last_processed_m1_time
                ]
            else:
                in_win_m1 = [
                    b
                    for b in closed_m1
                    if b.close_time > setup.mss_confirmed_at_utc
                    and b.close_time <= setup.retest_deadline_utc
                    and b.open_time > setup.last_processed_m1_time
                ]

            for m1 in in_win_m1:
                setup.last_processed_m1_time = m1.open_time
                if setup.state in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.READY_TO_EXECUTE):
                    break

                # Invalidación por ruptura del extremo del barrido
                if setup.direction == Side.BUY and m1.low < setup.sweep_extreme:
                    setup.invalid_reason = "INVALIDACION_EXTREMO_BARRIDO"
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.SETUP_INVALIDATED,
                            f"Setup invalidado: vela M1 ({m1.low}) rompió el extremo del barrido ({setup.sweep_extreme}).",
                            candles=[m1],
                            prices={"m1_low": m1.low, "sweep_extreme": setup.sweep_extreme},
                        )
                    )
                    break
                if setup.direction == Side.SELL and m1.high > setup.sweep_extreme:
                    setup.invalid_reason = "INVALIDACION_EXTREMO_BARRIDO"
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.SETUP_INVALIDATED,
                            f"Setup invalidado: vela M1 ({m1.high}) rompió el extremo del barrido ({setup.sweep_extreme}).",
                            candles=[m1],
                            prices={"m1_high": m1.high, "sweep_extreme": setup.sweep_extreme},
                        )
                    )
                    break

                # Verificar si alcanzó liquidez objetivo antes de entrar
                target = self._nearest_target_price(setup.direction, setup.mss_level, levels, m1.close_time)
                if target is not None:
                    if (setup.direction == Side.BUY and m1.high >= target.price) or (
                        setup.direction == Side.SELL and m1.low <= target.price
                    ):
                        setup.invalid_reason = "OBJETIVO_ALCANZADO_ANTES_DE_ENTRAR"
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.SETUP_INVALIDATED,
                                f"Setup invalidado: el precio alcanzó el objetivo {target.level_type} ({target.price}) antes del gatillo.",
                                candles=[m1],
                                prices={"target_price": target.price},
                            )
                        )
                        break

                # Verificar toque del nivel estructural roto + gatillo M1
                if setup.direction == Side.BUY:
                    touched = m1.low <= setup.mss_level + retest_tol
                    closed_back = m1.close > setup.mss_level
                    bullish_body = m1.close > m1.open
                    valid_trigger = touched and closed_back and bullish_body and m1.low >= setup.sweep_extreme
                else:
                    touched = m1.high >= setup.mss_level - retest_tol
                    closed_back = m1.close < setup.mss_level
                    bullish_body = m1.close < m1.open
                    valid_trigger = touched and closed_back and bullish_body and m1.high <= setup.sweep_extreme

                if touched and not valid_trigger:
                    if setup.state == SetupState.WAITING_RETEST:
                        setup.retest_bar = m1
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.RETEST_DETECTED,
                                f"Retroceso detectado al nivel estructural {setup.mss_level}. Esperando vela M1 confirmada.",
                                candles=[m1],
                                prices={"mss_level": setup.mss_level, "m1_close": m1.close},
                            )
                        )
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.WAITING_TRIGGER,
                                f"Esperando cierre de vela M1 {'alcista' if setup.direction == Side.BUY else 'bajista'} sobre {setup.mss_level}.",
                                candles=[m1],
                            )
                        )
                elif valid_trigger:
                    setup.retest_bar = setup.retest_bar or m1
                    setup.trigger_bar = m1
                    setup.sl_price = self._sl_price(setup.direction, setup.sweep_extreme, tick_size)
                    if setup.shared_key not in self.emitted_shared_keys:
                        self.emitted_shared_keys.add(setup.shared_key)
                        assert setup.reclaim_bar is not None and setup.mss_bar is not None
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.VALIDATING_TRADE,
                                f"Gatillo M1 confirmado en {m1.close} sobre nivel {setup.mss_level}. Validando riesgo, RR neto >= 4R y noticias.",
                                candles=[m1],
                                prices={"trigger_close": m1.close, "sl": setup.sl_price, "mss_level": setup.mss_level},
                            )
                        )
                        h1_at_confirm = classify_h1_structure(
                            closed_h1,
                            as_of_utc=m1.close_time,
                            left=int(sl_cfg["h1_pivot_left"]),
                            right=int(sl_cfg["h1_pivot_right"]),
                        )
                        lbls = "/".join(setup.source_level.merged_labels or [setup.source_level.level_type])
                        reason_txt = (
                            f"Barrido de {lbls} ({setup.source_level.price}), recuperación M5, "
                            f"MSS en {setup.mss_level} y gatillo M1 en {m1.close}."
                        )
                        emitted_signals.append(
                            SharedLiquiditySignal(
                                setup_id=setup.setup_id,
                                shared_key=setup.shared_key,
                                symbol=setup.symbol,
                                direction=setup.direction,
                                source_level=setup.source_level,
                                sweep_bar=setup.sweep_bar,
                                sweep_extreme=setup.sweep_extreme,
                                reclaim_bar=setup.reclaim_bar,
                                mss_level=setup.mss_level,
                                mss_bar=setup.mss_bar,
                                trigger_bar=m1,
                                sl_price=setup.sl_price,
                                h1_snapshot=h1_at_confirm,
                                session_name=is_xauusd_active_session_session_name(m1.close_time),
                                human_reason=reason_txt,
                            )
                        )
                    break

            # Verificar vencimiento de ventana de retroceso (15 minutos)
            if (
                setup.state in (SetupState.WAITING_RETEST, SetupState.RETEST_DETECTED, SetupState.WAITING_TRIGGER)
                and now_utc > setup.retest_deadline_utc
            ):
                setup.invalid_reason = "RETROCESO_FUERA_DE_TIEMPO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        "Setup expirado: venció la ventana de 15 minutos para retroceso y gatillo M1.",
                    )
                )

        return emitted_signals, transitions, h1_snap

    def _detect_new_sweeps(
        self,
        m5: Bar,
        levels: list[LiquidityLevel],
        m5_pivots: list[Any],
        tick_size: float,
        reclaim_max_bars: int,
        mss_max_bars: int,
        transitions: list[LiquidityTransition],
    ) -> None:
        for lvl in levels:
            if lvl.status != LevelStatus.AVAILABLE or lvl.level_id in self.consumed_level_ids:
                continue
            if lvl.available_from_utc > m5.open_time:
                continue

            if lvl.direction_side == "LOW":
                direction = Side.BUY
                swept = m5.low <= lvl.price - tick_size
                reclaimed_same_bar = m5.close > lvl.price
                extreme = m5.low
                pivot_kind = "HIGH"
            else:
                direction = Side.SELL
                swept = m5.high >= lvl.price + tick_size
                reclaimed_same_bar = m5.close < lvl.price
                extreme = m5.high
                pivot_kind = "LOW"

            if not swept:
                continue

            # Buscar último pivote M5 confirmado estrictamente antes del barrido
            pre_pivots = [
                p for p in m5_pivots if p.kind == pivot_kind and p.confirmed_at_utc <= m5.open_time
            ]
            if not pre_pivots:
                # Marcar nivel como consumido y auditar descarte por ausencia de pivote estructural previo
                lvl.status = LevelStatus.INVALIDATED
                lvl.swept_at_utc = m5.close_time
                self.consumed_level_ids.add(lvl.level_id)
                continue

            mss_pivot = pre_pivots[-1]
            # Verificar que el pivote de MSS no esté ya roto al momento del barrido de manera incompatible
            setup_id = f"LIQ-{m5.symbol}-{direction.value}-{m5.open_time}-{uuid.uuid4().hex[:6]}"
            shared_key = f"{m5.symbol}:{lvl.level_id}:{direction.value}:{m5.open_time}"
            now_iso = self.clock.iso_now()

            lvl.status = LevelStatus.SWEPT
            lvl.swept_at_utc = m5.close_time
            lvl.associated_setups.append(setup_id)
            self.consumed_level_ids.add(lvl.level_id)

            setup = LiquiditySetup(
                setup_id=setup_id,
                symbol=m5.symbol,
                direction=direction,
                state=SetupState.WAITING_LIQUIDITY_SWEEP,
                source_level=lvl,
                sweep_bar=m5,
                sweep_extreme=extreme,
                mss_level=mss_pivot.price,
                mss_pivot_time=mss_pivot.bar_open_time,
                reclaim_deadline_bar_time=m5.open_time + reclaim_max_bars * 300,
                shared_key=shared_key,
                last_processed_m5_time=m5.open_time,
                created_utc=now_iso,
                updated_utc=now_iso,
            )
            lbls = "/".join(lvl.merged_labels or [lvl.level_type])
            transitions.append(
                self._transition(
                    setup,
                    SetupState.SWEEP_DETECTED,
                    f"Se detectó un barrido {direction.value} de {lbls} ({lvl.price}) con extremo en {extreme}.",
                    candles=[m5],
                    prices={"level": lvl.price, "sweep_extreme": extreme, "mss_target_pivot": mss_pivot.price},
                    decision_data={"level_id": lvl.level_id, "mss_pivot_confirmed_at": mss_pivot.confirmed_at_utc},
                )
            )
            if reclaimed_same_bar:
                setup.reclaim_bar = m5
                setup.mss_deadline_bar_time = m5.open_time + mss_max_bars * 300
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.RECLAIM_CONFIRMED,
                        f"El precio recuperó el nivel {lbls} ({lvl.price}) en la misma vela del barrido.",
                        candles=[m5],
                        prices={"reclaim_close": m5.close, "mss_level": setup.mss_level},
                    )
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_MSS,
                        f"Esperando cierre M5 por {'encima' if direction == Side.BUY else 'debajo'} del último pivote estructural confirmado ({setup.mss_level}).",
                        candles=[m5],
                    )
                )
            else:
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_RECLAIM,
                        f"Barrido detectado en {lbls} ({lvl.price}). Esperando vela M5 de recuperación dentro de las próximas {reclaim_max_bars} velas.",
                        candles=[m5],
                    )
                )
            self.active_setups[setup_id] = setup

    def _advance_setup_with_m5(
        self,
        setup: LiquiditySetup,
        m5: Bar,
        levels: list[LiquidityLevel],
        reclaim_max_bars: int,
        mss_max_bars: int,
        retest_win_sec: int,
        transitions: list[LiquidityTransition],
    ) -> None:
        lvl_price = setup.source_level.price
        lbls = "/".join(setup.source_level.merged_labels or [setup.source_level.level_type])

        if setup.state == SetupState.WAITING_RECLAIM:
            # Actualizar extremo del barrido mientras aún no se recupera
            if setup.direction == Side.BUY:
                setup.sweep_extreme = min(setup.sweep_extreme, m5.low)
                reclaimed = m5.close > lvl_price
            else:
                setup.sweep_extreme = max(setup.sweep_extreme, m5.high)
                reclaimed = m5.close < lvl_price

            if reclaimed:
                setup.reclaim_bar = m5
                setup.mss_deadline_bar_time = m5.open_time + mss_max_bars * 300
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.RECLAIM_CONFIRMED,
                        f"Recuperación confirmada de {lbls} ({lvl_price}) en vela M5 cierre {m5.close}. Extremo del barrido fijado en {setup.sweep_extreme}.",
                        candles=[m5],
                        prices={"reclaim_close": m5.close, "sweep_extreme": setup.sweep_extreme},
                    )
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_MSS,
                        f"Esperando cierre M5 por {'encima' if setup.direction == Side.BUY else 'debajo'} de {setup.mss_level} para confirmar MSS (máximo {mss_max_bars} velas).",
                        candles=[m5],
                    )
                )
            elif m5.open_time >= setup.reclaim_deadline_bar_time:
                setup.invalid_reason = "RECUPERACION_FUERA_DE_TIEMPO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        f"Setup expirado: no hubo recuperación M5 de {lbls} dentro de las {reclaim_max_bars} velas permitidas.",
                        candles=[m5],
                    )
                )
            return

        if setup.state == SetupState.WAITING_MSS:
            assert setup.mss_deadline_bar_time is not None
            # Si se rompe nuevamente el extremo del barrido tras recuperar, invalidar
            if setup.direction == Side.BUY and m5.low < setup.sweep_extreme:
                setup.invalid_reason = "INVALIDACION_EXTREMO_BARRIDO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_INVALIDATED,
                        f"Setup invalidado: se rompió nuevamente el extremo del barrido ({setup.sweep_extreme}) antes del MSS.",
                        candles=[m5],
                    )
                )
                return
            if setup.direction == Side.SELL and m5.high > setup.sweep_extreme:
                setup.invalid_reason = "INVALIDACION_EXTREMO_BARRIDO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_INVALIDATED,
                        f"Setup invalidado: se rompió nuevamente el extremo del barrido ({setup.sweep_extreme}) antes del MSS.",
                        candles=[m5],
                    )
                )
                return

            mss_hit = (
                m5.close > setup.mss_level if setup.direction == Side.BUY else m5.close < setup.mss_level
            )
            if mss_hit:
                setup.mss_bar = m5
                setup.mss_confirmed_at_utc = m5.close_time
                setup.retest_deadline_utc = m5.close_time + retest_win_sec
                setup.last_processed_m1_time = m5.close_time - 60
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.MSS_CONFIRMED,
                        f"Market Structure Shift (MSS) confirmado: vela M5 cerró en {m5.close} rompiendo {setup.mss_level}.",
                        candles=[m5],
                        prices={"mss_close": m5.close, "mss_level": setup.mss_level},
                    )
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_RETEST,
                        f"Esperando retroceso hacia {setup.mss_level} y gatillo M1 dentro de los próximos 15 minutos.",
                        candles=[m5],
                    )
                )
            elif m5.open_time >= setup.mss_deadline_bar_time:
                setup.invalid_reason = "MSS_FUERA_DE_TIEMPO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        f"Setup expirado: no se confirmó cierre MSS más allá de {setup.mss_level} dentro de las {mss_max_bars} velas M5.",
                        candles=[m5],
                    )
                )
            return

        if setup.state in (SetupState.WAITING_RETEST, SetupState.RETEST_DETECTED, SetupState.WAITING_TRIGGER):
            # También controlar si en M5 se rompió el extremo o expiró
            if setup.direction == Side.BUY and m5.low < setup.sweep_extreme:
                setup.invalid_reason = "INVALIDACION_EXTREMO_BARRIDO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_INVALIDATED,
                        f"Setup invalidado: vela M5 rompió el extremo del barrido ({setup.sweep_extreme}) durante el retroceso.",
                        candles=[m5],
                    )
                )
            elif setup.direction == Side.SELL and m5.high > setup.sweep_extreme:
                setup.invalid_reason = "INVALIDACION_EXTREMO_BARRIDO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_INVALIDATED,
                        f"Setup invalidado: vela M5 rompió el extremo del barrido ({setup.sweep_extreme}) durante el retroceso.",
                        candles=[m5],
                    )
                )
