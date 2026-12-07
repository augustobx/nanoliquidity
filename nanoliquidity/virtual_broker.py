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
        self.pending_orders: list[SimpleNamespace] = []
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
        self._last_advance_msc: int = int(round(self._last_advance_utc * 1000))
        self._last_rollover_date_ny: str | None = None

        # Certificación, excursiones e integridad por posición
        self.position_certification: dict[int, str] = {}  # VERIFIED | UNVERIFIABLE
        self.closed_excursions: dict[int, dict[str, Any]] = {}
        self.rejected_orders: list[dict[str, Any]] = []
        self.discontinuity_events: list[dict[str, Any]] = []
        self.execution_notes: list[dict[str, Any]] = []

    def next_pending_arrival_utc(self) -> float | None:
        """Retorna el próximo instante UTC (segundos con precisión ms) en que arriba una orden pendiente."""
        if not self.pending_orders:
            return None
        return min(int(o.broker_arrival_time_msc) for o in self.pending_orders) / 1000.0

    def get_position_excursion(self, position_id: int) -> dict[str, Any] | None:
        """Retorna la auditoría completa de excursión (MFE/MAE + hitos R) de una posición abierta o cerrada."""
        pid = int(position_id)
        for p in self.positions:
            if int(p.identifier) == pid and hasattr(p, "excursion"):
                return dict(p.excursion)
        if pid in self.closed_excursions:
            return dict(self.closed_excursions[pid])
        return None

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

    def _tick_at_or_before_msc(self, symbol: str, target_ms: int) -> QuoteTick | None:
        td = self._ticks.get(symbol)
        if td is not None and len(td["time_msc"]) > 0:
            idx = int(np.searchsorted(td["time_msc"], int(target_ms), side="right")) - 1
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
            ts_i = int(target_ms // 1000)
            opens = self._bar_opens[(symbol, "M1")]
            idx = bisect_right(opens, ts_i) - 1
            if idx >= 0:
                b = bars_m1[idx]
                spec = self.specs[symbol]
                spread_px = max(spec.trade_tick_size, b.spread * spec.point if b.spread > 0 else spec.trade_tick_size)
                # Si la vela ya cerró (close_time <= ts_utc), usar close; si no, no exponer el futuro close!
                if b.close_time <= ts_i:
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

    def _tick_at_or_before(self, symbol: str, ts_utc: float) -> QuoteTick | None:
        return self._tick_at_or_before_msc(symbol, int(round(ts_utc * 1000)))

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
            exec_ms = int(round(exec_t * 1000))
            q = self._tick_at_or_before_msc(sym, exec_ms)
            if q is None:
                return SimpleNamespace(retcode=10021, order=0, deal=0, volume=0.0, price=0.0, comment="No quote")
            slip = self.vb_cfg.extra_slippage_ticks * spec.trade_tick_size
            close_price = round((q.bid - slip) if p.type == 0 else (q.ask + slip), spec.digits)
            self._close_virtual_position(p, close_price, exec_ms, str(request.get("comment", "")), reason_code=0)
            last_deal = self.deals[-1]
            return SimpleNamespace(retcode=10009, order=last_deal.order, deal=last_deal.ticket, volume=p.volume, price=close_price, comment="Closed")

        # Apertura de posición con causalidad temporal estricta y cola diferida cuando latency_ms > 0
        now_msc = int(round(self.clock.now_utc() * 1000))
        signal_msc = int(request.get("signal_time_msc") or now_msc)
        request_msc = now_msc
        latency_ms = max(0, int(self.vb_cfg.latency_ms))
        arrival_msc = request_msc + latency_ms

        self._seq += 1
        order_id = self._seq
        vol = float(request["volume"])
        order_type = int(request["type"])
        sl = float(request.get("sl") or 0.0)
        tp = float(request.get("tp") or 0.0)
        req_price = float(request.get("price") or 0.0)
        risk_usd_hint = float(request.get("risk_usd") or 0.0)

        if latency_ms > 0 and arrival_msc > max(now_msc, self._last_advance_msc):
            pending_obj = SimpleNamespace(
                order=order_id,
                ticket=order_id,
                symbol=sym,
                magic=int(request["magic"]),
                type=order_type,
                volume=vol,
                requested_price=req_price,
                sl=sl,
                tp=tp,
                comment=str(request.get("comment", "")),
                risk_usd=risk_usd_hint,
                signal_time_msc=signal_msc,
                request_time_msc=request_msc,
                broker_arrival_time_msc=arrival_msc,
                state="PENDING",
            )
            self.pending_orders.append(pending_obj)
            self.orders.append(pending_obj)
            return SimpleNamespace(
                retcode=10008,
                order=order_id,
                deal=0,
                volume=vol,
                price=req_price,
                comment="Order queued (latency)",
                pending=True,
                signal_time_msc=signal_msc,
                request_time_msc=request_msc,
                broker_arrival_time_msc=arrival_msc,
            )

        return self._execute_market_fill(
            order_id=order_id,
            sym=sym,
            spec=spec,
            magic=int(request["magic"]),
            order_type=order_type,
            vol=vol,
            sl=sl,
            tp=tp,
            comment=str(request.get("comment", "")),
            risk_usd_hint=risk_usd_hint,
            signal_msc=signal_msc,
            request_msc=request_msc,
            arrival_msc=arrival_msc,
        )

    def _execute_market_fill(
        self,
        *,
        order_id: int,
        sym: str,
        spec: SymbolSpec,
        magic: int,
        order_type: int,
        vol: float,
        sl: float,
        tp: float,
        comment: str,
        risk_usd_hint: float,
        signal_msc: int,
        request_msc: int,
        arrival_msc: int,
    ) -> Any:
        q = self._tick_at_or_before_msc(sym, arrival_msc)
        if q is None or q.bid <= 0 or q.ask <= q.bid:
            return SimpleNamespace(retcode=10021, order=order_id, deal=0, volume=0.0, price=0.0, comment="No quote")
        if ((arrival_msc / 1000.0) - q.time_utc) > self.vb_cfg.max_quote_age_seconds:
            return SimpleNamespace(retcode=10018, order=order_id, deal=0, volume=0.0, price=0.0, comment="Market closed or stale quote")

        slip = self.vb_cfg.extra_slippage_ticks * spec.trade_tick_size
        fill_price = (q.ask + slip) if order_type == 0 else (q.bid - slip)
        fill_price = round(fill_price, spec.digits)

        min_dist = max(spec.trade_stops_level, spec.trade_freeze_level) * spec.point
        if sl > 0 and ((order_type == 0 and q.bid - sl <= min_dist) or (order_type == 1 and sl - q.ask <= min_dist)):
            return SimpleNamespace(retcode=10016, order=order_id, deal=0, volume=0.0, price=0.0, comment="Invalid SL")

        _, free_margin = self._compute_equity_and_margin()
        req_margin = self.calc_margin(order_type, sym, vol, fill_price)
        if req_margin is None or req_margin > free_margin:
            return SimpleNamespace(retcode=10019, order=order_id, deal=0, volume=0.0, price=0.0, comment="No money")

        self._seq += 1
        deal_id = self._seq
        fill_time_msc = int(arrival_msc)
        fill_t_sec = fill_time_msc / 1000.0

        comm_rt = float(self.vb_cfg.commission_round_trip_per_lot.get(sym, 0.0))
        half_comm = -round((comm_rt * vol) / 2.0, 4)
        self.balance = round(self.balance + half_comm, 4)

        eff_risk = float(risk_usd_hint) if risk_usd_hint > 0 else 0.0
        if eff_risk <= 0 and sl > 0:
            loss_sl = self.calc_profit(order_type, sym, vol, fill_price, sl)
            if loss_sl is not None and loss_sl < 0:
                eff_risk = round(-loss_sl + comm_rt * vol, 4)
        eff_risk = max(1e-6, eff_risk or 25.0)

        srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(fill_t_sec, tz=UTC)).timestamp())
        coverage_init = "VERIFICADA_TICK" if sym in self._ticks else "SIN_MUESTRAS"
        exc = {
            "mfe_price": fill_price,
            "mae_price": fill_price,
            "mfe_usd": 0.0,
            "mae_usd": 0.0,
            "mfe_r": 0.0,
            "mae_r": 0.0,
            "mfe_ts_utc": fill_t_sec,
            "mae_ts_utc": fill_t_sec,
            "samples": 0,
            "coverage": coverage_init,
            "milestones": {},
            "risk_usd": eff_risk,
            "comm_total": comm_rt * vol,
        }
        td = self._ticks.get(sym)
        fill_tick_idx = -1
        if td is not None and len(td["time_msc"]) > 0:
            fill_tick_idx = int(np.searchsorted(td["time_msc"], arrival_msc, side="right")) - 1

        pos = SimpleNamespace(
            ticket=order_id,
            identifier=order_id,
            symbol=sym,
            magic=magic,
            type=order_type,
            volume=vol,
            price_open=fill_price,
            price_current=fill_price,
            sl=sl,
            tp=tp,
            profit=0.0,
            swap=0.0,
            time=srv_ts,
            open_utc=int(fill_time_msc // 1000),
            open_time_msc=fill_time_msc,
            fill_time_msc=fill_time_msc,
            sl_tp_active_from_msc=fill_time_msc,
            fill_tick_seq=fill_tick_idx,
            last_tick_idx=fill_tick_idx,
            signal_time_msc=signal_msc,
            request_time_msc=request_msc,
            broker_arrival_time_msc=arrival_msc,
            close_time_msc=None,
            risk_usd=eff_risk,
            excursion=exc,
            comment=comment,
        )
        self.positions.append(pos)
        self.position_certification[order_id] = "VERIFIED" if sym in self._ticks else "UNVERIFIABLE"
        self.deals.append(
            SimpleNamespace(
                ticket=deal_id,
                order=order_id,
                position_id=order_id,
                symbol=sym,
                magic=magic,
                entry=0,
                type=order_type,
                volume=vol,
                price=fill_price,
                profit=0.0,
                commission=half_comm,
                swap=0.0,
                fee=0.0,
                time=srv_ts,
                time_msc=fill_time_msc,
                comment=comment,
                reason=0,
            )
        )
        return SimpleNamespace(
            retcode=10009,
            order=order_id,
            deal=deal_id,
            volume=vol,
            price=fill_price,
            comment="Virtual filled",
            signal_time_msc=signal_msc,
            request_time_msc=request_msc,
            broker_arrival_time_msc=arrival_msc,
            fill_time_msc=fill_time_msc,
        )

    def advance_to(self, target_utc: float) -> None:
        """Avanza el reloj virtual cronológicamente: órdenes diferidas por latencia, swaps rollover, ticks, SL/TP y MFE/MAE."""
        prev_utc = self._last_advance_utc
        if target_utc < prev_utc - 1e-9:
            raise ValueError(f"Retroceso temporal no permitido ({target_utc} < {prev_utc})")
        target_utc = max(prev_utc, float(target_utc))
        prev_ms = int(self._last_advance_msc)
        target_ms = int(round(target_utc * 1000))

        # Agrupar llegadas de órdenes pendientes dentro de (prev_ms, target_ms] en orden cronológico estricto
        due_pending = sorted(
            [o for o in self.pending_orders if int(o.broker_arrival_time_msc) <= target_ms],
            key=lambda o: (int(o.broker_arrival_time_msc), int(o.order)),
        )
        checkpoints: list[int] = sorted({int(o.broker_arrival_time_msc) for o in due_pending if int(o.broker_arrival_time_msc) > prev_ms})
        if not checkpoints or checkpoints[-1] < target_ms:
            checkpoints.append(target_ms)

        cur_ms = prev_ms
        # Procesar cualquier pendiente ya vencida exactamente en prev_ms antes de ticks posteriores
        for po in list(due_pending):
            if int(po.broker_arrival_time_msc) <= cur_ms:
                self._process_pending_arrival(po)

        for cp_ms in checkpoints:
            if cp_ms > cur_ms:
                cur_u = cur_ms / 1000.0
                cp_u = cp_ms / 1000.0
                if self.positions:
                    self._apply_rollover_swaps_if_crossed(cur_u, cp_u)
                    for pos in list(self.positions):
                        self._process_position_ticks(pos, cur_ms, cp_ms, cur_u, cp_u)
                cur_ms = cp_ms

            for po in list(due_pending):
                if int(po.broker_arrival_time_msc) == cp_ms and po in self.pending_orders:
                    self._process_pending_arrival(po)

        self.clock.set_time(target_utc)
        self._last_advance_utc = target_utc
        self._last_advance_msc = target_ms

    def _process_pending_arrival(self, pending: Any) -> None:
        if pending in self.pending_orders:
            self.pending_orders.remove(pending)
        spec = self.specs.get(str(pending.symbol))
        if spec is None:
            pending.state = "REJECTED"
            self.rejected_orders.append({"order": pending.order, "reason": "Unknown symbol", "arrival_ms": pending.broker_arrival_time_msc})
            return
        res = self._execute_market_fill(
            order_id=int(pending.order),
            sym=str(pending.symbol),
            spec=spec,
            magic=int(pending.magic),
            order_type=int(pending.type),
            vol=float(pending.volume),
            sl=float(pending.sl),
            tp=float(pending.tp),
            comment=str(pending.comment),
            risk_usd_hint=float(getattr(pending, "risk_usd", 0.0)),
            signal_msc=int(pending.signal_time_msc),
            request_msc=int(pending.request_time_msc),
            arrival_msc=int(pending.broker_arrival_time_msc),
        )
        if int(getattr(res, "retcode", 0)) in (10009, 10010):
            pending.state = "FILLED"
            pending.fill_time_msc = int(pending.broker_arrival_time_msc)
            pending.fill_price = float(res.price)
            pending.deal = int(res.deal)
        else:
            pending.state = "REJECTED"
            pending.retcode = int(getattr(res, "retcode", -1))
            pending.error_message = str(getattr(res, "comment", "Rejected on arrival"))
            self.rejected_orders.append(
                {
                    "order": int(pending.order),
                    "symbol": str(pending.symbol),
                    "retcode": pending.retcode,
                    "reason": pending.error_message,
                    "arrival_ms": int(pending.broker_arrival_time_msc),
                }
            )

    def _update_excursion_from_ticks(
        self,
        pos: Any,
        act_prices: np.ndarray,
        act_tms: np.ndarray,
        forced_close_price: float | None = None,
        forced_close_ms: int | None = None,
    ) -> None:
        if len(act_prices) == 0 and forced_close_price is None:
            return
        exc = getattr(pos, "excursion", None)
        if exc is None:
            return

        spec = self.specs.get(str(pos.symbol))
        is_buy = int(pos.type) == 0
        entry = float(pos.price_open)
        vol = float(pos.volume)
        risk_usd = max(1e-6, float(exc.get("risk_usd") or getattr(pos, "risk_usd", 1.0) or 1.0))
        comm_total = float(exc.get("comm_total") or 0.0)
        swap = float(getattr(pos, "swap", 0.0) or 0.0)
        exc["coverage"] = "VERIFICADA_TICK"
        exc["samples"] = int(exc.get("samples") or 0) + int(len(act_prices))

        if len(act_prices) > 0:
            best_idx = int(np.argmax(act_prices) if is_buy else np.argmin(act_prices))
            worst_idx = int(np.argmin(act_prices) if is_buy else np.argmax(act_prices))
            best_px = float(act_prices[best_idx])
            best_ts = float(act_tms[best_idx] / 1000.0)
            worst_px = float(act_prices[worst_idx])
            worst_ts = float(act_tms[worst_idx] / 1000.0)

            cur_mfe_px = float(exc["mfe_price"])
            if (is_buy and best_px > cur_mfe_px) or ((not is_buy) and best_px < cur_mfe_px):
                pnl_best = self.calc_profit(pos.type, pos.symbol, vol, entry, best_px) or 0.0
                if pnl_best >= float(exc["mfe_usd"]):
                    exc["mfe_price"] = best_px
                    exc["mfe_usd"] = round(max(0.0, pnl_best), 4)
                    exc["mfe_r"] = round(exc["mfe_usd"] / risk_usd, 3)
                    exc["mfe_ts_utc"] = best_ts

            cur_mae_px = float(exc["mae_price"])
            if (is_buy and worst_px < cur_mae_px) or ((not is_buy) and worst_px > cur_mae_px):
                pnl_worst = self.calc_profit(pos.type, pos.symbol, vol, entry, worst_px) or 0.0
                if pnl_worst <= float(exc["mae_usd"]):
                    exc["mae_price"] = worst_px
                    exc["mae_usd"] = round(min(0.0, pnl_worst), 4)
                    exc["mae_r"] = round(exc["mae_usd"] / risk_usd, 3)
                    exc["mae_ts_utc"] = worst_ts

        # Incorporar precio de cierre exacto si cerró por TP (garantiza registrar MFE hasta TP exacto)
        if forced_close_price is not None and forced_close_ms is not None:
            fpx = float(forced_close_price)
            fts = float(forced_close_ms / 1000.0)
            pnl_f = self.calc_profit(pos.type, pos.symbol, vol, entry, fpx) or 0.0
            if pnl_f > float(exc["mfe_usd"]):
                exc["mfe_price"] = fpx
                exc["mfe_usd"] = round(max(0.0, pnl_f), 4)
                exc["mfe_r"] = round(exc["mfe_usd"] / risk_usd, 3)
                exc["mfe_ts_utc"] = fts
            if pnl_f < float(exc["mae_usd"]):
                exc["mae_price"] = fpx
                exc["mae_usd"] = round(min(0.0, pnl_f), 4)
                exc["mae_r"] = round(exc["mae_usd"] / risk_usd, 3)
                exc["mae_ts_utc"] = fts

        # Calcular hitos R netos [0.5R, 1R, 1.5R, 2R, 2.5R, 3R, 3.5R, 4R] cronológicamente con búsqueda NumPy
        if spec is not None and spec.trade_tick_size > 0 and vol > 0:
            tv_p = spec.trade_tick_value_profit if spec.trade_tick_value_profit > 0 else spec.trade_tick_value
            if tv_p > 0:
                milestones: dict[str, Any] = exc.setdefault("milestones", {})
                for lvl_r in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0):
                    key_m = f"{lvl_r:.1f}R"
                    if key_m in milestones:
                        continue
                    needed_gross = (lvl_r * risk_usd) + comm_total - swap
                    needed_ticks = needed_gross / (tv_p * vol)
                    target_px = (entry + needed_ticks * spec.trade_tick_size) if is_buy else (entry - needed_ticks * spec.trade_tick_size)
                    if len(act_prices) > 0:
                        hits = np.flatnonzero(act_prices >= target_px - 1e-12) if is_buy else np.flatnonzero(act_prices <= target_px + 1e-12)
                        if len(hits) > 0:
                            fk = int(hits[0])
                            milestones[key_m] = {"ts_utc": float(act_tms[fk] / 1000.0), "r": lvl_r, "price": float(act_prices[fk])}
                            continue
                    if forced_close_price is not None and forced_close_ms is not None:
                        hit_forced = (is_buy and forced_close_price >= target_px - 1e-12) or ((not is_buy) and forced_close_price <= target_px + 1e-12)
                        if hit_forced:
                            milestones[key_m] = {"ts_utc": float(forced_close_ms / 1000.0), "r": lvl_r, "price": float(forced_close_price)}

    def _process_position_ticks(self, pos: Any, prev_ms: int, target_ms: int, prev_utc: float, target_utc: float) -> None:
        sym = str(pos.symbol)
        td = self._ticks.get(sym)

        if td is None or len(td["time_msc"]) == 0:
            self.position_certification[pos.identifier] = "UNVERIFIABLE"
            self._check_ohlc_ambiguity_and_mark(pos, prev_utc, target_utc)
            return

        # Causalidad estricta por índice y milisegundo:
        # 1) NINGÚN tick anterior al fill ni la cotización exacta del fill (fill_tick_seq) puede cerrar la posición.
        # 2) Ticks posteriores (tick_idx > last_tick_idx) CON time_msc >= fill_time_msc SÍ se procesan aunque compartan el mismo milisegundo!
        fill_ms = int(getattr(pos, "sl_tp_active_from_msc", int(pos.open_utc) * 1000))
        if target_ms < fill_ms:
            return

        last_idx = int(getattr(pos, "last_tick_idx", -1))
        ms_left = int(np.searchsorted(td["time_msc"], max(prev_ms, fill_ms), side="left"))
        i0 = max(ms_left, last_idx + 1)
        i1 = int(np.searchsorted(td["time_msc"], target_ms, side="right"))
        if i0 >= i1:
            # Si hay barras M1 cerradas íntegramente posteriores al fill sin ticks reales, marcar discontinuidad
            if self.vb_cfg.enforce_tick_verification:
                bars = self.get_bars_range(sym, sym, "M1", datetime.fromtimestamp((fill_ms + 1) / 1000.0, tz=UTC), datetime.fromtimestamp(target_utc, tz=UTC)) or []
                if any(b.open_time * 1000 > fill_ms and b.close_time <= int(target_utc) for b in bars):
                    self.position_certification[pos.identifier] = "UNVERIFIABLE"
                    self.discontinuity_events.append(
                        {"position_id": pos.identifier, "symbol": sym, "from_utc": prev_utc, "to_utc": target_utc, "reason": "Vela M1 sin ticks Bid/Ask correspondientes"}
                    )
            return
        pos.last_tick_idx = int(i1 - 1)

        bids = td["bid"][i0:i1]
        asks = td["ask"][i0:i1]
        tms = td["time_msc"][i0:i1]

        is_buy = int(pos.type) == 0
        sl = float(pos.sl)
        tp = float(pos.tp)
        prices = bids if is_buy else asks

        sl_mask = (prices <= sl) if is_buy else (prices >= sl)
        tp_mask = (prices >= tp) if is_buy else (prices <= tp)
        sl_hits = np.flatnonzero(sl_mask) if sl > 0 else np.empty(0, dtype=np.int64)
        tp_hits = np.flatnonzero(tp_mask) if tp > 0 else np.empty(0, dtype=np.int64)

        sl_k = int(sl_hits[0]) if len(sl_hits) > 0 else None
        tp_k = int(tp_hits[0]) if len(tp_hits) > 0 else None

        if sl_k is None and tp_k is None:
            self._update_excursion_from_ticks(pos, prices, tms)
            return

        # Primer evento cronológico exacto SL vs TP (conservador: en empate mismo tick gana SL)
        if sl_k is not None and (tp_k is None or sl_k <= tp_k):
            hit_k = sl_k
            close_ms = int(tms[hit_k])
            px = float(prices[hit_k])
            self._update_excursion_from_ticks(pos, prices[: hit_k + 1], tms[: hit_k + 1], forced_close_price=px, forced_close_ms=close_ms)
            self._close_virtual_position(pos, px, close_ms, f"[sl {sl}]", reason_code=4)
            return

        assert tp_k is not None
        hit_k = tp_k
        close_ms = int(tms[hit_k])
        self._update_excursion_from_ticks(pos, prices[: hit_k + 1], tms[: hit_k + 1], forced_close_price=tp, forced_close_ms=close_ms)
        self._close_virtual_position(pos, tp, close_ms, f"[tp {tp}]", reason_code=5)

    def _check_ohlc_ambiguity_and_mark(self, pos: Any, prev_utc: float, target_utc: float) -> None:
        """Cuando faltan ticks, evalúa barras M1 cerradas posteriores al fill y actualiza excursión OHLC."""
        bars = self.get_bars_range(pos.symbol, pos.symbol, "M1", datetime.fromtimestamp(prev_utc, tz=UTC), datetime.fromtimestamp(target_utc, tz=UTC)) or []
        is_buy = int(pos.type) == 0
        sl = float(pos.sl)
        tp = float(pos.tp)
        active_ms = int(getattr(pos, "sl_tp_active_from_msc", int(pos.open_utc) * 1000))
        exc = getattr(pos, "excursion", None)
        for b in bars:
            if b.close_time * 1000 <= active_ms or b.close_time > int(target_utc):
                continue
            if exc is not None:
                exc["coverage"] = "ESTIMADA_OHLC_M1"
                fav_px = float(b.high if is_buy else b.low)
                adv_px = float(b.low if is_buy else b.high)
                self._update_excursion_from_ticks(
                    pos,
                    np.array([fav_px, adv_px], dtype=np.float64),
                    np.array([int(b.close_time) * 1000, int(b.close_time) * 1000], dtype=np.int64),
                )
            sl_in = sl > 0 and ((b.low <= sl) if is_buy else (b.high >= sl))
            tp_in = tp > 0 and ((b.high >= tp) if is_buy else (b.low <= tp))
            if sl_in and tp_in:
                self.position_certification[pos.identifier] = "UNVERIFIABLE"
                ev = {"position_id": pos.identifier, "symbol": pos.symbol, "bar_open": b.open_time, "reason": "AMBIGUOUS_OHLC_SL_TP_SIN_TICKS"}
                self.discontinuity_events.append(ev)
                self.execution_notes.append({"type": "OHLC_AMBIGUITY_SIN_TICKS", **ev})
                self._close_virtual_position(pos, sl, int(b.close_time) * 1000, f"[sl-ambig {sl}]", reason_code=4)
                return
            if sl_in:
                self.position_certification[pos.identifier] = "UNVERIFIABLE"
                self._close_virtual_position(pos, sl, int(b.close_time) * 1000, f"[sl {sl}]", reason_code=4)
                return
            if tp_in:
                self.position_certification[pos.identifier] = "UNVERIFIABLE"
                self._close_virtual_position(pos, tp, int(b.close_time) * 1000, f"[tp {tp}]", reason_code=5)
                return

    def _close_virtual_position(self, pos: Any, exit_price: float, close_time_val: int, comment: str, reason_code: int) -> None:
        if pos not in self.positions:
            return
        self.positions.remove(pos)
        close_ms = int(close_time_val if close_time_val > 10_000_000_000 else close_time_val * 1000)
        close_sec = int(close_ms // 1000)
        pos.close_time_msc = close_ms
        if hasattr(pos, "excursion") and isinstance(pos.excursion, dict):
            self.closed_excursions[int(pos.identifier)] = dict(pos.excursion)

        self._seq += 1
        order_id = self._seq
        self._seq += 1
        deal_id = self._seq

        pnl = self.calc_profit(pos.type, pos.symbol, pos.volume, pos.price_open, exit_price) or 0.0
        comm_rt = float(self.vb_cfg.commission_round_trip_per_lot.get(pos.symbol, 0.0))
        half_comm = -round((comm_rt * pos.volume) / 2.0, 4)
        swap = float(pos.swap)
        self.balance = round(self.balance + pnl + half_comm + swap, 4)

        srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(close_sec, tz=UTC)).timestamp())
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
                time_msc=close_ms,
                comment=comment,
                reason=reason_code,
            )
        )

    def _apply_rollover_swaps_if_crossed(self, prev_utc: float, target_utc: float) -> None:
        prev_ny = datetime.fromtimestamp(prev_utc, tz=UTC).astimezone(TZ_NY)
        curr_ny = datetime.fromtimestamp(target_utc, tz=UTC).astimezone(TZ_NY)
        cur_date = prev_ny.date()
        end_date = curr_ny.date()
        while cur_date <= end_date:
            rollover_dt = datetime(cur_date.year, cur_date.month, cur_date.day, 17, 0, tzinfo=TZ_NY).astimezone(UTC)
            r_ts = rollover_dt.timestamp()
            r_ms = int(round(r_ts * 1000))
            if prev_utc < r_ts <= target_utc and cur_date.weekday() < 5:
                for pos in self.positions:
                    open_ms = int(getattr(pos, "open_time_msc", int(pos.open_utc) * 1000))
                    if open_ms >= r_ms:
                        continue
                    spec = self.specs.get(pos.symbol)
                    if spec is None or spec.swap_mode == 0 or spec.trade_tick_size <= 0:
                        continue
                    rate = spec.swap_long if pos.type == 0 else spec.swap_short
                    mult = 3.0 if ((cur_date.weekday() == 2 and spec.symbol == "XAUUSD") or (cur_date.weekday() == 4 and spec.symbol == "NAS100")) else 1.0
                    if spec.swap_mode == 1:  # puntos
                        tick_per_point = spec.point / spec.trade_tick_size
                        swap_usd = rate * tick_per_point * spec.trade_tick_value * pos.volume * mult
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
            "last_advance_msc": int(self._last_advance_msc),
            "last_rollover_date_ny": self._last_rollover_date_ny,
            "positions": [vars(p).copy() for p in self.positions],
            "pending_orders": [vars(o).copy() for o in self.pending_orders],
            "orders": [vars(o).copy() for o in self.orders],
            "deals": [vars(d).copy() for d in self.deals],
            "position_certification": {str(k): v for k, v in self.position_certification.items()},
            "closed_excursions": {str(k): v for k, v in self.closed_excursions.items()},
            "rejected_orders": list(self.rejected_orders),
            "discontinuity_events": list(self.discontinuity_events),
            "execution_notes": list(self.execution_notes),
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        """Restaura el estado del broker virtual desde un checkpoint persistido."""
        self.balance = float(state.get("balance", self.initial_balance))
        self.initial_balance = float(state.get("initial_balance", self.initial_balance))
        self._seq = int(state.get("seq", 10000))
        self._last_advance_utc = float(state.get("last_advance_utc", self.clock.now_utc()))
        self._last_advance_msc = int(state.get("last_advance_msc", int(round(self._last_advance_utc * 1000))))
        self._last_rollover_date_ny = state.get("last_rollover_date_ny")
        self.positions = [SimpleNamespace(**p) for p in (state.get("positions") or [])]
        self.pending_orders = [SimpleNamespace(**o) for o in (state.get("pending_orders") or [])]
        self.orders = [SimpleNamespace(**o) for o in (state.get("orders") or [])]
        self.deals = [SimpleNamespace(**d) for d in (state.get("deals") or [])]
        self.position_certification = {int(k): str(v) for k, v in (state.get("position_certification") or {}).items()}
        self.closed_excursions = {int(k): dict(v) for k, v in (state.get("closed_excursions") or {}).items()}
        self.rejected_orders = list(state.get("rejected_orders") or [])
        self.discontinuity_events = list(state.get("discontinuity_events") or [])
        self.execution_notes = list(state.get("execution_notes") or [])

