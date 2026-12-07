"""Pasarela profesional y verificable hacia MetaTrader 5."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from .models import Bar, QuoteTick, SymbolSpec
from .time_utils import (
    TIMEFRAME_SECONDS,
    UTC,
    mt5_server_msc_to_utc_msc,
    mt5_server_ts_to_utc,
    pepperstone_server_offset_seconds,
    utc_to_mt5_server_dt,
)


RETCODE_DESCRIPTIONS: dict[int, str] = {
    10004: "REQUOTE: Recotización del broker",
    10006: "REJECT: Solicitud rechazada",
    10007: "CANCEL: Solicitud cancelada",
    10008: "PLACED: Orden colocada",
    10009: "DONE: Solicitud ejecutada completamente",
    10010: "DONE_PARTIAL: Ejecución parcial",
    10011: "ERROR: Error al procesar solicitud",
    10012: "TIMEOUT: Tiempo de espera agotado",
    10013: "INVALID: Solicitud inválida",
    10014: "INVALID_VOLUME: Volumen inválido",
    10015: "INVALID_PRICE: Precio inválido",
    10016: "INVALID_STOPS: Niveles SL/TP inválidos",
    10017: "TRADE_DISABLED: Trading deshabilitado",
    10018: "MARKET_CLOSED: Mercado cerrado",
    10019: "NO_MONEY: Margen insuficiente",
    10020: "PRICE_CHANGED: Precio cambió",
    10021: "PRICE_OFF: Sin cotizaciones",
    10024: "TOO_MANY_REQUESTS: Demasiadas solicitudes",
    10026: "SERVER_DISABLES_AT: AutoTrading deshabilitado por el servidor",
    10027: "CLIENT_DISABLES_AT: AutoTrading deshabilitado en el terminal",
    10028: "LOCKED: Solicitud bloqueada",
    10029: "FROZEN: Orden/posición congelada",
    10030: "INVALID_FILL: Política de llenado incompatible",
    10031: "CONNECTION: Sin conexión con servidor comercial",
    10032: "ONLY_REAL: Solo permitido en cuenta real",
}


@dataclass(frozen=True)
class AccountValidation:
    ok: bool
    account_key: str
    login: int
    server: str
    company: str
    currency: str
    trade_mode: int
    margin_mode: int
    balance: float
    equity: float
    margin_free: float
    trade_allowed: bool
    trade_expert: bool
    terminal_connected: bool
    terminal_trade_allowed: bool
    tradeapi_disabled: bool
    reason: str


class MT5Gateway(Protocol):
    def initialize(self) -> bool: ...
    def shutdown(self) -> None: ...
    def last_error(self) -> Any: ...
    def validate_account(self, broker_substr: str, require_demo: bool, require_usd: bool, require_hedge: bool, require_trade_permissions: bool) -> AccountValidation: ...
    def ensure_symbol(self, broker_symbol: str) -> SymbolSpec | None: ...
    def get_tick(self, symbol: str, broker_symbol: str) -> QuoteTick | None: ...
    def get_bars(self, symbol: str, broker_symbol: str, timeframe: str, count: int) -> list[Bar] | None: ...
    def get_bars_range(self, symbol: str, broker_symbol: str, timeframe: str, start_utc: datetime, end_utc: datetime) -> list[Bar] | None: ...
    def calc_profit(self, order_type: int, broker_symbol: str, volume: float, price_open: float, price_close: float) -> float | None: ...
    def calc_margin(self, order_type: int, broker_symbol: str, volume: float, price: float) -> float | None: ...
    def positions_get(self) -> list[Any] | None: ...
    def orders_get(self) -> list[Any] | None: ...
    def history_deals_get(self, start_utc: datetime, end_utc: datetime, position_id: int | None = None, ticket: int | None = None) -> list[Any] | None: ...
    def order_check(self, request: dict[str, Any]) -> Any: ...
    def order_send(self, request: dict[str, Any]) -> Any: ...
    def resolve_filling_mode(self, spec: SymbolSpec) -> int: ...


class RealMT5Gateway:
    """Implementación real contra la biblioteca oficial MetaTrader5."""

    def __init__(self) -> None:
        import MetaTrader5 as mt5

        self.mt5 = mt5
        self._tf_map = {
            "M1": mt5.TIMEFRAME_M1,
            "M5": mt5.TIMEFRAME_M5,
            "M15": mt5.TIMEFRAME_M15,
            "H1": mt5.TIMEFRAME_H1,
            "H4": mt5.TIMEFRAME_H4,
            "D1": mt5.TIMEFRAME_D1,
        }

    def initialize(self) -> bool:
        return bool(self.mt5.initialize(timeout=10000))

    def shutdown(self) -> None:
        self.mt5.shutdown()

    def last_error(self) -> Any:
        return self.mt5.last_error()

    def validate_account(
        self,
        broker_substr: str = "pepperstone",
        require_demo: bool = True,
        require_usd: bool = True,
        require_hedge: bool = True,
        require_trade_permissions: bool = False,
    ) -> AccountValidation:
        a = self.mt5.account_info()
        t = self.mt5.terminal_info()
        if a is None or t is None:
            return AccountValidation(
                ok=False, account_key="", login=0, server="", company="", currency="",
                trade_mode=-1, margin_mode=-1, balance=0.0, equity=0.0, margin_free=0.0,
                trade_allowed=False, trade_expert=False, terminal_connected=False,
                terminal_trade_allowed=False, tradeapi_disabled=True,
                reason=f"Terminal MT5 no disponible: {self.mt5.last_error()}",
            )
        ident = f"{a.server}:{a.login}"
        reasons: list[str] = []
        if not t.connected:
            reasons.append("Terminal MT5 desconectado del servidor")
        if broker_substr.lower() not in a.company.lower():
            reasons.append(f"Broker incompatible ({a.company}); se requiere {broker_substr}")
        if require_demo and a.trade_mode != 0:
            reasons.append(f"Cuenta NO DEMO bloqueada (trade_mode={a.trade_mode})")
        if require_usd and a.currency != "USD":
            reasons.append(f"Moneda inválida ({a.currency}); se requiere USD")
        if require_hedge and a.margin_mode != 2:
            reasons.append(f"Modo de cuenta inválido (margin_mode={a.margin_mode}); se requiere Hedge (2)")
        if require_trade_permissions:
            if not a.trade_allowed or not a.trade_expert:
                reasons.append("Trading algorítmico deshabilitado en cuenta MT5")
            if not t.trade_allowed or t.tradeapi_disabled:
                reasons.append("Trading Python/API deshabilitado en terminal MT5")
        return AccountValidation(
            ok=len(reasons) == 0,
            account_key=ident,
            login=int(a.login),
            server=str(a.server),
            company=str(a.company),
            currency=str(a.currency),
            trade_mode=int(a.trade_mode),
            margin_mode=int(a.margin_mode),
            balance=float(a.balance),
            equity=float(a.equity),
            margin_free=float(a.margin_free),
            trade_allowed=bool(a.trade_allowed),
            trade_expert=bool(a.trade_expert),
            terminal_connected=bool(t.connected),
            terminal_trade_allowed=bool(t.trade_allowed),
            tradeapi_disabled=bool(t.tradeapi_disabled),
            reason="; ".join(reasons) if reasons else "Cuenta DEMO Pepperstone USD Hedge validada",
        )

    def ensure_symbol(self, broker_symbol: str) -> SymbolSpec | None:
        if not self.mt5.symbol_select(broker_symbol, True):
            return None
        info = self.mt5.symbol_info(broker_symbol)
        if info is None:
            return None
        return SymbolSpec(
            symbol=broker_symbol,
            broker_symbol=str(info.name),
            digits=int(info.digits),
            point=float(info.point),
            trade_tick_size=float(info.trade_tick_size),
            trade_tick_value=float(info.trade_tick_value),
            trade_tick_value_profit=float(info.trade_tick_value_profit),
            trade_tick_value_loss=float(info.trade_tick_value_loss),
            trade_contract_size=float(info.trade_contract_size),
            volume_min=float(info.volume_min),
            volume_max=float(info.volume_max),
            volume_step=float(info.volume_step),
            trade_stops_level=int(info.trade_stops_level),
            trade_freeze_level=int(info.trade_freeze_level),
            trade_mode=int(info.trade_mode),
            filling_mode=int(info.filling_mode),
            swap_long=float(info.swap_long),
            swap_short=float(info.swap_short),
            swap_mode=int(info.swap_mode),
            currency_profit=str(info.currency_profit),
        )

    def get_tick(self, symbol: str, broker_symbol: str) -> QuoteTick | None:
        q = self.mt5.symbol_info_tick(broker_symbol)
        if q is None:
            return None
        utc_msc = mt5_server_msc_to_utc_msc(int(q.time_msc))
        utc_sec = utc_msc / 1000.0
        offset = pepperstone_server_offset_seconds(datetime.fromtimestamp(utc_sec, tz=UTC))
        return QuoteTick(
            symbol=symbol,
            time_utc=utc_sec,
            time_msc_utc=utc_msc,
            bid=float(q.bid),
            ask=float(q.ask),
            raw_time_msc=int(q.time_msc),
            server_offset_seconds=offset,
        )

    def _convert_rates(self, symbol: str, timeframe: str, raw: Any) -> list[Bar] | None:
        if raw is None:
            return None
        tf_sec = TIMEFRAME_SECONDS[timeframe]
        bars: list[Bar] = []
        for row in raw:
            open_utc = mt5_server_ts_to_utc(int(row["time"]))
            bars.append(
                Bar(
                    symbol=symbol,
                    timeframe=timeframe,
                    open_time=open_utc,
                    close_time=open_utc + tf_sec,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    tick_volume=int(row["tick_volume"]),
                    spread=int(row["spread"]),
                )
            )
        return bars

    def get_bars(self, symbol: str, broker_symbol: str, timeframe: str, count: int) -> list[Bar] | None:
        tf = self._tf_map[timeframe]
        raw = self.mt5.copy_rates_from_pos(broker_symbol, tf, 0, count)
        return self._convert_rates(symbol, timeframe, raw)

    def get_bars_range(
        self, symbol: str, broker_symbol: str, timeframe: str, start_utc: datetime, end_utc: datetime
    ) -> list[Bar] | None:
        tf = self._tf_map[timeframe]
        s_dt = utc_to_mt5_server_dt(start_utc)
        e_dt = utc_to_mt5_server_dt(end_utc)
        raw = self.mt5.copy_rates_range(broker_symbol, tf, s_dt, e_dt)
        return self._convert_rates(symbol, timeframe, raw)

    def calc_profit(self, order_type: int, broker_symbol: str, volume: float, price_open: float, price_close: float) -> float | None:
        val = self.mt5.order_calc_profit(order_type, broker_symbol, volume, price_open, price_close)
        return float(val) if val is not None else None

    def calc_margin(self, order_type: int, broker_symbol: str, volume: float, price: float) -> float | None:
        val = self.mt5.order_calc_margin(order_type, broker_symbol, volume, price)
        return float(val) if val is not None else None

    def positions_get(self) -> list[Any] | None:
        res = self.mt5.positions_get()
        return list(res) if res is not None else None

    def orders_get(self) -> list[Any] | None:
        res = self.mt5.orders_get()
        return list(res) if res is not None else None

    def history_deals_get(
        self,
        start_utc: datetime,
        end_utc: datetime,
        position_id: int | None = None,
        ticket: int | None = None,
    ) -> list[Any] | None:
        if position_id is not None:
            res = self.mt5.history_deals_get(position=position_id)
        elif ticket is not None:
            res = self.mt5.history_deals_get(ticket=ticket)
        else:
            res = self.mt5.history_deals_get(utc_to_mt5_server_dt(start_utc), utc_to_mt5_server_dt(end_utc))
        return list(res) if res is not None else None

    def order_check(self, request: dict[str, Any]) -> Any:
        return self.mt5.order_check(request)

    def order_send(self, request: dict[str, Any]) -> Any:
        return self.mt5.order_send(request)

    def resolve_filling_mode(self, spec: SymbolSpec) -> int:
        if spec.filling_mode & 2:
            return int(self.mt5.ORDER_FILLING_IOC)
        if spec.filling_mode & 1:
            return int(self.mt5.ORDER_FILLING_FOK)
        return int(self.mt5.ORDER_FILLING_RETURN)
