"""Gestor de feed de mercado, velas cerradas y validación estricta de integridad."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .models import Bar, QuoteTick, SymbolSpec
from .mt5_gateway import MT5Gateway
from .smc_core import build_causal_h4_bars
from .time_utils import TIMEFRAME_SECONDS, TZ_NY, UTC


@dataclass
class SymbolFeedSnapshot:
    symbol: str
    broker_symbol: str
    spec: SymbolSpec | None
    quote: QuoteTick | None
    quote_fresh: bool
    market_open: bool
    feed_ok: bool
    reason: str
    spread_ticks: float | None = None
    bars: dict[str, list[Bar]] = field(default_factory=dict)  # Solo velas cerradas
    all_bars: dict[str, list[Bar]] = field(default_factory=dict)  # Incluye vela en formación para visualización
    data_gaps: dict[str, list[str]] = field(default_factory=dict)


def filter_closed_bars(bars: list[Bar], now_utc: float) -> list[Bar]:
    """Filtra estrictamente velas cuyo cierre ya ocurrió (close_time <= now_utc)."""
    if not bars:
        return []
    now_i = int(now_utc)
    if bars[-1].close_time <= now_i and bars[0].close_time <= now_i:
        return bars
    cut = len(bars)
    while cut > 0 and bars[cut - 1].close_time > now_i:
        cut -= 1
    if cut > 0 and all(bars[i].close_time <= now_i for i in range(max(0, cut - 3), cut)):
        return bars[:cut]
    return [b for b in bars if b.close_time <= now_i]


def detect_bar_gaps(bars: list[Bar], timeframe: str, lookback_bars: int = 24) -> list[str]:
    """Detecta discontinuidades entre velas cerradas recientes dentro de una ventana continua esperada.

    Nota: no marca como error el cierre de fin de semana ni el corte diario de mantenimiento (16:55-18:00 NY).
    """
    if len(bars) < 2:
        return ["DATOS_INSUFICIENTES"]
    tf_sec = TIMEFRAME_SECONDS[timeframe]
    recent = bars[-lookback_bars:]
    gaps: list[str] = []
    for prev, curr in zip(recent, recent[1:]):
        diff = curr.open_time - prev.open_time
        if diff <= tf_sec:
            continue
        # Verificar si la pausa cae en mantenimiento diario (16:54-18:05 NY) o fin de semana
        prev_ny = datetime.fromtimestamp(prev.close_time, tz=UTC).astimezone(TZ_NY)
        curr_ny = datetime.fromtimestamp(curr.open_time, tz=UTC).astimezone(TZ_NY)
        is_weekend = (prev_ny.weekday() == 4 and curr_ny.weekday() == 6) or (
            prev_ny.weekday() in (4, 5, 6) and diff >= 36 * 3600
        )
        is_daily_break = (
            16 <= prev_ny.hour <= 17
            and 17 <= curr_ny.hour <= 18
            and diff <= 90 * 60
        )
        if not is_weekend and not is_daily_break:
            gaps.append(f"Hueco {timeframe} entre {prev.open_time} y {curr.open_time} ({diff}s)")
    return gaps


def check_interval_completeness(
    m1_bars: list[Bar], start_utc: int, end_utc: int
) -> tuple[bool, int, int, list[int]]:
    """Comprueba si existen todas las velas M1 cerradas esperadas en [start_utc, end_utc)."""
    expected_opens = list(range(start_utc, end_utc, 60))
    present = {b.open_time for b in m1_bars if start_utc <= b.open_time < end_utc and b.close_time <= end_utc}
    missing = [t for t in expected_opens if t not in present]
    return len(missing) == 0, len(present), len(expected_opens), missing


class MarketDataService:
    """Recolecta y valida velas M1/M5/M15/H1 y cotizaciones ejecutables por instrumento."""

    def __init__(self, gateway: MT5Gateway, cfg: dict[str, Any]) -> None:
        self.gw = gateway
        self.cfg = cfg

    def fetch_symbol_snapshot(self, symbol: str, now_utc: float) -> SymbolFeedSnapshot:
        sym_cfg = self.cfg["symbols"][symbol]
        broker_symbol = sym_cfg["broker_symbol"]
        spec = self.gw.ensure_symbol(broker_symbol)
        if spec is None:
            return SymbolFeedSnapshot(
                symbol=symbol,
                broker_symbol=broker_symbol,
                spec=None,
                quote=None,
                quote_fresh=False,
                market_open=False,
                feed_ok=False,
                reason=f"Símbolo {broker_symbol} no disponible en MT5",
            )

        quote = self.gw.get_tick(symbol, broker_symbol)
        max_age = float(self.cfg["execution"]["max_quote_age_seconds"])
        if quote is None or quote.bid <= 0 or quote.ask <= quote.bid:
            quote_fresh = False
            market_open = False
            quote_reason = "Sin cotización válida en MT5"
            spread_ticks = None
        else:
            age = now_utc - quote.time_utc
            spread_ticks = round((quote.ask - quote.bid) / spec.trade_tick_size, 2) if spec.trade_tick_size > 0 else None
            if age < -5.0:
                quote_fresh = False
                market_open = False
                quote_reason = f"Timestamp de cotización adelantado ({age:.1f}s)"
            elif age > max_age:
                quote_fresh = False
                market_open = False
                quote_reason = f"Cotización obsoleta ({age:.1f}s > {max_age:.1f}s; mercado cerrado o feed detenido)"
            elif spec.trade_mode != 4:
                quote_fresh = True
                market_open = False
                quote_reason = f"Instrumento no operable en modo completo (trade_mode={spec.trade_mode})"
            else:
                quote_fresh = True
                market_open = True
                quote_reason = "Cotización fresca y mercado abierto"

        # Cargar velas históricas suficientes para sesiones, PDH/PDL, estructura H4/H1 y M1/M5
        counts = {"M1": 2000, "M5": 1500, "M15": 600, "H1": 400, "H4": 200}
        all_bars: dict[str, list[Bar]] = {}
        closed_bars: dict[str, list[Bar]] = {}
        data_gaps: dict[str, list[str]] = {}

        for tf, count in counts.items():
            raw = self.gw.get_bars(symbol, broker_symbol, tf, count)
            if (raw is None or len(raw) == 0) and tf == "H4":
                # Respaldo causal determinista cuando H4 no se provee directamente (e.g. almacén Parquet M1..H1)
                syn_h4 = build_causal_h4_bars(closed_bars.get("H1", []), int(now_utc))
                all_bars["H4"] = syn_h4
                closed_bars["H4"] = syn_h4
                continue
            if raw is None or len(raw) == 0:
                all_bars[tf] = []
                closed_bars[tf] = []
                data_gaps[tf] = [f"Sin historial {tf} disponible"]
                continue
            raw_sorted = (
                raw
                if (len(raw) < 2 or all(raw[i].open_time <= raw[i + 1].open_time for i in range(len(raw) - 1)))
                else sorted(raw, key=lambda b: b.open_time)
            )
            all_bars[tf] = raw_sorted
            closed = filter_closed_bars(raw_sorted, now_utc)
            closed_bars[tf] = closed
            gaps = detect_bar_gaps(closed, tf, lookback_bars=12 if tf in ("M1", "M5") else 8)
            if gaps:
                data_gaps[tf] = gaps

        min_req = {"M1": 30, "M5": 20, "M15": 10, "H1": 20}
        insufficient = [tf for tf, mn in min_req.items() if len(closed_bars.get(tf, [])) < mn]
        feed_ok = quote_fresh and market_open and not insufficient and not data_gaps.get("M5") and not data_gaps.get("M1")
        if insufficient:
            reason = f"Datos históricos insuficientes en {', '.join(insufficient)}"
        elif data_gaps.get("M1") or data_gaps.get("M5"):
            reason = f"{quote_reason}; advertencia de discontinuidad en velas"
        else:
            reason = quote_reason

        return SymbolFeedSnapshot(
            symbol=symbol,
            broker_symbol=broker_symbol,
            spec=spec,
            quote=quote,
            quote_fresh=quote_fresh,
            market_open=market_open,
            feed_ok=feed_ok,
            reason=reason,
            spread_ticks=spread_ticks,
            bars=closed_bars,
            all_bars=all_bars,
            data_gaps=data_gaps,
        )
