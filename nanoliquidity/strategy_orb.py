"""Motor B: NAS100 Opening Range Breakout con retesteo obligatorio (V3 NASDAQ_OPENING_RANGE)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .clock import Clock, RealClock
from .liquidity import detect_pivots
from .market_data import check_interval_completeness
from .models import Bar, ENGINE_VERSION, LevelStatus, LiquidityLevel, Pivot, RejectionCode, SetupState, Side
from .time_utils import TZ_NY, UTC, resolve_orb_effective_end_utc, session_window_utc, us_observed_holiday


@dataclass
class OpeningRangeState:
    or_id: str
    symbol: str
    operational_date: str
    start_utc: int
    end_utc: int
    entry_end_utc: int
    or_high: float | None = None
    or_low: float | None = None
    amplitude: float | None = None
    status: str = "PENDING"  # PENDING | FORMING | COMPLETE | INVALID_HOLIDAY | INCOMPLETE_DATA | WINDOW_CLOSED
    integrity_ok: bool = False
    bar_count: int = 0
    missing_bars: int = 0
    notes: str = ""


@dataclass
class ORBTransition:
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
class ORBSetup:
    setup_id: str
    symbol: str
    operational_date: str
    direction: Side
    state: SetupState
    breakout_level: float  # ORH para BUY, ORL para SELL
    or_high: float
    or_low: float
    breakout_bar: Bar
    retest_deadline_utc: int
    retest_start_utc: int = 0
    retest_extreme: float | None = None
    retest_touched: bool = False
    trigger_bar: Bar | None = None
    sl_price: float | None = None
    structural_pivot_used: float | None = None
    structural_pivot_time: int | None = None
    sl_before_margin: float | None = None
    sl_audit: dict[str, Any] = field(default_factory=dict)
    shared_key: str = ""
    human_status: str = ""
    invalid_reason: str = ""
    rejection_code: str = ""
    last_processed_m5_time: int = 0
    last_processed_m1_time: int = 0
    created_utc: str = ""
    updated_utc: str = ""
    transitions: list[ORBTransition] = field(default_factory=list)


@dataclass
class ORBSignal:
    setup_id: str
    shared_key: str
    symbol: str
    direction: Side
    operational_date: str
    or_high: float
    or_low: float
    breakout_level: float
    breakout_bar: Bar
    retest_extreme: float
    trigger_bar: Bar
    sl_price: float
    session_name: str
    human_reason: str
    sl_audit: dict[str, Any] = field(default_factory=dict)
    structural_pivot_used: float | None = None
    sl_before_margin: float | None = None


class NasdaqORBEngine:
    """Motor determinista de Opening Range Breakout (09:30-09:45 NY) con retesteo obligatorio hasta 16:00 NY / cierre regular."""

    def __init__(self, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.clock: Clock = clock or RealClock()
        self.ranges_by_date: dict[str, OpeningRangeState] = {}
        self.active_setups: dict[str, ORBSetup] = {}
        self.consumed_breakout_bars: set[tuple[str, str, int]] = set()
        self.rearm_ready: dict[tuple[str, str], bool] = {}
        self.last_m5_time: int = 0

    def _compute_structural_sl(
        self,
        direction: Side,
        retest_extreme: float,
        entry_close: float,
        breakout_close_utc: int,
        m5_pivots: list[Pivot],
        trigger_close_utc: int,
        tick_size: float,
        observed_spread_px: float = 0.0,
    ) -> tuple[float, float | None, int | None, float, dict[str, Any]]:
        """Calcula SL estructural NAS100 V1.2 usando el extremo completo del retesteo.

        SOLO admite pivotes M5 (2+2) cuya vela origen sea estrictamente posterior al cierre del
        rompimiento (bar_open_time >= breakout_close_utc) y estén confirmados antes del gatillo.
        Registra todos los candidatos evaluados y el motivo de aceptación o rechazo.
        """
        piv_kind = "LOW" if direction == Side.BUY else "HIGH"
        valid_pivs: list[Pivot] = []
        candidates_audit: list[dict[str, Any]] = []
        for p in m5_pivots:
            if p.kind != piv_kind:
                continue
            if p.bar_open_time < breakout_close_utc:
                candidates_audit.append(
                    {"price": p.price, "origin_utc": p.bar_open_time, "confirmed_at_utc": p.confirmed_at_utc, "accepted": False, "reason": "PRE_BREAKOUT_REJECTED"}
                )
                continue
            if p.confirmed_at_utc > trigger_close_utc:
                candidates_audit.append(
                    {"price": p.price, "origin_utc": p.bar_open_time, "confirmed_at_utc": p.confirmed_at_utc, "accepted": False, "reason": "FUTURE_UNCONFIRMED_REJECTED"}
                )
                continue
            valid_dir = (p.price < entry_close) if direction == Side.BUY else (p.price > entry_close)
            if not valid_dir:
                candidates_audit.append(
                    {"price": p.price, "origin_utc": p.bar_open_time, "confirmed_at_utc": p.confirmed_at_utc, "accepted": False, "reason": "INVALID_SIDE_OF_ENTRY"}
                )
                continue
            candidates_audit.append(
                {"price": p.price, "origin_utc": p.bar_open_time, "confirmed_at_utc": p.confirmed_at_utc, "accepted": True, "reason": "POST_BREAKOUT_RETEST_PIVOT"}
            )
            valid_pivs.append(p)

        struct_piv = valid_pivs[-1] if valid_pivs else None
        struct_px = struct_piv.price if struct_piv else None
        struct_tm = struct_piv.bar_open_time if struct_piv else None

        if struct_px is not None:
            sl_before = min(retest_extreme, struct_px) if direction == Side.BUY else max(retest_extreme, struct_px)
        else:
            sl_before = retest_extreme

        buf_ticks = int(self.cfg["execution"]["sl_buffer_ticks"])
        buf_px = buf_ticks * tick_size
        spread_adj = max(0.0, float(observed_spread_px)) if direction == Side.SELL else 0.0
        margin_applied = buf_px + spread_adj
        raw = (sl_before - margin_applied) if direction == Side.BUY else (sl_before + margin_applied)
        steps = round(raw / tick_size) if tick_size > 0 else raw
        sl_final = round((steps * tick_size) if tick_size > 0 else raw, 8)
        dist_pts = round(abs(entry_close - sl_final), 6)

        audit = {
            "basis": "ORB_RETEST_EXTREME_AND_POST_BREAKOUT_PIVOT",
            "breakout_close_utc": breakout_close_utc,
            "retest_extreme": retest_extreme,
            "structural_pivot_used": struct_px,
            "structural_pivot_time": struct_tm,
            "candidate_pivots_evaluated": candidates_audit[-20:],
            "sl_before_margin": sl_before,
            "buffer_ticks": buf_ticks,
            "spread_added": round(spread_adj, 6),
            "margin_applied": round(margin_applied, 6),
            "sl_final": sl_final,
            "sl_distance_pts": dist_pts,
            "sl_justification": (
                f"Extremo completo de retesteo ({retest_extreme})"
                + (f" vs pivote M5 post-breakout ({struct_px})" if struct_px is not None else " (sin pivote M5 posterior al breakout; pivotes previos excluidos)")
                + f" + margen {round(margin_applied, 4)}"
            ),
        }
        return sl_final, struct_px, struct_tm, sl_before, audit

    def _update_nas100_level_lifecycle(self, levels: list[LiquidityLevel], m5: Bar, tick_size: float) -> None:
        """Actualiza estado de niveles externos NAS100 cuando el precio los toca o consume causalmente."""
        for lvl in levels:
            if lvl.symbol != "NAS100" or lvl.available_from_utc > m5.open_time:
                continue
            if lvl.status not in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED, LevelStatus.SWEPT):
                continue
            if lvl.direction_side == "HIGH":
                if m5.close >= lvl.price + tick_size - 1e-12:
                    lvl.status = LevelStatus.CONSUMED
                    lvl.consumed_at_utc = m5.close_time
                    lvl.invalidation_reason = "CONSUMED_BY_M5_CLOSE"
                elif m5.high >= lvl.price + tick_size - 1e-12:
                    lvl.status = LevelStatus.SWEPT
                    lvl.swept_at_utc = m5.close_time
                elif m5.high >= lvl.price - tick_size:
                    lvl.status = LevelStatus.TOUCHED
                    lvl.reached_at_utc = m5.close_time
            else:
                if m5.close <= lvl.price - tick_size + 1e-12:
                    lvl.status = LevelStatus.CONSUMED
                    lvl.consumed_at_utc = m5.close_time
                    lvl.invalidation_reason = "CONSUMED_BY_M5_CLOSE"
                elif m5.low <= lvl.price - tick_size + 1e-12:
                    lvl.status = LevelStatus.SWEPT
                    lvl.swept_at_utc = m5.close_time
                elif m5.low <= lvl.price + tick_size:
                    lvl.status = LevelStatus.TOUCHED
                    lvl.reached_at_utc = m5.close_time

    def _transition(
        self,
        setup: ORBSetup,
        new_state: SetupState,
        reason: str,
        candles: list[Bar] | None = None,
        prices: dict[str, Any] | None = None,
        decision_data: dict[str, Any] | None = None,
        rejection_code: str = "",
    ) -> ORBTransition:
        now_iso = self.clock.iso_now()
        if rejection_code:
            setup.rejection_code = rejection_code
        tr = ORBTransition(
            ts_utc=now_iso,
            symbol=setup.symbol,
            modality="NASDAQ_OPENING_RANGE",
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

    def _nearest_target_price(
        self, direction: Side, ref_price: float, levels: list[LiquidityLevel], now_utc: int
    ) -> LiquidityLevel | None:
        if direction == Side.BUY:
            cands = [
                l
                for l in levels
                if l.direction_side == "HIGH"
                and getattr(l, "category", "SESSION") in ("DAILY", "SESSION", "M15_EQUAL_LEVELS", "ORB_EXTREME")
                and l.status == LevelStatus.AVAILABLE
                and l.available_from_utc <= now_utc
                and l.price > ref_price
            ]
            return min(cands, key=lambda l: l.price) if cands else None
        cands = [
            l
            for l in levels
            if l.direction_side == "LOW"
            and getattr(l, "category", "SESSION") in ("DAILY", "SESSION", "M15_EQUAL_LEVELS", "ORB_EXTREME")
            and l.status == LevelStatus.AVAILABLE
            and l.available_from_utc <= now_utc
            and l.price < ref_price
        ]
        return max(cands, key=lambda l: l.price) if cands else None

    def evaluate_opening_range(
        self,
        m1_bars: list[Bar],
        now_utc: int,
        holiday_events_today: list[str] | None = None,
    ) -> OpeningRangeState:
        """Construye y valida el Opening Range (09:30-09:45 NY) adaptado a 16:00 NY, feriados y cierres anticipados."""
        orb_cfg = self.cfg["strategy_orb"]
        ny_date = datetime.fromtimestamp(now_utc, tz=UTC).astimezone(TZ_NY).date()
        op_date = ny_date.isoformat()
        start_utc, end_utc = session_window_utc(ny_date, orb_cfg["or_start_ny"], orb_cfg["or_end_ny"], TZ_NY)
        is_hol_sched, entry_end_utc, eff_close_str = resolve_orb_effective_end_utc(
            ny_date, str(orb_cfg["entry_end_ny"]), "NAS100"
        )
        or_id = f"NAS100:OR:{op_date}"

        holiday_name = us_observed_holiday(ny_date)
        has_hol_title = bool(
            holiday_events_today
            and any("holiday" in str(t).lower() or "closed" in str(t).lower() for t in holiday_events_today)
        )
        if holiday_name or is_hol_sched or has_hol_title:
            state = OpeningRangeState(
                or_id=or_id,
                symbol="NAS100",
                operational_date=op_date,
                start_utc=start_utc,
                end_utc=end_utc,
                entry_end_utc=entry_end_utc or end_utc,
                status="INVALID_HOLIDAY",
                integrity_ok=False,
                notes=f"Jornada no operable por feriado/fin de semana ({holiday_name or ', '.join(holiday_events_today or [])})",
            )
            self.ranges_by_date[op_date] = state
            return state

        closed_m1 = [b for b in sorted(m1_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
        in_or = [b for b in closed_m1 if start_utc <= b.open_time < end_utc]

        if now_utc < start_utc:
            state = OpeningRangeState(
                or_id=or_id,
                symbol="NAS100",
                operational_date=op_date,
                start_utc=start_utc,
                end_utc=end_utc,
                entry_end_utc=entry_end_utc,
                status="PENDING",
                integrity_ok=False,
                notes="Esperando apertura de Nueva York (09:30 NY).",
            )
            self.ranges_by_date[op_date] = state
            return state

        if now_utc < end_utc:
            hi = max(b.high for b in in_or) if in_or else None
            lo = min(b.low for b in in_or) if in_or else None
            state = OpeningRangeState(
                or_id=or_id,
                symbol="NAS100",
                operational_date=op_date,
                start_utc=start_utc,
                end_utc=end_utc,
                entry_end_utc=entry_end_utc,
                or_high=hi,
                or_low=lo,
                amplitude=(hi - lo) if hi is not None and lo is not None else None,
                status="FORMING",
                integrity_ok=False,
                bar_count=len(in_or),
                notes="Opening Range (09:30-09:45 NY) en formación.",
            )
            self.ranges_by_date[op_date] = state
            return state

        ok_bars, present, expected, missing = check_interval_completeness(closed_m1, start_utc, end_utc)
        if not ok_bars or not in_or:
            state = OpeningRangeState(
                or_id=or_id,
                symbol="NAS100",
                operational_date=op_date,
                start_utc=start_utc,
                end_utc=end_utc,
                entry_end_utc=entry_end_utc,
                or_high=max(b.high for b in in_or) if in_or else None,
                or_low=min(b.low for b in in_or) if in_or else None,
                status="INCOMPLETE_DATA",
                integrity_ok=False,
                bar_count=present,
                missing_bars=len(missing),
                notes=f"Datos incompletos en Opening Range ({present}/{expected} velas M1 presentes). Operativa ORB bloqueada.",
            )
            self.ranges_by_date[op_date] = state
            return state

        hi = max(b.high for b in in_or)
        lo = min(b.low for b in in_or)
        status = "COMPLETE" if now_utc <= entry_end_utc else "WINDOW_CLOSED"
        state = OpeningRangeState(
            or_id=or_id,
            symbol="NAS100",
            operational_date=op_date,
            start_utc=start_utc,
            end_utc=end_utc,
            entry_end_utc=entry_end_utc,
            or_high=hi,
            or_low=lo,
            amplitude=round(hi - lo, 6),
            status=status,
            integrity_ok=True,
            bar_count=present,
            missing_bars=0,
            notes=(
                f"Rango completo [{lo} - {hi}] (amplitud {round(hi - lo, 2)} pts, entradas hasta cierre NY)."
                if status == "COMPLETE"
                else "Ventana operativa ORB finalizada."
            ),
        )
        self.ranges_by_date[op_date] = state
        return state

    def process_closed_bars(
        self,
        m5_bars: list[Bar],
        m1_bars: list[Bar],
        levels: list[LiquidityLevel],
        tick_size: float,
        now_utc: int,
        holiday_events_today: list[str] | None = None,
        observed_spread_px: float = 0.0,
    ) -> tuple[OpeningRangeState, list[ORBSignal], list[ORBTransition]]:
        """Evalúa el Opening Range, ciclo de niveles externos, rompimientos M5, retesteos obligatorios y SL estructural."""
        or_state = self.evaluate_opening_range(m1_bars, now_utc, holiday_events_today=holiday_events_today)
        transitions: list[ORBTransition] = []
        signals: list[ORBSignal] = []

        retest_win_sec = int(self.cfg["strategy_orb"]["retest_window_minutes"]) * 60
        retest_tol = int(self.cfg["execution"]["retest_tolerance_ticks"]) * tick_size

        closed_m5 = [b for b in sorted(m5_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
        closed_m1 = [b for b in sorted(m1_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]

        # Actualizar ciclo de vida de niveles NAS100 con velas M5 cerradas recientes antes del retorno temprano
        if closed_m5:
            last_lvl_check = max(self.last_m5_time, closed_m5[-1].open_time - 3600)
            for b5 in closed_m5:
                if b5.open_time > last_lvl_check:
                    self._update_nas100_level_lifecycle(levels, b5, tick_size)

        # Expirar cualquier setup activo si terminó la ventana operativa (16:00 NY o cierre anticipado regular)
        if now_utc > or_state.entry_end_utc:
            for setup in self.active_setups.values():
                if setup.operational_date == or_state.operational_date and setup.state in (
                    SetupState.WAITING_RETEST,
                    SetupState.RETEST_DETECTED,
                    SetupState.WAITING_TRIGGER,
                ):
                    setup.invalid_reason = "FIN_VENTANA_ORB"
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.SETUP_EXPIRED,
                            "Setup ORB expirado al finalizar la ventana regular de entradas (16:00 NY / cierre anticipado).",
                            rejection_code=RejectionCode.CONFIRMATION_TIMEOUT.value,
                        )
                    )
            return or_state, signals, transitions

        if or_state.status != "COMPLETE" or not or_state.integrity_ok:
            return or_state, signals, transitions
        assert or_state.or_high is not None and or_state.or_low is not None

        m5_pivots = detect_pivots(closed_m5, left=2, right=2, as_of_utc=now_utc)

        # Velas M5 dentro de la ventana operativa [09:45, 16:00 NY o cierre regular anticipado]
        win_m5 = [b for b in closed_m5 if b.open_time >= or_state.end_utc and b.close_time <= or_state.entry_end_utc]

        if (or_state.operational_date, "BUY") not in self.rearm_ready:
            self.rearm_ready[(or_state.operational_date, "BUY")] = True
        if (or_state.operational_date, "SELL") not in self.rearm_ready:
            self.rearm_ready[(or_state.operational_date, "SELL")] = True

        if self.last_m5_time == 0 and win_m5:
            scan_m5_set = {win_m5[-1].open_time}
        else:
            scan_m5_set = {b.open_time for b in win_m5 if b.open_time > self.last_m5_time}

        m5_open_to_idx = {b.open_time: i for i, b in enumerate(closed_m5)}
        for m5 in win_m5:
            # 1) Controlar invalidación por cierre M5 de regreso dentro del rango en setups activos
            for setup in self.active_setups.values():
                if setup.operational_date != or_state.operational_date:
                    continue
                if setup.state not in (SetupState.WAITING_RETEST, SetupState.RETEST_DETECTED, SetupState.WAITING_TRIGGER):
                    continue
                if m5.open_time <= setup.last_processed_m5_time:
                    continue
                if m5.open_time > setup.breakout_bar.open_time:
                    setup.last_processed_m5_time = m5.open_time
                    back_inside = (
                        m5.close <= or_state.or_high if setup.direction == Side.BUY else m5.close >= or_state.or_low
                    )
                    if back_inside:
                        setup.invalid_reason = "FALSO_ROMPIMIENTO_CIERRE_DENTRO_RANGO"
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.SETUP_INVALIDATED,
                                f"Setup ORB invalidado: vela M5 cerró nuevamente dentro del Opening Range ({m5.close}).",
                                candles=[m5],
                                prices={"m5_close": m5.close, "or_high": or_state.or_high, "or_low": or_state.or_low},
                                rejection_code=RejectionCode.STRUCTURE_NOT_CONFIRMED.value,
                            )
                        )

            # Rearmar detección por lado únicamente tras cierre M5 confirmado dentro/del lado interno del rango
            if m5.open_time in scan_m5_set:
                if m5.close <= or_state.or_high:
                    self.rearm_ready[(or_state.operational_date, "BUY")] = True
                if m5.close >= or_state.or_low:
                    self.rearm_ready[(or_state.operational_date, "SELL")] = True

                c_idx = m5_open_to_idx.get(m5.open_time, -1)
                prev_m5 = closed_m5[c_idx - 1] if c_idx > 0 else None
                direction: Side | None = None
                level_val = 0.0
                if (
                    m5.close > or_state.or_high
                    and (prev_m5 is None or prev_m5.close <= or_state.or_high)
                    and self.rearm_ready.get((or_state.operational_date, "BUY"), True)
                ):
                    direction = Side.BUY
                    level_val = or_state.or_high
                elif (
                    m5.close < or_state.or_low
                    and (prev_m5 is None or prev_m5.close >= or_state.or_low)
                    and self.rearm_ready.get((or_state.operational_date, "SELL"), True)
                ):
                    direction = Side.SELL
                    level_val = or_state.or_low

                if direction is not None:
                    active_same = any(
                        s.operational_date == or_state.operational_date
                        and s.state in (SetupState.WAITING_RETEST, SetupState.RETEST_DETECTED, SetupState.WAITING_TRIGGER)
                        for s in self.active_setups.values()
                    )
                    bkey = (or_state.operational_date, direction.value, m5.open_time)
                    if not active_same and bkey not in self.consumed_breakout_bars:
                        self.consumed_breakout_bars.add(bkey)
                        self.rearm_ready[(or_state.operational_date, direction.value)] = False
                        setup_id = f"ORB-NAS100-{direction.value}-{m5.open_time}-{uuid.uuid4().hex[:6]}"
                        shared_key = f"NAS100:ORB:{or_state.operational_date}:{direction.value}:{m5.open_time}"
                        now_iso = self.clock.iso_now()
                        setup = ORBSetup(
                            setup_id=setup_id,
                            symbol="NAS100",
                            operational_date=or_state.operational_date,
                            direction=direction,
                            state=SetupState.SCANNING,
                            breakout_level=level_val,
                            or_high=or_state.or_high,
                            or_low=or_state.or_low,
                            breakout_bar=m5,
                            retest_deadline_utc=min(m5.close_time + retest_win_sec, or_state.entry_end_utc),
                            retest_start_utc=m5.close_time,
                            shared_key=shared_key,
                            last_processed_m5_time=m5.open_time,
                            last_processed_m1_time=m5.close_time - 60,
                            created_utc=now_iso,
                            updated_utc=now_iso,
                        )
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.WAITING_RETEST,
                                f"Rompimiento M5 {direction.value} del Opening Range ({level_val}) confirmado con cierre {m5.close}. Esperando retesteo obligatorio dentro de 15 minutos.",
                                candles=[m5],
                                prices={"breakout_close": m5.close, "breakout_level": level_val},
                                decision_data={"retest_start_utc": m5.close_time, "engine_version": ENGINE_VERSION},
                            )
                        )
                        self.active_setups[setup_id] = setup

        if win_m5:
            self.last_m5_time = max(self.last_m5_time, win_m5[-1].open_time)

        # 3) Procesar velas M1 para retesteo completo y SL estructural dentro de la ventana
        for setup in list(self.active_setups.values()):
            if setup.operational_date != or_state.operational_date:
                continue
            if setup.state not in (SetupState.WAITING_RETEST, SetupState.RETEST_DETECTED, SetupState.WAITING_TRIGGER):
                continue

            in_win_m1 = [
                b
                for b in closed_m1
                if b.close_time > setup.breakout_bar.close_time
                and b.close_time <= setup.retest_deadline_utc
                and b.open_time > setup.last_processed_m1_time
            ]

            for m1 in in_win_m1:
                setup.last_processed_m1_time = m1.open_time
                if setup.state in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.VALIDATING_TRADE, SetupState.READY_TO_EXECUTE):
                    break

                # Verificar si alcanzó la liquidez objetivo antes del gatillo (consumiendo dicho nivel)
                target = self._nearest_target_price(setup.direction, setup.breakout_level, levels, m1.close_time)
                if target is not None:
                    if (setup.direction == Side.BUY and m1.high >= target.price) or (
                        setup.direction == Side.SELL and m1.low <= target.price
                    ):
                        target.status = LevelStatus.CONSUMED
                        target.consumed_at_utc = m1.close_time
                        target.invalidation_reason = "REACHED_BEFORE_ORB_TRIGGER"
                        setup.invalid_reason = "OBJETIVO_ALCANZADO_ANTES_DE_ENTRAR"
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.SETUP_INVALIDATED,
                                f"Setup ORB invalidado: el precio alcanzó el objetivo {target.level_type} ({target.price}) antes de completar el retesteo.",
                                candles=[m1],
                                prices={"target_price": target.price},
                                rejection_code=RejectionCode.INSUFFICIENT_TARGET_SPACE.value,
                            )
                        )
                        break

                # Actualizar extremo completo del retesteo (desde breakout_bar.close_time hasta la vela de gatillo inclusive)
                if setup.direction == Side.BUY:
                    setup.retest_extreme = m1.low if setup.retest_extreme is None else min(setup.retest_extreme, m1.low)
                    touched = m1.low <= setup.breakout_level + retest_tol
                    closed_ok = m1.close > setup.breakout_level and m1.close > m1.open
                else:
                    setup.retest_extreme = m1.high if setup.retest_extreme is None else max(setup.retest_extreme, m1.high)
                    touched = m1.high >= setup.breakout_level - retest_tol
                    closed_ok = m1.close < setup.breakout_level and m1.close < m1.open

                if touched:
                    setup.retest_touched = True

                if setup.retest_touched and closed_ok:
                    setup.trigger_bar = m1
                    assert setup.retest_extreme is not None
                    spread_est = observed_spread_px if observed_spread_px > 0 else (max(0, int(m1.spread)) * tick_size)
                    sl_final, piv_used, piv_tm, sl_before, sl_audit = self._compute_structural_sl(
                        direction=setup.direction,
                        retest_extreme=setup.retest_extreme,
                        entry_close=m1.close,
                        breakout_close_utc=setup.breakout_bar.close_time,
                        m5_pivots=m5_pivots,
                        trigger_close_utc=m1.close_time,
                        tick_size=tick_size,
                        observed_spread_px=spread_est,
                    )
                    setup.sl_price = sl_final
                    setup.structural_pivot_used = piv_used
                    setup.structural_pivot_time = piv_tm
                    setup.sl_before_margin = sl_before
                    setup.sl_audit = sl_audit

                    sl_valid = (sl_final < m1.close) if setup.direction == Side.BUY else (sl_final > m1.close)
                    if not sl_valid:
                        setup.invalid_reason = "SL_INVALIDO"
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.SETUP_INVALIDATED,
                                "Setup ORB invalidado: SL estructural inválido respecto al cierre de gatillo.",
                                candles=[m1],
                                rejection_code=RejectionCode.EXECUTION_ERROR.value,
                            )
                        )
                        break

                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.VALIDATING_TRADE,
                            f"Retesteo completo y gatillo M1 confirmados sobre {setup.breakout_level} (cierre {m1.close}, SL estructural {sl_final}). Validando TP fijo 4R y riesgo.",
                            candles=[m1],
                            prices={"trigger_close": m1.close, "sl": sl_final, "retest_extreme": setup.retest_extreme},
                            decision_data={"sl_audit": sl_audit, "engine_version": ENGINE_VERSION},
                        )
                    )
                    signals.append(
                        ORBSignal(
                            setup_id=setup.setup_id,
                            shared_key=setup.shared_key,
                            symbol="NAS100",
                            direction=setup.direction,
                            operational_date=setup.operational_date,
                            or_high=setup.or_high,
                            or_low=setup.or_low,
                            breakout_level=setup.breakout_level,
                            breakout_bar=setup.breakout_bar,
                            retest_extreme=setup.retest_extreme,
                            trigger_bar=m1,
                            sl_price=sl_final,
                            session_name="NUEVA_YORK_ORB",
                            human_reason=(
                                f"ORB {setup.direction.value}: rompimiento M5 de {'ORH' if setup.direction == Side.BUY else 'ORL'} "
                                f"({setup.breakout_level}), retesteo completo (extremo {setup.retest_extreme}"
                                + (f", pivote M5 {piv_used}" if piv_used is not None else "")
                                + f") y gatillo M1 en {m1.close}."
                            ),
                            sl_audit=sl_audit,
                            structural_pivot_used=piv_used,
                            sl_before_margin=sl_before,
                        )
                    )
                    break
                elif touched and setup.state == SetupState.WAITING_RETEST:
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.RETEST_DETECTED,
                            f"Retesteo del límite {setup.breakout_level} detectado. Esperando cierre M1 {'alcista' if setup.direction == Side.BUY else 'bajista'} fuera del rango.",
                            candles=[m1],
                        )
                    )
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.WAITING_TRIGGER,
                            f"Esperando confirmación M1 {'alcista' if setup.direction == Side.BUY else 'bajista'} más allá de {setup.breakout_level}.",
                            candles=[m1],
                        )
                    )

            if (
                setup.state in (SetupState.WAITING_RETEST, SetupState.RETEST_DETECTED, SetupState.WAITING_TRIGGER)
                and now_utc > setup.retest_deadline_utc
            ):
                setup.invalid_reason = "RETESTEO_FUERA_DE_TIEMPO"
                transitions.append(
                    self._transition(
                        setup,
                        SetupState.SETUP_EXPIRED,
                        "Setup ORB expirado: venció la ventana de 15 minutos sin retesteo y gatillo M1 confirmado.",
                        rejection_code=RejectionCode.CONFIRMATION_TIMEOUT.value,
                    )
                )

        return or_state, signals, transitions
