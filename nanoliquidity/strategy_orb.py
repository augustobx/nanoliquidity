"""Motor B: NAS100 Opening Range Breakout con retesteo obligatorio (V3 NASDAQ_OPENING_RANGE)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .clock import Clock, RealClock
from .market_data import check_interval_completeness
from .models import Bar, LevelStatus, LiquidityLevel, SetupState, Side
from .time_utils import TZ_NY, UTC, session_window_utc, us_observed_holiday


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
    retest_extreme: float | None = None
    retest_touched: bool = False
    trigger_bar: Bar | None = None
    sl_price: float | None = None
    shared_key: str = ""
    human_status: str = ""
    invalid_reason: str = ""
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


class NasdaqORBEngine:
    """Motor determinista de Opening Range Breakout (09:30-09:45 NY) con retesteo obligatorio hasta 11:00 NY."""

    def __init__(self, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.clock: Clock = clock or RealClock()
        self.ranges_by_date: dict[str, OpeningRangeState] = {}
        self.active_setups: dict[str, ORBSetup] = {}
        self.consumed_breakout_bars: set[tuple[str, str, int]] = set()
        self.last_m5_time: int = 0

    def _sl_price(self, direction: Side, retest_extreme: float, tick_size: float) -> float:
        buf = int(self.cfg["execution"]["sl_buffer_ticks"]) * tick_size
        raw = retest_extreme - buf if direction == Side.BUY else retest_extreme + buf
        steps = round(raw / tick_size)
        return round(steps * tick_size, 8)

    def _transition(
        self,
        setup: ORBSetup,
        new_state: SetupState,
        reason: str,
        candles: list[Bar] | None = None,
        prices: dict[str, Any] | None = None,
        decision_data: dict[str, Any] | None = None,
    ) -> ORBTransition:
        now_iso = self.clock.iso_now()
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

    def evaluate_opening_range(
        self,
        m1_bars: list[Bar],
        now_utc: int,
        holiday_events_today: list[str] | None = None,
    ) -> OpeningRangeState:
        """Construye y valida el Opening Range de 09:30 inclusive a 09:45 exclusive America/New_York."""
        orb_cfg = self.cfg["strategy_orb"]
        ny_date = datetime.fromtimestamp(now_utc, tz=UTC).astimezone(TZ_NY).date()
        op_date = ny_date.isoformat()
        start_utc, end_utc = session_window_utc(ny_date, orb_cfg["or_start_ny"], orb_cfg["or_end_ny"], TZ_NY)
        _, entry_end_utc = session_window_utc(ny_date, orb_cfg["or_start_ny"], orb_cfg["entry_end_ny"], TZ_NY)
        or_id = f"NAS100:OR:{op_date}"

        holiday_name = us_observed_holiday(ny_date)
        if holiday_name or (holiday_events_today and len(holiday_events_today) > 0):
            state = OpeningRangeState(
                or_id=or_id,
                symbol="NAS100",
                operational_date=op_date,
                start_utc=start_utc,
                end_utc=end_utc,
                entry_end_utc=entry_end_utc,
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
                f"Rango completo [{lo} - {hi}] (amplitud {round(hi - lo, 2)} pts)."
                if status == "COMPLETE"
                else "Ventana operativa ORB finalizada (posterior a 11:00 NY)."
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
    ) -> tuple[OpeningRangeState, list[ORBSignal], list[ORBTransition]]:
        """Evalúa el Opening Range, rompimientos M5, retesteos obligatorios y gatillos M1."""
        or_state = self.evaluate_opening_range(m1_bars, now_utc, holiday_events_today=holiday_events_today)
        transitions: list[ORBTransition] = []
        signals: list[ORBSignal] = []

        retest_win_sec = int(self.cfg["strategy_orb"]["retest_window_minutes"]) * 60
        retest_tol = int(self.cfg["execution"]["retest_tolerance_ticks"]) * tick_size

        # Expirar cualquier setup activo si terminó la ventana operativa de las 11:00 NY
        if now_utc > or_state.entry_end_utc:
            for setup in self.active_setups.values():
                if setup.operational_date == or_state.operational_date and setup.state in (
                    SetupState.WAITING_RETEST,
                    SetupState.RETEST_DETECTED,
                    SetupState.WAITING_TRIGGER,
                ):
                    setup.invalid_reason = "FIN_VENTANA_ORB_1100"
                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.SETUP_EXPIRED,
                            "Setup ORB expirado al finalizar la ventana de entradas (11:00 America/New_York).",
                        )
                    )
            return or_state, signals, transitions

        if or_state.status != "COMPLETE" or not or_state.integrity_ok:
            return or_state, signals, transitions
        assert or_state.or_high is not None and or_state.or_low is not None

        closed_m5 = [b for b in sorted(m5_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
        closed_m1 = [b for b in sorted(m1_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]

        # Solo velas M5 dentro de la ventana operativa [09:45, 11:00]
        win_m5 = [b for b in closed_m5 if b.open_time >= or_state.end_utc and b.close_time <= or_state.entry_end_utc]

        if self.last_m5_time == 0 and win_m5:
            scan_m5 = win_m5[-1:]
        else:
            scan_m5 = [b for b in win_m5 if b.open_time > self.last_m5_time]

        for idx, m5 in enumerate(win_m5):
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
                            )
                        )

            # 2) Detectar nuevos rompimientos M5 (no repetir órdenes sobre el mismo rompimiento)
            if m5 in scan_m5:
                # Verificar si ya existe un setup activo esperando retesteo para esta misma dirección en curso
                active_same_dir = any(
                    s.operational_date == or_state.operational_date
                    and s.state in (SetupState.WAITING_RETEST, SetupState.RETEST_DETECTED, SetupState.WAITING_TRIGGER)
                    for s in self.active_setups.values()
                )
                if not active_same_dir:
                    prev_m5 = win_m5[idx - 1] if idx > 0 else None
                    direction: Side | None = None
                    level_val = 0.0
                    if m5.close > or_state.or_high and (prev_m5 is None or prev_m5.close <= or_state.or_high):
                        direction = Side.BUY
                        level_val = or_state.or_high
                    elif m5.close < or_state.or_low and (prev_m5 is None or prev_m5.close >= or_state.or_low):
                        direction = Side.SELL
                        level_val = or_state.or_low

                    if direction is not None:
                        bkey = (or_state.operational_date, direction.value, m5.open_time)
                        if bkey not in self.consumed_breakout_bars:
                            self.consumed_breakout_bars.add(bkey)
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
                                )
                            )
                            self.active_setups[setup_id] = setup

        if win_m5:
            self.last_m5_time = max(self.last_m5_time, win_m5[-1].open_time)

        # 3) Procesar velas M1 para retesteo y gatillo dentro de la ventana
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
                if setup.state in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.READY_TO_EXECUTE):
                    break

                # Verificar si alcanzó la liquidez objetivo antes del gatillo
                target = self._nearest_target_price(setup.direction, setup.breakout_level, levels, m1.close_time)
                if target is not None:
                    if (setup.direction == Side.BUY and m1.high >= target.price) or (
                        setup.direction == Side.SELL and m1.low <= target.price
                    ):
                        setup.invalid_reason = "OBJETIVO_ALCANZADO_ANTES_DE_ENTRAR"
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.SETUP_INVALIDATED,
                                f"Setup ORB invalidado: el precio alcanzó el objetivo {target.level_type} ({target.price}) antes de completar el retesteo.",
                                candles=[m1],
                                prices={"target_price": target.price},
                            )
                        )
                        break

                # Actualizar extremo del retesteo (desde el cierre M5 del rompimiento en adelante)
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
                    setup.sl_price = self._sl_price(setup.direction, setup.retest_extreme, tick_size)
                    # Verificar validez estructural básica del SL respecto a la entrada
                    sl_valid = (
                        setup.sl_price < m1.close if setup.direction == Side.BUY else setup.sl_price > m1.close
                    )
                    if not sl_valid:
                        setup.invalid_reason = "SL_INVALIDO"
                        transitions.append(
                            self._transition(
                                setup,
                                SetupState.SETUP_INVALIDATED,
                                "Setup ORB invalidado: SL estructural inválido respecto al cierre de gatillo.",
                                candles=[m1],
                            )
                        )
                        break

                    transitions.append(
                        self._transition(
                            setup,
                            SetupState.VALIDATING_TRADE,
                            f"Retesteo y gatillo M1 confirmados sobre {setup.breakout_level} (cierre {m1.close}, SL {setup.sl_price}). Validando RR neto >= 4R y riesgo.",
                            candles=[m1],
                            prices={"trigger_close": m1.close, "sl": setup.sl_price, "retest_extreme": setup.retest_extreme},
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
                            sl_price=setup.sl_price,
                            session_name="NUEVA_YORK_ORB",
                            human_reason=(
                                f"ORB {setup.direction.value}: rompimiento M5 de {'ORH' if setup.direction == Side.BUY else 'ORL'} "
                                f"({setup.breakout_level}), retesteo con extremo en {setup.retest_extreme} y gatillo M1 en {m1.close}."
                            ),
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
                    )
                )

        return or_state, signals, transitions
