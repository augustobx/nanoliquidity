"""Abstracción determinista de reloj para compartir exactamente el mismo motor entre DEMO y BACKTEST."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Protocol

from .time_utils import UTC


class Clock(Protocol):
    is_virtual: bool

    def now_utc(self) -> float: ...
    def now_dt(self) -> datetime: ...
    def iso_now(self) -> str: ...
    def sleep(self, seconds: float) -> None: ...


class RealClock:
    """Reloj en tiempo real conectado al sistema operativo para MONITOR_ONLY / DEMO_ORDERS."""

    is_virtual: bool = False

    def now_utc(self) -> float:
        return time.time()

    def now_dt(self) -> datetime:
        return datetime.now(tz=UTC)

    def iso_now(self) -> str:
        return self.now_dt().isoformat()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class VirtualClock:
    """Reloj histórico determinista para replay cronológico y backtesting sin pausas reales."""

    is_virtual: bool = True

    def __init__(self, initial_utc: float = 0.0) -> None:
        self._now = float(initial_utc)

    def set_time(self, ts_utc: float) -> None:
        if float(ts_utc) < self._now:
            raise ValueError(f"El reloj virtual no puede retroceder ({ts_utc} < {self._now})")
        self._now = float(ts_utc)

    def advance_by(self, delta_seconds: float) -> None:
        if delta_seconds < 0:
            raise ValueError("Delta temporal negativo no permitido")
        self._now += float(delta_seconds)

    def now_utc(self) -> float:
        return self._now

    def now_dt(self) -> datetime:
        return datetime.fromtimestamp(self._now, tz=UTC)

    def iso_now(self) -> str:
        return self.now_dt().isoformat()

    def sleep(self, seconds: float) -> None:
        # En backtest no se introducen pausas reales; el tiempo solo avanza por el replay.
        return None
