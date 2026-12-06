"""Fixtures y simulador determinista de MT5 para pruebas automatizadas controladas."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nanoliquidity.config import load_config, save_config_atomic
from nanoliquidity.models import Bar, QuoteTick, SymbolSpec
from nanoliquidity.mt5_gateway import AccountValidation
from nanoliquidity.time_utils import TIMEFRAME_SECONDS, UTC, utc_to_mt5_server_dt


ROOT_DIR = Path(__file__).resolve().parent.parent


def make_bar(
    symbol: str,
    tf: str,
    open_time_utc: int,
    o: float,
    h: float,
    l: float,
    c: float,
    vol: int = 100,
) -> Bar:
    return Bar(
        symbol=symbol,
        timeframe=tf,
        open_time=open_time_utc,
        close_time=open_time_utc + TIMEFRAME_SECONDS[tf],
        open=o,
        high=h,
        low=l,
        close=c,
        tick_volume=vol,
    )


def default_xau_spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="XAUUSD",
        broker_symbol="XAUUSD",
        digits=2,
        point=0.01,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        trade_tick_value_profit=1.0,
        trade_tick_value_loss=1.0,
        trade_contract_size=100.0,
        volume_min=0.01,
        volume_max=50.0,
        volume_step=0.01,
        trade_stops_level=0,
        trade_freeze_level=0,
        trade_mode=4,
        filling_mode=2,
        swap_long=-72.62,
        swap_short=24.06,
        swap_mode=1,
    )


def default_nas_spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="NAS100",
        broker_symbol="NAS100",
        digits=1,
        point=0.1,
        trade_tick_size=0.1,
        trade_tick_value=0.1,
        trade_tick_value_profit=0.1,
        trade_tick_value_loss=0.1,
        trade_contract_size=1.0,
        volume_min=0.1,
        volume_max=100.0,
        volume_step=0.1,
        trade_stops_level=0,
        trade_freeze_level=0,
        trade_mode=4,
        filling_mode=2,
        swap_long=-6.44,
        swap_short=1.44,
        swap_mode=5,
    )


class FakeMT5Gateway:
    """Gateway MT5 en memoria completamente determinista para pruebas unitarias e integración."""

    def __init__(self) -> None:
        self.initialized = True
        self.account = AccountValidation(
            ok=True,
            account_key="Pepperstone-Demo:61646307",
            login=61646307,
            server="Pepperstone-Demo",
            company="Pepperstone Group Limited",
            currency="USD",
            trade_mode=0,
            margin_mode=2,
            balance=10000.0,
            equity=10000.0,
            margin_free=10000.0,
            trade_allowed=True,
            trade_expert=True,
            terminal_connected=True,
            terminal_trade_allowed=True,
            tradeapi_disabled=False,
            reason="OK",
        )
        self.specs: dict[str, SymbolSpec] = {
            "XAUUSD": default_xau_spec(),
            "NAS100": default_nas_spec(),
        }
        self.ticks: dict[str, QuoteTick] = {}
        self.bars: dict[tuple[str, str], list[Bar]] = {}
        self.positions: list[SimpleNamespace] = []
        self.orders: list[SimpleNamespace] = []
        self.deals: list[SimpleNamespace] = []
        self._seq = 5000
        self.next_order_check_retcode = 0
        self.next_order_send_override: Any = None
        self.next_sltp_fail = False
        self.next_close_fail = False
        self.fill_slippage_delta: float = 0.0
        self.partial_fill_ratio: float = 1.0
        self.omit_sl_tp_on_open: bool = False
        self.last_error_val: Any = (1, "OK")
        self.now_utc: int = 1796380000

    def initialize(self) -> bool:
        return self.initialized

    def shutdown(self) -> None:
        pass

    def last_error(self) -> Any:
        return self.last_error_val

    def validate_account(self, broker_substr: str, require_demo: bool, require_usd: bool, require_hedge: bool, require_trade_permissions: bool) -> AccountValidation:
        a = self.account
        reasons = []
        if not a.terminal_connected:
            reasons.append("Terminal desconectado")
        if broker_substr.lower() not in a.company.lower():
            reasons.append("Broker distinto")
        if require_demo and a.trade_mode != 0:
            reasons.append("Cuenta real rechazada")
        if require_usd and a.currency != "USD":
            reasons.append("Moneda distinta de USD")
        if require_hedge and a.margin_mode != 2:
            reasons.append("Cuenta Netting rechazada")
        if require_trade_permissions and (not a.trade_allowed or not a.trade_expert or a.tradeapi_disabled):
            reasons.append("Trading API deshabilitado")
        return AccountValidation(
            ok=len(reasons) == 0,
            account_key=a.account_key,
            login=a.login,
            server=a.server,
            company=a.company,
            currency=a.currency,
            trade_mode=a.trade_mode,
            margin_mode=a.margin_mode,
            balance=a.balance,
            equity=a.equity,
            margin_free=a.margin_free,
            trade_allowed=a.trade_allowed,
            trade_expert=a.trade_expert,
            terminal_connected=a.terminal_connected,
            terminal_trade_allowed=a.terminal_trade_allowed,
            tradeapi_disabled=a.tradeapi_disabled,
            reason="; ".join(reasons) if reasons else "OK",
        )

    def ensure_symbol(self, broker_symbol: str) -> SymbolSpec | None:
        return self.specs.get(broker_symbol)

    def get_tick(self, symbol: str, broker_symbol: str) -> QuoteTick | None:
        return self.ticks.get(broker_symbol)

    def get_bars(self, symbol: str, broker_symbol: str, timeframe: str, count: int) -> list[Bar] | None:
        arr = self.bars.get((broker_symbol, timeframe))
        if arr is None:
            return None
        return arr[-count:]

    def get_bars_range(self, symbol: str, broker_symbol: str, timeframe: str, start_utc: datetime, end_utc: datetime) -> list[Bar] | None:
        arr = self.bars.get((broker_symbol, timeframe))
        if arr is None:
            return None
        s = int(start_utc.timestamp())
        e = int(end_utc.timestamp())
        return [b for b in arr if s <= b.open_time <= e]

    def calc_profit(self, order_type: int, broker_symbol: str, volume: float, price_open: float, price_close: float) -> float | None:
        spec = self.specs.get(broker_symbol)
        if spec is None or volume <= 0:
            return None
        ticks = (price_close - price_open) / spec.trade_tick_size
        if order_type == 1:  # SELL
            ticks = -ticks
        return round(ticks * spec.trade_tick_value * volume, 4)

    def calc_margin(self, order_type: int, broker_symbol: str, volume: float, price: float) -> float | None:
        spec = self.specs.get(broker_symbol)
        if spec is None:
            return None
        # Margen realista para leverage 200
        return round((volume * spec.trade_contract_size * price) / 200.0, 2)

    def positions_get(self) -> list[Any] | None:
        return list(self.positions)

    def orders_get(self) -> list[Any] | None:
        return list(self.orders)

    def history_deals_get(self, start_utc: datetime, end_utc: datetime, position_id: int | None = None, ticket: int | None = None) -> list[Any] | None:
        if position_id is not None:
            return [d for d in self.deals if d.position_id == position_id]
        if ticket is not None:
            return [d for d in self.deals if d.order == ticket]
        return list(self.deals)

    def order_check(self, request: dict[str, Any]) -> Any:
        return SimpleNamespace(retcode=self.next_order_check_retcode)

    def order_send(self, request: dict[str, Any]) -> Any:
        if self.next_order_send_override is not None:
            fn = self.next_order_send_override
            self.next_order_send_override = None
            return fn(self, request) if callable(fn) else fn

        action = request.get("action")
        if action == 6:  # SLTP
            if self.next_sltp_fail:
                self.next_sltp_fail = False
                return SimpleNamespace(retcode=10016, order=0, deal=0, volume=0.0, price=0.0, comment="Invalid stops")
            for p in self.positions:
                if p.ticket == request["position"]:
                    p.sl = request["sl"]
                    p.tp = request["tp"]
                    return SimpleNamespace(retcode=10009, order=p.ticket, deal=0, volume=p.volume, price=p.price_open, comment="SLTP updated")
            return SimpleNamespace(retcode=10013, order=0, deal=0, volume=0.0, price=0.0, comment="Not found")

        # Cierre de posición existente
        if "position" in request:
            if self.next_close_fail:
                return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="Close rejected")
            pos_tk = request["position"]
            p = next((x for x in self.positions if x.ticket == pos_tk), None)
            if p is None:
                return SimpleNamespace(retcode=10013, order=0, deal=0, volume=0.0, price=0.0, comment="Position not found")
            self.positions = [x for x in self.positions if x.ticket != pos_tk]
            self._seq += 1
            order_id = self._seq
            self._seq += 1
            deal_id = self._seq
            pnl = self.calc_profit(p.type, p.symbol, p.volume, p.price_open, request["price"]) or 0.0
            srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(self.now_utc, tz=UTC)).timestamp())
            self.deals.append(
                SimpleNamespace(
                    ticket=deal_id,
                    order=order_id,
                    position_id=p.identifier,
                    symbol=p.symbol,
                    magic=p.magic,
                    entry=1,
                    type=request["type"],
                    volume=p.volume,
                    price=request["price"],
                    profit=pnl,
                    commission=-round(7.34 * p.volume / 2.0, 2) if p.symbol == "XAUUSD" else 0.0,
                    swap=0.0,
                    fee=0.0,
                    time=srv_ts,
                    comment=request.get("comment", ""),
                    reason=0,
                )
            )
            return SimpleNamespace(retcode=10009, order=order_id, deal=deal_id, volume=p.volume, price=request["price"], comment="Closed")

        # Apertura nueva
        self._seq += 1
        order_id = self._seq
        self._seq += 1
        deal_id = self._seq
        vol = round(request["volume"] * self.partial_fill_ratio, 2)
        rc = 10010 if self.partial_fill_ratio < 1.0 else 10009
        fill_price = request["price"] + self.fill_slippage_delta
        srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(self.now_utc, tz=UTC)).timestamp())
        sl = 0.0 if self.omit_sl_tp_on_open else request["sl"]
        tp = 0.0 if self.omit_sl_tp_on_open else request["tp"]
        pos = SimpleNamespace(
            ticket=order_id,
            identifier=order_id,
            symbol=request["symbol"],
            magic=request["magic"],
            type=request["type"],
            volume=vol,
            price_open=fill_price,
            price_current=fill_price,
            sl=sl,
            tp=tp,
            profit=0.0,
            swap=0.0,
            time=srv_ts,
            comment=request.get("comment", ""),
        )
        self.positions.append(pos)
        self.deals.append(
            SimpleNamespace(
                ticket=deal_id,
                order=order_id,
                position_id=order_id,
                symbol=request["symbol"],
                magic=request["magic"],
                entry=0,
                type=request["type"],
                volume=vol,
                price=fill_price,
                profit=0.0,
                commission=-round(7.34 * vol / 2.0, 2) if request["symbol"] == "XAUUSD" else 0.0,
                swap=0.0,
                fee=0.0,
                time=srv_ts,
                comment=request.get("comment", ""),
                reason=0,
            )
        )
        return SimpleNamespace(retcode=rc, order=order_id, deal=deal_id, volume=vol, price=fill_price, comment="Filled")

    def resolve_filling_mode(self, spec: SymbolSpec) -> int:
        return 2


@pytest.fixture()
def temp_env(tmp_path: Path):
    base_cfg = load_config(ROOT_DIR / "config.example.json")
    cfg = copy.deepcopy(base_cfg)
    cfg["db_path"] = str(tmp_path / "test.sqlite3")
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    gw = FakeMT5Gateway()
    return tmp_path, cfg_path, cfg, gw
