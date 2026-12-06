"""Motor A (V1.1): XAUUSD Liquidity Hunter — Barrido causal + Recuperación M5 (<=3) + Ruptura estructural M1 (2+2, <=15m)."""

from __future__ import annotations

import uuid
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any

from .clock import Clock, RealClock
from .liquidity import classify_h1_structure, detect_pivots, evaluate_causal_sweep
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
    sweep_bar: Bar
    sweep_extreme: float
    mss_level: float  # Precio del pivote estructural M1 confirmado utilizado para la confirmación
    mss_pivot_time: int
    reclaim_deadline_bar_time: int
    cross_kind: str = "NORMAL_CROSS"
    reclaim_bar: Bar | None = None
    mss_deadline_bar_time: int | None = None
    mss_bar: Bar | None = None
    mss_confirmed_at_utc: int | None = None
    retest_deadline_utc: int | None = None  # Reutilizado en BD como deadline de confirmación M1 (reclaim + 15m)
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
    confirmation_pivot: Pivot | None = None
    cross_kind: str = "NORMAL_CROSS"
    sl_audit: dict[str, Any] = field(default_factory=dict)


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
    """Motor único V1.1 compartiendo barrido causal, recuperación M5 y ruptura estructural M1 (2+2) para XAUUSD."""

    def __init__(self, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.clock: Clock = clock or RealClock()
        self.active_setups: dict[str, LiquiditySetup] = {}
        self.consumed_level_ids: set[str] = set()
        self.emitted_shared_keys: set[str] = set()
        self.last_m5_time: int = 0
        self._cached_h1: tuple[int, H1StructureSnapshot] | None = None
        self._cached_m1_pivots: tuple[int, list[Pivot]] | None = None

    def _compute_sl_with_audit(
        self,
        direction: Side,
        sweep_extreme: float,
        tick_size: float,
        observed_spread_px: float = 0.0,
    ) -> tuple[float, dict[str, Any]]:
        buf_ticks = int(self.cfg["execution"]["sl_buffer_ticks"])
        buf_px = buf_ticks * tick_size
        spread_adj = max(0.0, float(observed_spread_px)) if direction == Side.SELL else 0.0
        total_margin = buf_px + spread_adj
        raw = sweep_extreme - total_margin if direction == Side.BUY else sweep_extreme + total_margin
        steps = round(raw / tick_size) if tick_size > 0 else raw
        sl_final = round((steps * tick_size) if tick_size > 0 else raw, 8)
        audit = {
            "basis": "ASK_SPREAD_PLUS_BUFFER" if direction == Side.SELL else "BID_DIRECT_BUFFER",
            "sweep_extreme_bid": sweep_extreme,
            "spread_added": round(spread_adj, 6),
            "buffer_ticks": buf_ticks,
            "margin_applied": round(total_margin, 6),
            "sl_before_margin": sweep_extreme,
            "sl_final": sl_final,
            "sl_justification": (
                f"SL detrás del extremo del barrido ({sweep_extreme}) + {buf_ticks} tick(s)"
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
            decision_data=decision_data or {},
            rejection_code=rejection_code,
        )
        setup.state = new_state
        setup.human_status = reason
        setup.updated_utc = now_iso
        setup.transitions.append(tr)
        return tr

    @staticmethod
    def _consume_level(lvl: LiquidityLevel, status: LevelStatus, ts_utc: int, reason: str = "") -> None:
        lvl.status = status
        if status == LevelStatus.CONSUMED:
            lvl.consumed_at_utc = ts_utc
        elif status == LevelStatus.INVALIDATED:
            lvl.invalidated_at_utc = ts_utc
        elif status == LevelStatus.EXPIRED:
            lvl.expired_at_utc = ts_utc
        if reason:
            lvl.invalidation_reason = reason

    @staticmethod
    def _find_causal_m1_structural_pivot(
        direction: Side,
        sweep_bar: Bar,
        reclaim_bar: Bar,
        m1_bar: Bar,
        sweep_extreme: float,
        m1_pivots: list[Pivot],
        closed_m1: list[Bar],
    ) -> tuple[Pivot | None, bool]:
        """Retorna (pivote_valido_no_roto_previamente, existia_algun_pivote_candidato)."""
        kind = "HIGH" if direction == Side.BUY else "LOW"
        min_origin_t = sweep_bar.open_time
        # Candidatos estructurales ligados estrictamente al tramo del barrido y recuperación/post-reclaim, ya confirmados en m1_bar
        candidates = [
            p
            for p in m1_pivots
            if p.kind == kind
            and p.bar_open_time >= min_origin_t
            and p.bar_open_time < m1_bar.open_time
            and p.confirmed_at_utc <= m1_bar.close_time
            and ((p.price > sweep_extreme) if direction == Side.BUY else (p.price < sweep_extreme))
        ]
        if not candidates:
            return None, False

        # Verificar cronológicamente que el pivote NO haya sido roto por una vela M1 anterior a m1_bar (especialmente antes de reclaim_bar!)
        for piv in reversed(candidates):
            already_broken = any(
                b.open_time > piv.bar_open_time
                and b.open_time < m1_bar.open_time
                and b.close_time <= m1_bar.open_time
                and ((b.close > piv.price) if direction == Side.BUY else (b.close < piv.price))
                for b in closed_m1
            )
            if not already_broken:
                return piv, True
        return None, True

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
        """Procesa velas cerradas cronológicamente bajo reglas V1.1 de barrido causal + reclaim M5 + ruptura M1."""
        sl_cfg = self.cfg["strategy_liquidity"]
        reclaim_max_bars = int(sl_cfg["reclaim_max_m5_bars"])
        conf_win_sec = int(sl_cfg.get("confirmation_window_minutes", sl_cfg.get("retest_window_minutes", 15))) * 60
        m1_left = int(sl_cfg.get("m1_pivot_left", 2))
        m1_right = int(sl_cfg.get("m1_pivot_right", 2))

        closed_m5 = [b for b in m5_bars if b.close_time <= now_utc]
        closed_m1 = [b for b in m1_bars if b.close_time <= now_utc]
        closed_h1 = [b for b in h1_bars if b.close_time <= now_utc]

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

        last_m1_close = closed_m1[-1].close_time if closed_m1 else 0
        if self._cached_m1_pivots is not None and self._cached_m1_pivots[0] == last_m1_close and last_m1_close > 0:
            m1_pivots = self._cached_m1_pivots[1]
        else:
            m1_pivots = detect_pivots(closed_m1, left=m1_left, right=m1_right, as_of_utc=now_utc)
            if last_m1_close > 0:
                self._cached_m1_pivots = (last_m1_close, m1_pivots)

        emitted_signals: list[SharedLiquiditySignal] = []
        transitions: list[LiquidityTransition] = []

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
                    SetupState.VALIDATING_TRADE,
                    SetupState.POSITION_OPEN,
                    SetupState.POSITION_CLOSED,
                )
            ),
            default=scan_m5_start,
        )
        slice_from_t = min(scan_m5_start, earliest_active_m5)
        m5_opens = [b.open_time for b in closed_m5]
        start_idx = bisect_right(m5_opens, slice_from_t - 1) if closed_m5 else 0

        for rel_i, m5 in enumerate(closed_m5[start_idx:]):
            abs_i = start_idx + rel_i
            prev_m5 = closed_m5[abs_i - 1] if abs_i > 0 else None

            # 1) Avanzar setups existentes en fase WAITING_RECLAIM o control de extremo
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
                if m5.open_time <= setup.last_processed_m5_time:
                    continue
                if m5.open_time > setup.sweep_bar.open_time:
                    setup.last_processed_m5_time = m5.open_time
                    self._advance_setup_with_m5(setup, m5, reclaim_max_bars, conf_win_sec, transitions)

            # 2) Detectar nuevos barridos causales en velas nuevas
            if m5.open_time >= scan_m5_start:
                self._detect_new_sweeps(m5, prev_m5, levels, tick_size, reclaim_max_bars, conf_win_sec, transitions)

        if closed_m5:
            self.last_m5_time = max(self.last_m5_time, closed_m5[-1].open_time)

        # 3) Procesar velas M1 cerradas para confirmación estructural (pivote 2+2 M1 dentro de 15 min del reclaim M5)
        for sid, setup in list(self.active_setups.items()):
            if setup.state not in (SetupState.RECLAIM_CONFIRMED, SetupState.WAITING_CONFIRMATION):
                continue
            assert setup.reclaim_bar is not None
            deadline_utc = setup.confirmation_deadline_utc or (setup.reclaim_bar.close_time + conf_win_sec)
            setup.confirmation_deadline_utc = deadline_utc
            setup.retest_deadline_utc = deadline_utc

            in_win_m1 = [
                b
                for b in closed_m1
                if b.close_time > setup.reclaim_bar.close_time
                and b.close_time <= deadline_utc
                and b.open_time > setup.last_processed_m1_time
            ]

            for m1 in in_win_m1:
                setup.last_processed_m1_time = m1.open_time
                if setup.state in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.VALIDATING_TRADE):
                    break

                # Invalidación estricta por ruptura del extremo del barrido después del reclaim
                if (setup.direction == Side.BUY and m1.low < setup.sweep_extreme) or (
                    setup.direction == Side.SELL and m1.high > setup.sweep_extreme
                ):
                    setup.invalid_reason = "INVALIDACION_EXTREMO_BARRIDO"
                    self._consume_level(setup.source_level, LevelStatus.CONSUMED, m1.close_time, "SWEEP_EXTREME_INVALIDATED")
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.SETUP_INVALIDATED,
                            f"Setup invalidado: vela M1 rompió el extremo del barrido ({setup.sweep_extreme}).",
                            candles=[m1],
                            prices={"m1_low": m1.low, "m1_high": m1.high, "sweep_extreme": setup.sweep_extreme},
                            rejection_code=RejectionCode.SWEEP_EXTREME_INVALIDATED.value,
                        )
                    )
                    break

                # Buscar pivote estructural M1 (2+2) causalmente confirmado y aún no roto antes de m1
                piv, any_cand = self._find_causal_m1_structural_pivot(
                    direction=setup.direction,
                    sweep_bar=setup.sweep_bar,
                    reclaim_bar=setup.reclaim_bar,
                    m1_bar=m1,
                    sweep_extreme=setup.sweep_extreme,
                    m1_pivots=m1_pivots,
                    closed_m1=closed_m1,
                )
                if any_cand:
                    setup.had_candidate_structure = True
                if piv is None:
                    continue

                confirmed_break = (m1.close > piv.price) if setup.direction == Side.BUY else (m1.close < piv.price)
                if not confirmed_break:
                    continue

                # Confirmación estructural M1 alcanzada
                setup.confirmation_pivot = piv
                setup.mss_level = piv.price
                setup.mss_pivot_time = piv.bar_open_time
                setup.mss_bar = m1
                setup.mss_confirmed_at_utc = m1.close_time
                setup.trigger_bar = m1
                spread_est = observed_spread_px if observed_spread_px > 0 else (max(0, int(m1.spread)) * tick_size)
                sl_px, sl_audit = self._compute_sl_with_audit(setup.direction, setup.sweep_extreme, tick_size, spread_est)
                setup.sl_price = sl_px
                setup.sl_audit = sl_audit
                self._consume_level(setup.source_level, LevelStatus.CONSUMED, m1.close_time, "CONSUMED_BY_SIGNAL")

                if setup.shared_key not in self.emitted_shared_keys:
                    self.emitted_shared_keys.add(setup.shared_key)
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.CONFIRMATION_DETECTED,
                            f"Ruptura estructural M1 confirmada: cierre {m1.close} sobre pivote 2+2 {piv.price}.",
                            candles=[m1],
                            prices={"trigger_close": m1.close, "pivot_level": piv.price, "sl": sl_px},
                            decision_data={"pivot_confirmed_at": piv.confirmed_at_utc, "sl_audit": sl_audit, "engine_version": ENGINE_VERSION},
                        )
                    )
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.VALIDATING_TRADE,
                            f"Confirmación M1 completa en {m1.close} (pivote {piv.price}). Validando TP fijo 4R, espacio y riesgo.",
                            candles=[m1],
                            prices={"trigger_close": m1.close, "pivot_level": piv.price, "sl": sl_px},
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
                        f"Barrido causal ({setup.cross_kind}) de {lbls} ({setup.source_level.price}), "
                        f"recuperación M5 ({setup.reclaim_bar.close}) y ruptura pivote M1 2+2 ({piv.price}) en {m1.close}."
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
                            mss_level=piv.price,
                            mss_bar=m1,
                            trigger_bar=m1,
                            sl_price=sl_px,
                            h1_snapshot=h1_at_confirm,
                            session_name=is_xauusd_active_session_session_name(m1.close_time),
                            human_reason=reason_txt,
                            confirmation_pivot=piv,
                            cross_kind=setup.cross_kind,
                            sl_audit=sl_audit,
                        )
                    )
                break

            # Verificar vencimiento de ventana de confirmación M1 (15 minutos tras reclaim M5)
            if (
                setup.state in (SetupState.RECLAIM_CONFIRMED, SetupState.WAITING_CONFIRMATION)
                and now_utc > deadline_utc
            ):
                rej = (
                    RejectionCode.CONFIRMATION_TIMEOUT
                    if setup.had_candidate_structure
                    else RejectionCode.STRUCTURE_NOT_AVAILABLE
                )
                setup.invalid_reason = rej.value
                self._consume_level(setup.source_level, LevelStatus.CONSUMED, deadline_utc, rej.value)
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        "Setup expirado: venció la ventana de 15 minutos sin ruptura estructural M1 (2+2) válida.",
                        rejection_code=rej.value,
                    )
                )

        return emitted_signals, transitions, h1_snap

    def _detect_new_sweeps(
        self,
        m5: Bar,
        prev_m5: Bar | None,
        levels: list[LiquidityLevel],
        tick_size: float,
        reclaim_max_bars: int,
        conf_win_sec: int,
        transitions: list[LiquidityTransition],
    ) -> None:
        for lvl in levels:
            if lvl.status not in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED):
                continue
            if lvl.level_id in self.consumed_level_ids:
                continue
            if lvl.available_from_utc > m5.open_time:
                continue

            ev = evaluate_causal_sweep(lvl, m5, prev_m5, tick_size)
            if ev.cross_kind == "TOUCH_ONLY":
                lvl.status = LevelStatus.TOUCHED
                lvl.reached_at_utc = m5.close_time
                continue
            if ev.cross_kind == "ALREADY_BEYOND":
                # Nivel ya atravesado sin cruce causal válido -> consumir para no reactivarlo retroactivamente
                self._consume_level(lvl, LevelStatus.CONSUMED, m5.close_time, RejectionCode.CROSS_NOT_CONFIRMED.value)
                self.consumed_level_ids.add(lvl.level_id)
                continue
            if not ev.is_cross:
                continue

            direction = Side.BUY if lvl.direction_side == "LOW" else Side.SELL
            reclaimed_same_bar = (m5.close > lvl.price) if direction == Side.BUY else (m5.close < lvl.price)
            extreme = ev.extreme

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
                mss_level=lvl.price,
                mss_pivot_time=m5.open_time,
                reclaim_deadline_bar_time=m5.open_time + reclaim_max_bars * 300,
                cross_kind=ev.cross_kind,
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
                    f"Barrido causal ({ev.cross_kind}) {direction.value} de {lbls} ({lvl.price}) con extremo en {extreme}.",
                    candles=[m5],
                    prices={"level": lvl.price, "sweep_extreme": extreme},
                    decision_data={"level_id": lvl.level_id, "cross_kind": ev.cross_kind, "engine_version": ENGINE_VERSION},
                )
            )
            if reclaimed_same_bar:
                setup.reclaim_bar = m5
                setup.confirmation_deadline_utc = m5.close_time + conf_win_sec
                setup.retest_deadline_utc = setup.confirmation_deadline_utc
                setup.last_processed_m1_time = m5.close_time - 60
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.RECLAIM_CONFIRMED,
                        f"El precio recuperó el nivel {lbls} ({lvl.price}) en la misma vela del barrido.",
                        candles=[m5],
                        prices={"reclaim_close": m5.close, "sweep_extreme": extreme},
                    )
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_CONFIRMATION,
                        f"Esperando ruptura M1 de pivote estructural 2+2 dentro de los próximos 15 minutos.",
                        candles=[m5],
                    )
                )
            else:
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_RECLAIM,
                        f"Barrido detectado en {lbls} ({lvl.price}). Esperando vela M5 de recuperación en <= {reclaim_max_bars} velas.",
                        candles=[m5],
                    )
                )
            self.active_setups[setup_id] = setup

    def _advance_setup_with_m5(
        self,
        setup: LiquiditySetup,
        m5: Bar,
        reclaim_max_bars: int,
        conf_win_sec: int,
        transitions: list[LiquidityTransition],
    ) -> None:
        lvl_price = setup.source_level.price
        lbls = "/".join(setup.source_level.merged_labels or [setup.source_level.level_type])

        if setup.state == SetupState.WAITING_RECLAIM:
            if setup.direction == Side.BUY:
                setup.sweep_extreme = min(setup.sweep_extreme, m5.low)
                reclaimed = m5.close > lvl_price
            else:
                setup.sweep_extreme = max(setup.sweep_extreme, m5.high)
                reclaimed = m5.close < lvl_price

            if reclaimed:
                setup.reclaim_bar = m5
                setup.confirmation_deadline_utc = m5.close_time + conf_win_sec
                setup.retest_deadline_utc = setup.confirmation_deadline_utc
                setup.last_processed_m1_time = m5.close_time - 60
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.RECLAIM_CONFIRMED,
                        f"Recuperación M5 confirmada sobre {lbls} ({lvl_price}) en cierre {m5.close}. Extremo fijado en {setup.sweep_extreme}.",
                        candles=[m5],
                        prices={"reclaim_close": m5.close, "sweep_extreme": setup.sweep_extreme},
                    )
                )
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.WAITING_CONFIRMATION,
                        f"Esperando ruptura de pivote estructural M1 (2+2) dentro de 15 minutos.",
                        candles=[m5],
                    )
                )
            elif m5.open_time >= setup.reclaim_deadline_bar_time:
                setup.invalid_reason = RejectionCode.RECLAIM_TIMEOUT.value
                self._consume_level(setup.source_level, LevelStatus.CONSUMED, m5.close_time, RejectionCode.RECLAIM_TIMEOUT.value)
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        f"Setup expirado: no hubo recuperación M5 de {lbls} dentro de las {reclaim_max_bars} velas permitidas.",
                        candles=[m5],
                        rejection_code=RejectionCode.RECLAIM_TIMEOUT.value,
                    )
                )
            return

        if setup.state in (SetupState.RECLAIM_CONFIRMED, SetupState.WAITING_CONFIRMATION):
            if (setup.direction == Side.BUY and m5.low < setup.sweep_extreme) or (
                setup.direction == Side.SELL and m5.high > setup.sweep_extreme
            ):
                setup.invalid_reason = RejectionCode.SWEEP_EXTREME_INVALIDATED.value
                self._consume_level(setup.source_level, LevelStatus.CONSUMED, m5.close_time, RejectionCode.SWEEP_EXTREME_INVALIDATED.value)
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_INVALIDATED,
                        f"Setup invalidado: vela M5 rompió el extremo del barrido ({setup.sweep_extreme}).",
                        candles=[m5],
                        rejection_code=RejectionCode.SWEEP_EXTREME_INVALIDATED.value,
                    )
                )
