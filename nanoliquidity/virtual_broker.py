"""Adaptador de Broker Virtual compatible con MT5Gateway para replay cronológico fiel."""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import numpy as np

from .clock import VirtualClock
from .models import Bar, QuoteTick, SymbolSpec
from .mt5_gateway import AccountValidation
from .time_utils import TIMEFRAME_SECONDS, TZ_NY, UTC, utc_to_mt5_server_dt


@dataclass
class VirtualBrokerConfig:
    initial_balance_usd: float = 10000.0
    latency_ms: int = 0
    extra_slippage_ticks: int = 0
    commission_round_trip_per_lot: dict[str, float] = field(default_factory=lambda: {"XAUUSD": 7.34, "NAS100": 0.0})
    max_quote_age_seconds: float = 5.0
    leverage: int = 200
    enforce_tick_verification: bool = True


class VirtualBrokerGateway:
    """Simulador de broker MT5 determinista sin lógica estratégica, usando datos históricos reales."""

    def __init__(
        self,
        clock: VirtualClock,
        specs: dict[str, SymbolSpec],
        bars_by_sym_tf: dict[tuple[str, str], list[Bar]],
        ticks_by_sym: dict[str, dict[str, np.ndarray]] | None = None,
        vb_cfg: VirtualBrokerConfig | None = None,
    ) -> None:
        self.clock = clock
        self.specs = specs
        self.vb_cfg = vb_cfg or VirtualBrokerConfig()
        self.balance = float(self.vb_cfg.initial_balance_usd)
        self.initial_balance = float(self.vb_cfg.initial_balance_usd)
        self.positions: list[SimpleNamespace] = []
        self.orders: list[SimpleNamespace] = []
        self.deals: list[SimpleNamespace] = []
        self._seq = 10000
        self.last_error_val: Any = (1, "OK")

        # Índices ordenados para slicing O(log N) sin exposición futura
        self._bars: dict[tuple[str, str], list[Bar]] = {}
        self._bar_opens: dict[tuple[str, str], list[int]] = {}
        for k, arr in bars_by_sym_tf.items():
            s_arr = sorted(arr, key=lambda b: b.open_time)
            self._bars[k] = s_arr
            self._bar_opens[k] = [b.open_time for b in s_arr]

        # Ticks NumPy indexados por time_msc UTC
        self._ticks: dict[str, dict[str, np.ndarray]] = {}
        for sym, td in (ticks_by_sym or {}).items():
            self._ticks[sym] = td

        self._last_advance_utc: float = self.clock.now_utc()
        self._last_rollover_date_ny: str | None = None

        # Certificación e integridad por posición
        self.position_certification: dict[int, str] = {}  # VERIFIED | UNVERIFIABLE
        self.discontinuity_events: list[dict[str, Any]] = []
        self.execution_notes: list[dict[str, Any]] = []

    def initialize(self) -> bool:
        return True

    def shutdown(self) -> None:
        pass

    def last_error(self) -> Any:
        return self.last_error_val

    def _compute_equity_and_margin(self) -> tuple[float, float]:
        floating = 0.0
        used_margin = 0.0
        for p in self.positions:
            q = self.get_tick(p.symbol, p.symbol)
            mark = (q.bid if p.type == 0 else q.ask) if q else p.price_current
            pnl = self.calc_profit(p.type, p.symbol, p.volume, p.price_open, mark) or 0.0
            p.price_current = mark
            p.profit = pnl
            floating += pnl + float(p.swap)
            used_margin += self.calc_margin(p.type, p.symbol, p.volume, p.price_open) or 0.0
        equity = round(self.balance + floating, 4)
        free_margin = round(max(0.0, equity - used_margin), 4)
        return equity, free_margin

    def validate_account(
        self,
        broker_substr: str,
        require_demo: bool,
        require_usd: bool,
        require_hedge: bool,
        require_trade_permissions: bool,
    ) -> AccountValidation:
        equity, free_margin = self._compute_equity_and_margin()
        return AccountValidation(
            ok=True,
            account_key="Pepperstone-VirtualBacktest:99999999",
            login=99999999,
            server="Pepperstone-VirtualBacktest",
            company="Pepperstone Group Limited",
            currency="USD",
            trade_mode=0,
            margin_mode=2,
            balance=round(self.balance, 2),
            equity=round(equity, 2),
            margin_free=round(free_margin, 2),
            trade_allowed=True,
            trade_expert=True,
            terminal_connected=True,
            terminal_trade_allowed=True,
            tradeapi_disabled=False,
            reason="Cuenta Virtual de Backtesting validada",
        )

    def ensure_symbol(self, broker_symbol: str) -> SymbolSpec | None:
        return self.specs.get(broker_symbol)

    def _tick_at_or_before(self, symbol: str, ts_utc: float) -> QuoteTick | None:
        td = self._ticks.get(symbol)
        if td is not None and len(td["time_msc"]) > 0:
            target_ms = int(ts_utc * 1000)
            idx = int(np.searchsorted(td["time_msc"], target_ms, side="right")) - 1
            if idx >= 0:
                t_ms = int(td["time_msc"][idx])
                return QuoteTick(
                    symbol=symbol,
                    time_utc=t_ms / 1000.0,
                    time_msc_utc=t_ms,
                    bid=float(td["bid"][idx]),
                    ask=float(td["ask"][idx]),
                    raw_time_msc=t_ms,
                    server_offset_seconds=0,
                )

        # Respaldo únicamente si no existen ticks cargados para ese símbolo (nunca inventa ticks dentro de vela)
        bars_m1 = self._bars.get((symbol, "M1"))
        if bars_m1:
            opens = self._bar_opens[(symbol, "M1")]
            idx = bisect_right(opens, int(ts_utc)) - 1
            if idx >= 0:
                b = bars_m1[idx]
                spec = self.specs[symbol]
                spread_px = max(spec.trade_tick_size, b.spread * spec.point if b.spread > 0 else spec.trade_tick_size)
                # Si la vela ya cerró (close_time <= ts_utc), usar close; si no, no exponer el futuro close!
                if b.close_time <= int(ts_utc):
                    return QuoteTick(
                        symbol=symbol,
                        time_utc=float(b.close_time),
                        time_msc_utc=b.close_time * 1000,
                        bid=b.close,
                        ask=round(b.close + spread_px, spec.digits),
                    )
                return QuoteTick(
                    symbol=symbol,
                    time_utc=float(b.open_time),
                    time_msc_utc=b.open_time * 1000,
                    bid=b.open,
                    ask=round(b.open + spread_px, spec.digits),
                )
        return None

    def get_tick(self, symbol: str, broker_symbol: str) -> QuoteTick | None:
        return self._tick_at_or_before(broker_symbol, self.clock.now_utc())

    def get_bars(self, symbol: str, broker_symbol: str, timeframe: str, count: int) -> list[Bar] | None:
        key = (broker_symbol, timeframe)
        arr = self._bars.get(key)
        if not arr:
            return []
        opens = self._bar_opens[key]
        now_i = int(self.clock.now_utc())
        # Solo velas cuyo open_time <= now_utc (MarketDataService filtrará close_time <= now_utc para cerradas)
        idx = bisect_right(opens, now_i)
        start = max(0, idx - count)
        return arr[start:idx]

    def get_bars_range(
        self, symbol: str, broker_symbol: str, timeframe: str, start_utc: datetime, end_utc: datetime
    ) -> list[Bar] | None:
        key = (broker_symbol, timeframe)
        arr = self._bars.get(key)
        if not arr:
            return []
        opens = self._bar_opens[key]
        s_i = int(start_utc.timestamp())
        e_i = min(int(end_utc.timestamp()), int(self.clock.now_utc()))
        lo = bisect_right(opens, s_i - 1)
        hi = bisect_right(opens, e_i)
        return arr[lo:hi]

    def calc_profit(
        self, order_type: int, broker_symbol: str, volume: float, price_open: float, price_close: float
    ) -> float | None:
        spec = self.specs.get(broker_symbol)
        if spec is None or volume <= 0 or not (math.isfinite(price_open) and math.isfinite(price_close)):
            return None
        if spec.trade_tick_size <= 0:
            return None
        ticks = (price_close - price_open) / spec.trade_tick_size
        if order_type == 1:  # SELL
            ticks = -ticks
        tv = spec.trade_tick_value_loss if ticks < 0 and spec.trade_tick_value_loss > 0 else spec.trade_tick_value
        return round(ticks * tv * volume, 4)

    def calc_margin(self, order_type: int, broker_symbol: str, volume: float, price: float) -> float | None:
        spec = self.specs.get(broker_symbol)
        if spec is None or volume <= 0 or price <= 0:
            return None
        return round((volume * spec.trade_contract_size * price) / float(self.vb_cfg.leverage), 2)

    def positions_get(self) -> list[Any] | None:
        self._compute_equity_and_margin()
        return list(self.positions)

    def orders_get(self) -> list[Any] | None:
        return list(self.orders)

    def history_deals_get(
        self,
        start_utc: datetime,
        end_utc: datetime,
        position_id: int | None = None,
        ticket: int | None = None,
    ) -> list[Any] | None:
        if position_id is not None:
            return [d for d in self.deals if d.position_id == position_id]
        if ticket is not None:
            return [d for d in self.deals if d.order == ticket]
        return list(self.deals)

    def resolve_filling_mode(self, spec: SymbolSpec) -> int:
        return 2

    def order_check(self, request: dict[str, Any]) -> Any:
        sym = str(request["symbol"])
        spec = self.specs.get(sym)
        if spec is None:
            return SimpleNamespace(retcode=10013)
        vol = float(request.get("volume", 0.0))
        if vol < spec.volume_min - 1e-9 or vol > spec.volume_max + 1e-9:
            return SimpleNamespace(retcode=10014)
        _, free_margin = self._compute_equity_and_margin()
        margin = self.calc_margin(int(request["type"]), sym, vol, float(request["price"]))
        if margin is None or margin > free_margin:
            return SimpleNamespace(retcode=10019)
        return SimpleNamespace(retcode=0)

    def order_send(self, request: dict[str, Any]) -> Any:
        action = int(request.get("action", 1))
        sym = str(request["symbol"])
        spec = self.specs.get(sym)
        if spec is None:
            return SimpleNamespace(retcode=10013, order=0, deal=0, volume=0.0, price=0.0, comment="Unknown symbol")

        if action == 6:  # TRADE_ACTION_SLTP
            pos_tk = int(request["position"])
            p = next((x for x in self.positions if x.ticket == pos_tk), None)
            if p is None:
                return SimpleNamespace(retcode=10013, order=0, deal=0, volume=0.0, price=0.0, comment="Not found")
            p.sl = float(request["sl"])
            p.tp = float(request["tp"])
            return SimpleNamespace(retcode=10009, order=p.ticket, deal=0, volume=p.volume, price=p.price_open, comment="SLTP updated")

        # Cierre manual / semanal / correctivo
        if "position" in request:
            pos_tk = int(request["position"])
            p = next((x for x in self.positions if x.ticket == pos_tk), None)
            if p is None:
                return SimpleNamespace(retcode=10013, order=0, deal=0, volume=0.0, price=0.0, comment="Position not found")
            exec_t = self.clock.now_utc() + (self.vb_cfg.latency_ms / 1000.0)
            q = self._tick_at_or_before(sym, exec_t)
            if q is None:
                return SimpleNamespace(retcode=10021, order=0, deal=0, volume=0.0, price=0.0, comment="No quote")
            slip = self.vb_cfg.extra_slippage_ticks * spec.trade_tick_size
            close_price = (q.bid - slip) if p.type == 0 else (q.ask + slip)
            self._close_virtual_position(p, close_price, int(exec_t), str(request.get("comment", "")), reason_code=0)
            last_deal = self.deals[-1]
            return SimpleNamespace(retcode=10009, order=last_deal.order, deal=last_deal.ticket, volume=p.volume, price=close_price, comment="Closed")

        # Apertura de posición en cotización disponible en el instante simulado (+ latencia)
        exec_t = self.clock.now_utc() + (self.vb_cfg.latency_ms / 1000.0)
        q = self._tick_at_or_before(sym, exec_t)
        if q is None or q.bid <= 0 or q.ask <= q.bid:
            return SimpleNamespace(retcode=10021, order=0, deal=0, volume=0.0, price=0.0, comment="No quote")
        if (exec_t - q.time_utc) > self.vb_cfg.max_quote_age_seconds:
            return SimpleNamespace(retcode=10018, order=0, deal=0, volume=0.0, price=0.0, comment="Market closed or stale quote")

        vol = float(request["volume"])
        order_type = int(request["type"])
        slip = self.vb_cfg.extra_slippage_ticks * spec.trade_tick_size
        fill_price = (q.ask + slip) if order_type == 0 else (q.bid - slip)
        fill_price = round(fill_price, spec.digits)

        sl = float(request.get("sl") or 0.0)
        tp = float(request.get("tp") or 0.0)
        min_dist = max(spec.trade_stops_level, spec.trade_freeze_level) * spec.point
        if sl > 0 and ((order_type == 0 and q.bid - sl <= min_dist) or (order_type == 1 and sl - q.ask <= min_dist)):
            return SimpleNamespace(retcode=10016, order=0, deal=0, volume=0.0, price=0.0, comment="Invalid SL")

        _, free_margin = self._compute_equity_and_margin()
        req_margin = self.calc_margin(order_type, sym, vol, fill_price)
        if req_margin is None or req_margin > free_margin:
            return SimpleNamespace(retcode=10019, order=0, deal=0, volume=0.0, price=0.0, comment="No money")

        self._seq += 1
        order_id = self._seq
        self._seq += 1
        deal_id = self._seq

        comm_rt = float(self.vb_cfg.commission_round_trip_per_lot.get(sym, 0.0))
        half_comm = -round((comm_rt * vol) / 2.0, 4)
        self.balance = round(self.balance + half_comm, 4)

        srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(exec_t, tz=UTC)).timestamp())
        pos = SimpleNamespace(
            ticket=order_id,
            identifier=order_id,
            symbol=sym,
            magic=int(request["magic"]),
            type=order_type,
            volume=vol,
            price_open=fill_price,
            price_current=fill_price,
            sl=sl,
            tp=tp,
            profit=0.0,
            swap=0.0,
            time=srv_ts,
            open_utc=int(exec_t),
            comment=str(request.get("comment", "")),
        )
        self.positions.append(pos)
        self.position_certification[order_id] = "VERIFIED" if sym in self._ticks else "UNVERIFIABLE"
        self.deals.append(
            SimpleNamespace(
                ticket=deal_id,
                order=order_id,
                position_id=order_id,
                symbol=sym,
                magic=int(request["magic"]),
                entry=0,
                type=order_type,
                volume=vol,
                price=fill_price,
                profit=0.0,
                commission=half_comm,
                swap=0.0,
                fee=0.0,
                time=srv_ts,
                comment=str(request.get("comment", "")),
                reason=0,
            )
        )
        return SimpleNamespace(retcode=10009, order=order_id, deal=deal_id, volume=vol, price=fill_price, comment="Virtual filled")

    def advance_to(self, target_utc: float) -> None:
        """Avanza el reloj virtual procesando ticks, SL/TP, gaps y swaps rollover cronológicamente."""
        prev_utc = self._last_advance_utc
        if target_utc < prev_utc:
            raise ValueError(f"Retroceso temporal no permitido ({target_utc} < {prev_utc})")

        # 1) Aplicar swaps rollover si se cruzó 17:00 America/New_York con posiciones abiertas
        if self.positions:
            self._apply_rollover_swaps_if_crossed(prev_utc, target_utc)

        # 2) Verificar SL/TP tick a tick para cada posición abierta en [prev_utc, target_utc]
        if self.positions:
            prev_ms = int(prev_utc * 1000)
            target_ms = int(target_utc * 1000)
            for pos in list(self.positions):
                self._process_position_ticks(pos, prev_ms, target_ms, prev_utc, target_utc)

        self.clock.set_time(target_utc)
        self._last_advance_utc = target_utc

    def _process_position_ticks(self, pos: Any, prev_ms: int, target_ms: int, prev_utc: float, target_utc: float) -> None:
        sym = str(pos.symbol)
        td = self._ticks.get(sym)

        if td is None or len(td["time_msc"]) == 0:
            self.position_certification[pos.identifier] = "UNVERIFIABLE"
            self._check_ohlc_ambiguity_and_mark(pos, prev_utc, target_utc)
            return

        i0 = int(np.searchsorted(td["time_msc"], max(prev_ms + 1, int(pos.open_utc) * 1000), side="left"))
        i1 = int(np.searchsorted(td["time_msc"], target_ms, side="right"))
        if i0 >= i1:
            # Si hay barras M1 cerradas en este rango pero 0 ticks reales, hay hueco de ticks!
            if self.vb_cfg.enforce_tick_verification:
                bars = self.get_bars_range(sym, sym, "M1", datetime.fromtimestamp(prev_utc, tz=UTC), datetime.fromtimestamp(target_utc, tz=UTC)) or []
                if any(b.close_time <= int(target_utc) and b.open_time >= int(prev_utc) for b in bars):
                    self.position_certification[pos.identifier] = "UNVERIFIABLE"
                    self.discontinuity_events.append(
                        {"position_id": pos.identifier, "symbol": sym, "from_utc": prev_utc, "to_utc": target_utc, "reason": "Vela M1 sin ticks Bid/Ask correspondientes"}
                    )
            return

        bids = td["bid"][i0:i1]
        asks = td["ask"][i0:i1]
        tms = td["time_msc"][i0:i1]

        is_buy = int(pos.type) == 0
        sl = float(pos.sl)
        tp = float(pos.tp)
        prices = bids if is_buy else asks

        # Filtro rápido vectorizado antes de iterar índice exacto
        sl_hit = (sl > 0) and (bool(np.any(prices <= sl)) if is_buy else bool(np.any(prices >= sl)))
        tp_hit = (tp > 0) and (bool(np.any(prices >= tp)) if is_buy else bool(np.any(prices <= tp)))

        if not sl_hit and not tp_hit:
            return

        # Iterar exactamente en orden cronológico para el primer cruce SL vs TP (incluyendo gaps!)
        for k in range(len(prices)):
            px = float(prices[k])
            t_sec = int(tms[k] // 1000)
            if sl > 0 and ((is_buy and px <= sl) or (not is_buy and px >= sl)):
                # Si hay gap más allá del SL, llenar al precio real disponible del tick (px), no al SL teórico!
                self._close_virtual_position(pos, px, t_sec, f"[sl {sl}]", reason_code=4)
                return
            if tp > 0 and ((is_buy and px >= tp) or (not is_buy and px <= tp)):
                # TP ejecutado en nivel TP (conservador si hubo gap favorable)
                self._close_virtual_position(pos, tp, t_sec, f"[tp {tp}]", reason_code=5)
                return

    def _check_ohlc_ambiguity_and_mark(self, pos: Any, prev_utc: float, target_utc: float) -> None:
        """Cuando faltan ticks, evalúa barras M1 cerradas y ante ambigüedad SL+TP marca UNVERIFIABLE sin regalar TP."""
        bars = self.get_bars_range(pos.symbol, pos.symbol, "M1", datetime.fromtimestamp(prev_utc, tz=UTC), datetime.fromtimestamp(target_utc, tz=UTC)) or []
        is_buy = int(pos.type) == 0
        sl = float(pos.sl)
        tp = float(pos.tp)
        for b in bars:
            if b.close_time > int(target_utc) or b.close_time <= int(pos.open_utc):
                continue
            sl_in = sl > 0 and ((b.low <= sl) if is_buy else (b.high >= sl))
            tp_in = tp > 0 and ((b.high >= tp) if is_buy else (b.low <= tp))
            if sl_in and tp_in:
                self.position_certification[pos.identifier] = "UNVERIFIABLE"
                ev = {"position_id": pos.identifier, "symbol": pos.symbol, "bar_open": b.open_time, "reason": "AMBIGUOUS_OHLC_SL_TP_SIN_TICKS"}
                self.discontinuity_events.append(ev)
                self.execution_notes.append({"type": "OHLC_AMBIGUITY_SIN_TICKS", **ev})
                # Conservador: ante ambigüedad sin ticks nunca asume TP ganador
                self._close_virtual_position(pos, sl, int(b.close_time), f"[sl-ambig {sl}]", reason_code=4)
                return
            if sl_in:
                self.position_certification[pos.identifier] = "UNVERIFIABLE"
                self._close_virtual_position(pos, sl, int(b.close_time), f"[sl {sl}]", reason_code=4)
                return
            if tp_in:
                self.position_certification[pos.identifier] = "UNVERIFIABLE"
                self._close_virtual_position(pos, tp, int(b.close_time), f"[tp {tp}]", reason_code=5)
                return

    def _close_virtual_position(self, pos: Any, exit_price: float, close_utc: int, comment: str, reason_code: int) -> None:
        if pos not in self.positions:
            return
        self.positions.remove(pos)
        self._seq += 1
        order_id = self._seq
        self._seq += 1
        deal_id = self._seq

        pnl = self.calc_profit(pos.type, pos.symbol, pos.volume, pos.price_open, exit_price) or 0.0
        comm_rt = float(self.vb_cfg.commission_round_trip_per_lot.get(pos.symbol, 0.0))
        half_comm = -round((comm_rt * pos.volume) / 2.0, 4)
        swap = float(pos.swap)
        self.balance = round(self.balance + pnl + half_comm + swap, 4)

        srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(close_utc, tz=UTC)).timestamp())
        self.deals.append(
            SimpleNamespace(
                ticket=deal_id,
                order=order_id,
                position_id=pos.identifier,
                symbol=pos.symbol,
                magic=pos.magic,
                entry=1,
                type=1 if pos.type == 0 else 0,
                volume=pos.volume,
                price=exit_price,
                profit=pnl,
                commission=half_comm,
                swap=swap,
                fee=0.0,
                time=srv_ts,
                comment=comment,
                reason=reason_code,
            )
        )

    def _apply_rollover_swaps_if_crossed(self, prev_utc: float, target_utc: float) -> None:
        prev_ny = datetime.fromtimestamp(prev_utc, tz=UTC).astimezone(TZ_NY)
        curr_ny = datetime.fromtimestamp(target_utc, tz=UTC).astimezone(TZ_NY)
        # Comprobar días hábiles entre prev_ny y curr_ny en busca de cruces por 17:00 NY
        cur_date = prev_ny.date()
        end_date = curr_ny.date()
        while cur_date <= end_date:
            rollover_dt = datetime(cur_date.year, cur_date.month, cur_date.day, 17, 0, tzinfo=TZ_NY).astimezone(UTC)
            r_ts = rollover_dt.timestamp()
            if prev_utc < r_ts <= target_utc and cur_date.weekday() < 5:
                for pos in self.positions:
                    if int(pos.open_utc) >= int(r_ts):
                        continue
                    spec = self.specs.get(pos.symbol)
                    if spec is None or spec.swap_mode == 0:
                        continue
                    rate = spec.swap_long if pos.type == 0 else spec.swap_short
                    # Triple swap miércoles (weekday==2 en Python) o viernes (4) según configuración
                    mult = 3.0 if ((cur_date.weekday() == 2 and spec.symbol == "XAUUSD") or (cur_date.weekday() == 4 and spec.symbol == "NAS100")) else 1.0
                    if spec.swap_mode == 1:  # puntos
                        swap_usd = rate * spec.trade_tick_value * pos.volume * mult
                    else:
                        swap_usd = rate * pos.volume * mult
                    pos.swap = round(float(pos.swap) + swap_usd, 4)
            cur_date += timedelta(days=1)

    def export_state(self) -> dict[str, Any]:
        """Serializa el estado mutable del broker virtual para checkpoints y reanudación."""
        return {
            "balance": float(self.balance),
            "initial_balance": float(self.initial_balance),
            "seq": int(self._seq),
            "last_advance_utc": float(self._last_advance_utc),
            "last_rollover_date_ny": self._last_rollover_date_ny,
            "positions": [vars(p).copy() for p in self.positions],
            "orders": [vars(o).copy() for o in self.orders],
            "deals": [vars(d).copy() for d in self.deals],
            "position_certification": {str(k): v for k, v in self.position_certification.items()},
            "discontinuity_events": list(self.discontinuity_events),
            "execution_notes": list(self.execution_notes),
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        """Restaura el estado del broker virtual desde un checkpoint persistido."""
        self.balance = float(state.get("balance", self.initial_balance))
        self.initial_balance = float(state.get("initial_balance", self.initial_balance))
        self._seq = int(state.get("seq", 10000))
        self._last_advance_utc = float(state.get("last_advance_utc", self.clock.now_utc()))
        self._last_rollover_date_ny = state.get("last_rollover_date_ny")
        self.positions = [SimpleNamespace(**p) for p in (state.get("positions") or [])]
        self.orders = [SimpleNamespace(**o) for o in (state.get("orders") or [])]
        self.deals = [SimpleNamespace(**d) for d in (state.get("deals") or [])]
        self.position_certification = {int(k): str(v) for k, v in (state.get("position_certification") or {}).items()}
        self.discontinuity_events = list(state.get("discontinuity_events") or [])
        self.execution_notes = list(state.get("execution_notes") or [])

