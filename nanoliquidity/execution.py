"""Ejecución idempotente MT5, reconciliación, cierre correctivo y cierre semanal obligatorio."""

from __future__ import annotations

import json
import math
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any

from .clock import Clock, RealClock
from .db import Database
from .models import CloseReason, ENGINE_VERSION, ModalityId, SMC_MODALITIES, Side, SymbolSpec
from .mt5_gateway import MT5Gateway, RETCODE_DESCRIPTIONS
from .risk import RiskBudgetManager, TradePlan
from .time_utils import (
    TZ_NY,
    UTC,
    mt5_server_ts_to_utc,
    us_known_early_close_ny,
    us_observed_holiday,
)

NANOLIQUIDITY_MAGICS: dict[int, str] = {
    26120101: ModalityId.GOLD_LIQUIDITY_TREND.value,
    26120102: ModalityId.GOLD_LIQUIDITY_FREE.value,
    26120103: ModalityId.NASDAQ_OPENING_RANGE.value,
    26130101: ModalityId.XAUUSD_SMC_REVERSAL.value,
    26130102: ModalityId.XAUUSD_SMC_CONTINUATION.value,
    26130103: ModalityId.NAS100_SMC_REVERSAL.value,
    26130104: ModalityId.NAS100_SMC_CONTINUATION.value,
}


@dataclass
class WeeklyCloseStatus:
    symbol: str
    block_new_entries: bool
    force_close_active: bool
    effective_close_utc: int | None
    minutes_to_close: float | None
    reason: str
    source: str


def resolve_effective_weekly_close(
    cfg: dict[str, Any],
    symbol: str,
    spec: SymbolSpec | None,
    now_utc: int,
    holiday_titles: list[str] | None = None,
) -> WeeklyCloseStatus:
    """Determina la ventana de cierre semanal o anticipado verificable para cada instrumento."""
    wc_cfg = cfg["weekly_close"]
    block_min = int(wc_cfg["block_entries_before_minutes"])
    force_min = int(wc_cfg["force_close_before_minutes"])

    # Si el broker ya puso el símbolo en CLOSEONLY (3) o DISABLED (0), bloquear entradas inmediatamente
    if spec is not None and spec.trade_mode == 3:
        return WeeklyCloseStatus(
            symbol=symbol,
            block_new_entries=True,
            force_close_active=True,
            effective_close_utc=now_utc,
            minutes_to_close=0.0,
            reason=f"{symbol} en modo CLOSEONLY en el broker; cierre obligatorio activado",
            source="BROKER_TRADE_MODE",
        )

    now_ny = datetime.fromtimestamp(now_utc, tz=UTC).astimezone(TZ_NY)
    today_ny = now_ny.date()
    today_iso = today_ny.isoformat()

    close_hhmm: str | None = None
    source = ""

    # 1) Override explícito en config.json (early_closes por fecha)
    early_cfg = (wc_cfg.get("early_closes") or {}).get(today_iso)
    if isinstance(early_cfg, dict) and symbol in early_cfg:
        close_hhmm = str(early_cfg[symbol])
        source = "CONFIG_EARLY_CLOSE"

    # 2) Archivo opcional exportado por MQL5 SymbolInfoSessionTrade
    if close_hhmm is None:
        mql5_sess = _read_mql5_session_close(symbol, now_ny.weekday())
        if mql5_sess is not None:
            close_hhmm = mql5_sess
            source = "MT5_MQL5_SESSION"

    # 3) Cierres anticipados US conocidos (ej. Black Friday, víspera 4 julio, Nochebuena)
    if close_hhmm is None:
        known = us_known_early_close_ny(today_ny)
        if known and symbol in known:
            close_hhmm = known[symbol]
            source = "US_EARLY_CLOSE_CALENDAR"

    # 4) Cierre semanal regular del viernes
    if close_hhmm is None and now_ny.weekday() == 4:
        close_hhmm = str((wc_cfg.get("default_friday_close_ny") or {}).get(symbol, "16:55"))
        source = "PEPPERSTONE_FRIDAY_SCHEDULE"

    # 5) Feriado USD completo sin sesión regular normal (si hubiera posiciones abiertas)
    if close_hhmm is None:
        hol = us_observed_holiday(today_ny)
        if hol and hol != "FIN_DE_SEMANA" and holiday_titles:
            return WeeklyCloseStatus(
                symbol=symbol,
                block_new_entries=True,
                force_close_active=False,
                effective_close_utc=None,
                minutes_to_close=None,
                reason=f"Feriado estadounidense ({hol}); nuevas entradas bloqueadas por seguridad",
                source="HOLIDAY_CALENDAR",
            )
        return WeeklyCloseStatus(
            symbol=symbol,
            block_new_entries=False,
            force_close_active=False,
            effective_close_utc=None,
            minutes_to_close=None,
            reason="Fuera de ventana de cierre semanal",
            source="REGULAR_SESSION",
        )

    hh, mm = (int(x) for x in close_hhmm.split(":"))
    close_dt_utc = datetime.combine(today_ny, dt_time(hh, mm), tzinfo=TZ_NY).astimezone(UTC)
    close_utc = int(close_dt_utc.timestamp())
    mins_left = (close_utc - now_utc) / 60.0

    # Si ya pasó la hora de cierre de hoy (ej. viernes post-cierre hasta medianoche NY)
    if mins_left <= 0:
        return WeeklyCloseStatus(
            symbol=symbol,
            block_new_entries=True,
            force_close_active=True,
            effective_close_utc=close_utc,
            minutes_to_close=round(mins_left, 2),
            reason=f"Cierre efectivo de {symbol} alcanzado ({close_hhmm} NY, fuente {source})",
            source=source,
        )

    block_new = mins_left <= block_min
    force_close = mins_left <= force_min
    reason = (
        f"Cierre semanal/anticipado {symbol} en {mins_left:.1f} min ({close_hhmm} NY)"
        if block_new
        else f"Cierre programado {symbol} a las {close_hhmm} NY ({mins_left:.1f} min)"
    )
    return WeeklyCloseStatus(
        symbol=symbol,
        block_new_entries=block_new,
        force_close_active=force_close,
        effective_close_utc=close_utc,
        minutes_to_close=round(mins_left, 2),
        reason=reason,
        source=source,
    )


_MQL5_SESS_CACHE: dict[str, Any] = {"ts": -999.0, "symbols": {}}


def _read_mql5_session_close(symbol: str, weekday_ny: int) -> str | None:
    now_m = time.monotonic()
    if (now_m - float(_MQL5_SESS_CACHE["ts"])) > 30.0:
        merged_symbols: dict[str, dict[str, Any]] = {}
        base = Path.home() / "AppData" / "Roaming" / "MetaQuotes" / "Terminal"
        if base.exists():
            for term_dir in base.iterdir():
                cand = term_dir / "MQL5" / "Files" / "nanoliquidity_sessions.json"
                if not cand.exists():
                    continue
                try:
                    data = json.loads(cand.read_text(encoding="utf-8-sig"))
                    for sym_k, sym_v in (data.get("symbols") or {}).items():
                        if isinstance(sym_v, dict) and sym_k not in merged_symbols:
                            merged_symbols[str(sym_k)] = sym_v
                except Exception:
                    continue
        _MQL5_SESS_CACHE["symbols"] = merged_symbols
        _MQL5_SESS_CACHE["ts"] = now_m

    sym_map = _MQL5_SESS_CACHE["symbols"].get(symbol) or {}
    # MQL5 DayOfWeek: Sun=0..Sat=6; Python weekday(): Mon=0..Sun=6
    mql_dow = str((weekday_ny + 1) % 7)
    val = sym_map.get(mql_dow)
    if isinstance(val, str) and ":" in val:
        return val
    return None


class ExecutionManager:
    """Ejecuta órdenes en MT5 con verificación estricta pre-envío, post-fill, reconciliación y cierre seguro."""

    def __init__(
        self,
        gw: MT5Gateway,
        db: Database,
        cfg: dict[str, Any],
        budget_mgr: RiskBudgetManager,
        clock: Clock | None = None,
    ) -> None:
        self.gw = gw
        self.db = db
        self.cfg = cfg
        self.budget_mgr = budget_mgr
        self.clock: Clock = clock or db.clock
        self._pending_close_reasons: dict[int, str] = {}

    def _magic_for_modality(self, modality: str) -> int:
        return int(self.cfg["modalities"][modality]["magic"])

    def _modality_for_magic(self, magic: int) -> str | None:
        return NANOLIQUIDITY_MAGICS.get(int(magic))

    def execute_trade_plan(
        self,
        modality: str,
        setup_id: str,
        plan: TradePlan,
        spec: SymbolSpec,
        session_name: str,
        entry_reason: str,
        context_snapshot: dict[str, Any],
        equity_usd: float,
        now_utc: int,
    ) -> tuple[bool, str, int | None]:
        """Envía orden de mercado en cuenta DEMO validada con reserva atómica e idempotencia."""
        from .config import utc_iso_now

        magic = self._magic_for_modality(modality)
        attempt_id = f"ATT-{modality[:4]}-{uuid.uuid4().hex[:10]}"

        # Limitar la detección de duplicados excluyendo FAILED/REJECTED
        dup = self.db.query_one(
            """
            SELECT attempt_id, state FROM execution_attempts
            WHERE setup_id = ? AND modality = ? AND state IN ('SUBMITTED', 'PENDING_FILL', 'FILLED', 'UNCERTAIN')
            """,
            (setup_id, modality),
        )
        if dup is not None:
            return False, f"Intento duplicado bloqueado ({dup['attempt_id']} en estado {dup['state']})", None

        reserved_ok, reservation_id, res_msg = self.budget_mgr.try_reserve_atomic(
            modality=modality,
            setup_id=setup_id,
            symbol=plan.symbol,
            amount_usd=plan.reserved_risk_usd,
            equity_usd=equity_usd,
            now_utc=now_utc,
        )
        if not reserved_ok or reservation_id is None:
            return False, res_msg, None

        is_buy = plan.direction == Side.BUY
        order_type = 0 if is_buy else 1
        deviation = max(
            1,
            math.ceil(int(self.cfg["execution"]["slippage_buffer_ticks"][plan.symbol]) * spec.trade_tick_size / spec.point),
        )
        filling = self.gw.resolve_filling_mode(spec)
        req_signal_msc = int(context_snapshot.get("signal_time_msc") or (int(now_utc) * 1000))
        req_time_msc = int(round(self.clock.now_utc() * 1000))
        req: dict[str, Any] = {
            "action": 1,  # TRADE_ACTION_DEAL
            "symbol": spec.broker_symbol,
            "volume": plan.volume,
            "type": order_type,
            "price": plan.entry_price,
            "sl": plan.sl_price,
            "tp": plan.tp_price,
            "deviation": deviation,
            "magic": magic,
            "comment": f"NL:{modality[:12]}",
            "type_time": 0,  # ORDER_TIME_GTC
            "type_filling": filling,
            "signal_time_msc": req_signal_msc,
            "risk_usd": plan.reserved_risk_usd,
        }
        deferred_meta = {
            "request": req,
            "pending_context": {
                "reservation_id": reservation_id,
                "session_name": session_name,
                "entry_reason": entry_reason,
                "context_snapshot": context_snapshot,
                "tp_limit_price": plan.target_level.price if plan.target_level else getattr(plan, "tp_limit_price", None),
                "target_level_type": plan.target_level.level_type if plan.target_level else "",
                "swap_usd": plan.swap_usd,
                "commission_usd": plan.commission_usd,
                "sl_before_margin": getattr(plan, "sl_before_margin", None),
                "sl_audit": getattr(plan, "sl_audit", {}),
            },
        }

        # Validación previa con order_check de MT5
        chk = self.gw.order_check(req)
        if chk is None or int(getattr(chk, "retcode", -1)) != 0:
            rc = getattr(chk, "retcode", None)
            msg = f"ORDER_CHECK falló: retcode={rc} ({RETCODE_DESCRIPTIONS.get(int(rc), '') if rc is not None else self.gw.last_error()})"
            self._save_attempt(attempt_id, setup_id, modality, magic, plan, "REJECTED_CHECK", rc, None, None, None, None, None, msg, deferred_meta, {}, signal_time_msc=req_signal_msc, request_time_msc=req_time_msc)
            self.budget_mgr.release_reservation(reservation_id, "RELEASED")
            self.db.log_audit("WARN", "EXECUTION", msg, modality=modality, symbol=plan.symbol)
            return False, msg, None

        # Persistir intento ANTES de enviar para prevenir duplicados si ocurre caída o resultado incierto
        self._save_attempt(attempt_id, setup_id, modality, magic, plan, "SUBMITTED", None, None, None, None, None, None, "Enviando orden a MT5", deferred_meta, {}, signal_time_msc=req_signal_msc, request_time_msc=req_time_msc)

        res = self.gw.order_send(req)
        if res is None:
            err_msg = f"Resultado incierto en order_send (None): {self.gw.last_error()}. Reconciliando antes de cualquier acción."
            self._update_attempt(attempt_id, "UNCERTAIN", None, None, None, None, None, None, err_msg, {})
            self.db.log_audit("ERROR", "EXECUTION_UNCERTAIN", err_msg, modality=modality, symbol=plan.symbol)
            reconciled_pos_id = self._reconcile_uncertain_attempt(attempt_id, modality, magic, spec, plan, reservation_id, session_name, entry_reason, setup_id, context_snapshot)
            if reconciled_pos_id is not None:
                return True, f"Orden reconciliada tras respuesta incierta (pos={reconciled_pos_id})", reconciled_pos_id
            return False, err_msg, None

        retcode = int(getattr(res, "retcode", -1))
        order_tk = int(getattr(res, "order", 0) or 0)
        deal_tk = int(getattr(res, "deal", 0) or 0)
        fill_vol = float(getattr(res, "volume", 0.0) or 0.0)
        fill_price = float(getattr(res, "price", 0.0) or 0.0)
        arr_msc = getattr(res, "broker_arrival_time_msc", None)
        fill_msc = getattr(res, "fill_time_msc", None)
        resp_dict = {
            "retcode": retcode,
            "order": order_tk,
            "deal": deal_tk,
            "volume": fill_vol,
            "price": fill_price,
            "comment": str(getattr(res, "comment", "")),
            "broker_arrival_time_msc": arr_msc,
            "fill_time_msc": fill_msc,
        }

        if retcode == 10008 and bool(getattr(res, "pending", False)):
            self._update_attempt(
                attempt_id,
                "PENDING_FILL",
                retcode,
                order_tk,
                0,
                None,
                None,
                plan.volume,
                "Orden diferida en cola por latencia de ejecución",
                resp_dict,
                broker_arrival_time_msc=int(arr_msc) if arr_msc is not None else None,
            )
            self.db.log_audit("INFO", "ORDER_QUEUED", f"Orden {order_tk} en tránsito (llegada ms={arr_msc})", modality=modality, symbol=plan.symbol, detail=resp_dict)
            return True, f"Orden {order_tk} en tránsito hacia el broker", None

        if retcode not in (10009, 10010):  # DONE / DONE_PARTIAL
            desc = RETCODE_DESCRIPTIONS.get(retcode, f"Retcode {retcode}")
            self._update_attempt(attempt_id, "REJECTED", retcode, order_tk, deal_tk, None, fill_price, fill_vol, desc, resp_dict)
            self.budget_mgr.release_reservation(reservation_id, "RELEASED")
            self.db.log_audit("WARN", "ORDER_REJECTED", desc, modality=modality, symbol=plan.symbol, detail=resp_dict)
            return False, desc, None

        # Manejo de fill completo o parcial
        if retcode == 10010 or (fill_vol > 0 and fill_vol < plan.volume - 1e-8):
            self.db.log_audit(
                "WARN",
                "PARTIAL_FILL",
                f"Ejecución parcial detectada: solicitado {plan.volume}, ejecutado {fill_vol}",
                modality=modality,
                symbol=plan.symbol,
                detail=resp_dict,
            )

        # Esperar y confirmar identidad exacta de la posición abierta en MT5
        pos_obj = self._wait_and_find_position(magic, spec.broker_symbol, order_tk, deal_tk)
        if pos_obj is None:
            # Verificar si ya cerró inmediatamente por SL/TP o error
            closed_ok, pid = self._check_immediate_close(magic, order_tk, deal_tk)
            if closed_ok and pid is not None:
                self._update_attempt(attempt_id, "FILLED_AND_CLOSED", retcode, order_tk, deal_tk, pid, fill_price, fill_vol, "Posición abierta y cerrada inmediatamente en MT5", resp_dict)
                self.budget_mgr.release_reservation(reservation_id, "RELEASED", pid)
                self.reconcile_with_mt5(now_utc)
                return True, f"Posición {pid} ejecutada y cerrada inmediatamente", pid
            err_msg = f"Posición no visible tras fill (order={order_tk}, deal={deal_tk}); bloqueo para reconciliación"
            self._update_attempt(attempt_id, "UNCERTAIN", retcode, order_tk, deal_tk, None, fill_price, fill_vol, err_msg, resp_dict)
            self.db.log_audit("ERROR", "POSITION_NOT_FOUND", err_msg, modality=modality, symbol=plan.symbol, detail=resp_dict)
            return False, err_msg, None

        pos_id = int(pos_obj.identifier)
        self._update_attempt(
            attempt_id,
            "FILLED",
            retcode,
            order_tk,
            deal_tk,
            pos_id,
            float(pos_obj.price_open),
            float(pos_obj.volume),
            "Ejecución confirmada",
            resp_dict,
            broker_arrival_time_msc=int(arr_msc) if arr_msc is not None else None,
            fill_time_msc=int(fill_msc) if fill_msc is not None else None,
        )

        # Validar protección (SL/TP) y revalidar riesgo y RR neto post-fill
        ok_prot, prot_msg = self._verify_and_remediate_post_fill(
            modality=modality,
            magic=magic,
            spec=spec,
            pos_obj=pos_obj,
            plan=plan,
            reservation_id=reservation_id,
            session_name=session_name,
            entry_reason=entry_reason,
            setup_id=setup_id,
            context_snapshot=context_snapshot,
            now_utc=now_utc,
        )
        return ok_prot, prot_msg, pos_id

    def _wait_and_find_position(self, magic: int, broker_symbol: str, order_tk: int, deal_tk: int) -> Any | None:
        for attempt in range(12):
            rows = self.gw.positions_get() or []
            for p in rows:
                if int(p.magic) == magic and p.symbol == broker_symbol:
                    if int(p.identifier) == order_tk or int(p.ticket) == order_tk:
                        return p
            # Fallback por deal->position_id si difieren
            if deal_tk:
                now_dt = self.clock.now_dt()
                deals = self.gw.history_deals_get(now_dt - timedelta(minutes=10), now_dt + timedelta(minutes=2), ticket=order_tk) or []
                for d in deals:
                    if int(d.ticket) == deal_tk and int(d.position_id) > 0:
                        for p in rows:
                            if int(p.identifier) == int(d.position_id) and int(p.magic) == magic:
                                return p
            if attempt < 11:
                self.clock.sleep(0.15)
        return None

    def _check_immediate_close(self, magic: int, order_tk: int, deal_tk: int) -> tuple[bool, int | None]:
        now_dt = self.clock.now_dt()
        deals = self.gw.history_deals_get(now_dt - timedelta(minutes=15), now_dt + timedelta(minutes=2)) or []
        pos_id = None
        for d in deals:
            if int(d.magic) == magic and (int(d.order) == order_tk or int(d.ticket) == deal_tk) and int(d.position_id) > 0:
                pos_id = int(d.position_id)
                break
        if pos_id is None:
            return False, None
        pos_deals = [d for d in deals if int(d.position_id) == pos_id]
        has_in = any(int(d.entry) == 0 for d in pos_deals)
        has_out = any(int(d.entry) in (1, 3) for d in pos_deals)
        return (has_in and has_out), pos_id

    def _reconcile_uncertain_attempt(
        self,
        attempt_id: str,
        modality: str,
        magic: int,
        spec: SymbolSpec,
        plan: TradePlan,
        reservation_id: str,
        session_name: str,
        entry_reason: str,
        setup_id: str,
        context_snapshot: dict[str, Any],
    ) -> int | None:
        rows = self.gw.positions_get() or []
        # Buscar posición reciente del mismo magic/symbol que aún no esté registrada en DB
        known_ids = {int(r["position_id"]) for r in self.db.query_all("SELECT position_id FROM positions")}
        for p in rows:
            if int(p.magic) == magic and p.symbol == spec.broker_symbol and int(p.identifier) not in known_ids:
                pid = int(p.identifier)
                self._update_attempt(attempt_id, "FILLED", 10009, int(p.ticket), 0, pid, float(p.price_open), float(p.volume), "Reconciliada tras respuesta incierta", {})
                self._verify_and_remediate_post_fill(
                    modality=modality,
                    magic=magic,
                    spec=spec,
                    pos_obj=p,
                    plan=plan,
                    reservation_id=reservation_id,
                    session_name=session_name,
                    entry_reason=entry_reason,
                    setup_id=setup_id,
                    context_snapshot=context_snapshot,
                    now_utc=int(self.clock.now_utc()),
                )
                return pid
        # Si no abrió en el broker, liberar reserva
        self.budget_mgr.release_reservation(reservation_id, "RELEASED")
        self._update_attempt(attempt_id, "UNCERTAIN_NOT_FILLED", None, None, None, None, None, None, "Reconciliado: sin posición abierta en MT5", {})
        return None

    def _verify_and_remediate_post_fill(
        self,
        modality: str,
        magic: int,
        spec: SymbolSpec,
        pos_obj: Any,
        plan: TradePlan,
        reservation_id: str,
        session_name: str,
        entry_reason: str,
        setup_id: str,
        context_snapshot: dict[str, Any],
        now_utc: int,
    ) -> tuple[bool, str]:
        from .config import utc_iso_now

        pos_id = int(pos_obj.identifier)
        tol = spec.trade_tick_size * 0.5
        actual_sl = float(pos_obj.sl or 0.0)
        actual_tp = float(pos_obj.tp or 0.0)
        actual_vol = float(pos_obj.volume)
        actual_entry = float(pos_obj.price_open)
        order_type = 0 if plan.direction == Side.BUY else 1

        # 1) Si falta SL o TP, intentar fijarlo inmediatamente; si falla, cierre correctivo obligatorio
        if actual_sl <= 0 or actual_tp <= 0 or abs(actual_sl - plan.sl_price) > tol or abs(actual_tp - plan.tp_price) > tol:
            mod_req = {
                "action": 6,  # TRADE_ACTION_SLTP
                "position": int(pos_obj.ticket),
                "symbol": spec.broker_symbol,
                "sl": plan.sl_price,
                "tp": plan.tp_price,
                "magic": magic,
            }
            r_mod = self.gw.order_send(mod_req)
            refreshed = self._wait_and_find_position(magic, spec.broker_symbol, int(pos_obj.ticket), 0)
            if refreshed is None or float(refreshed.sl or 0.0) <= 0 or float(refreshed.tp or 0.0) <= 0:
                self.db.log_audit(
                    "CRITICAL",
                    "SLTP_MISSING_CLOSE",
                    f"Posición {pos_id} sin SL/TP válido tras fill (retcode={getattr(r_mod, 'retcode', None)}); ejecutando cierre correctivo.",
                    modality=modality,
                    symbol=plan.symbol,
                )
                self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, 0.0, plan.risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id)
                self.close_position_verified(pos_id, CloseReason.CORRECTIVE_SLTP_FAILED, now_utc)
                return False, "Cierre correctivo ejecutado: no se pudo confirmar SL/TP en el broker"
            pos_obj = refreshed
            actual_sl = float(pos_obj.sl)
            actual_tp = float(pos_obj.tp)

        # 2) Revalidar riesgo monetario y RR neto con el precio y volumen reales del fill
        loss_fill = self.gw.calc_profit(order_type, spec.broker_symbol, actual_vol, actual_entry, actual_sl)
        gain_fill = self.gw.calc_profit(order_type, spec.broker_symbol, actual_vol, actual_entry, actual_tp)
        comm_per_lot = float(self.cfg["execution"]["commission_round_trip_per_lot"][plan.symbol])
        comm_total = comm_per_lot * actual_vol

        if loss_fill is None or gain_fill is None or loss_fill >= 0:
            self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, 0.0, plan.risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id)
            self.close_position_verified(pos_id, CloseReason.CORRECTIVE_EXECUTION_ERROR, now_utc)
            return False, "Cierre correctivo: imposible recalcular riesgo post-fill"

        actual_risk_usd = round(-loss_fill + comm_total + float(getattr(plan, "swap_usd", 0.0) or 0.0), 4)
        actual_net_tp_usd = round(gain_fill - comm_total - float(getattr(plan, "swap_usd", 0.0) or 0.0), 4)
        fill_rr = round(actual_net_tp_usd / actual_risk_usd, 4) if actual_risk_usd > 0 else 0.0

        max_risk = float(self.cfg["risk"]["max_risk_per_trade_usd"])
        is_smc = modality in SMC_MODALITIES
        min_rr = float((self.cfg.get("strategy_smc") or {}).get("min_net_rr", 2.0)) if is_smc else float(self.cfg["risk"]["min_net_rr"])
        post_fill_adjusted = False

        if actual_risk_usd > max_risk + 1e-6:
            self.db.log_audit(
                "CRITICAL",
                "POST_FILL_RISK_BREACH",
                f"Posición {pos_id} excedió riesgo permitido tras fill (USD {actual_risk_usd:.2f} > {max_risk:.2f}). Cerrando por seguridad sin ampliar SL.",
                modality=modality,
                symbol=plan.symbol,
            )
            self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, fill_rr, actual_risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id, post_fill_adjusted=post_fill_adjusted)
            self.close_position_verified(pos_id, CloseReason.CORRECTIVE_RISK_EXCEEDED, now_utc)
            return False, f"Cierre correctivo: riesgo post-fill USD {actual_risk_usd:.2f} supera USD {max_risk:.2f}"

        if fill_rr + 1e-6 < min_rr:
            # Permitir recalcular TP al nuevo nivel 4R SOLO dentro del mismo espacio de liquidez ya validado (sin mover SL)
            adj_tp = self._recompute_tp_for_4r_within_target(
                spec=spec,
                plan=plan,
                actual_entry=actual_entry,
                actual_vol=actual_vol,
                actual_risk_usd=actual_risk_usd,
                comm_total=comm_total,
                swap_usd=float(getattr(plan, "swap_usd", 0.0) or 0.0),
                min_rr=min_rr,
            )
            if adj_tp is not None:
                mod_tp_req = {
                    "action": 6,
                    "position": int(pos_obj.ticket),
                    "symbol": spec.broker_symbol,
                    "sl": actual_sl,
                    "tp": adj_tp,
                    "magic": magic,
                }
                r_tp = self.gw.order_send(mod_tp_req)
                refreshed2 = self._wait_and_find_position(magic, spec.broker_symbol, int(pos_obj.ticket), 0)
                if r_tp is not None and int(getattr(r_tp, "retcode", -1)) in (10009, 10010) and refreshed2 is not None:
                    pos_obj = refreshed2
                    actual_tp = float(pos_obj.tp)
                    gain_fill2 = self.gw.calc_profit(order_type, spec.broker_symbol, actual_vol, actual_entry, actual_tp) or 0.0
                    actual_net_tp2 = round(gain_fill2 - comm_total - float(getattr(plan, "swap_usd", 0.0) or 0.0), 4)
                    fill_rr = round(actual_net_tp2 / actual_risk_usd, 4) if actual_risk_usd > 0 else 0.0
                    post_fill_adjusted = True
                    self.db.log_audit(
                        "INFO",
                        "POST_FILL_TP_ADJUSTED",
                        f"Posición {pos_id} ajustó TP post-fill a {actual_tp} dentro de liquidez validada para preservar {min_rr:.2f}R neto (RR={fill_rr:.2f}R)",
                        modality=modality,
                        symbol=plan.symbol,
                    )

        if fill_rr + 1e-6 < min_rr:
            self.db.log_audit(
                "CRITICAL",
                "POST_FILL_RR_BREACH",
                f"Posición {pos_id} quedó por debajo de {min_rr}R neto tras fill ({fill_rr:.2f}R). Ejecutando cierre correctivo sin inventar nuevo TP.",
                modality=modality,
                symbol=plan.symbol,
            )
            self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, fill_rr, actual_risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id, post_fill_adjusted=post_fill_adjusted)
            self.close_position_verified(pos_id, CloseReason.CORRECTIVE_RR_BREACH, now_utc)
            return False, f"Cierre correctivo: RR post-fill ({fill_rr:.2f}R) inferior a {min_rr:.2f}R"

        self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, fill_rr, actual_risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id, post_fill_adjusted=post_fill_adjusted)
        self.db.log_audit(
            "INFO",
            "POSITION_OPENED",
            f"Posición {pos_id} confirmada: {modality} {plan.symbol} {plan.direction.value} vol={actual_vol} @ {actual_entry} | SL={actual_sl} TP={actual_tp} | Riesgo=USD {actual_risk_usd:.2f} | RR={fill_rr:.2f}R",
            modality=modality,
            symbol=plan.symbol,
            detail={"position_id": pos_id, "fill_rr": fill_rr, "risk_usd": actual_risk_usd, "post_fill_adjusted": post_fill_adjusted},
        )
        return True, f"Posición {pos_id} abierta y validada (RR={fill_rr:.2f}R)"

    def _recompute_tp_for_4r_within_target(
        self,
        *,
        spec: SymbolSpec,
        plan: TradePlan,
        actual_entry: float,
        actual_vol: float,
        actual_risk_usd: float,
        comm_total: float,
        swap_usd: float,
        min_rr: float,
    ) -> float | None:
        is_buy = plan.direction == Side.BUY
        order_type = 0 if is_buy else 1
        tick = spec.trade_tick_size
        if tick <= 0 or actual_vol <= 0:
            return None
        tv_p = spec.trade_tick_value_profit if spec.trade_tick_value_profit > 0 else spec.trade_tick_value
        if tv_p <= 0:
            return None

        needed_gross = (min_rr * actual_risk_usd) + comm_total + swap_usd
        needed_ticks = math.ceil(needed_gross / (tv_p * actual_vol))
        raw_tp = actual_entry + (needed_ticks * tick if is_buy else -needed_ticks * tick)
        cand_tp = round(raw_tp, spec.digits)
        # Validar exactamente con calc_profit del broker y ajustar un tick si hace falta
        for _ in range(5):
            g = self.gw.calc_profit(order_type, spec.broker_symbol, actual_vol, actual_entry, cand_tp)
            if g is not None and (g - comm_total - swap_usd) + 1e-6 >= min_rr * actual_risk_usd:
                break
            cand_tp = round(cand_tp + (tick if is_buy else -tick), spec.digits)

        target_limit = getattr(plan, "tp_limit_price", None) or (plan.target_level.price if plan.target_level else None)
        if target_limit is None:
            return None
        tp_margin = int(self.cfg["execution"]["tp_margin_ticks"]) * tick
        if is_buy and cand_tp > (float(target_limit) - tp_margin) + 1e-12:
            return None
        if (not is_buy) and cand_tp < (float(target_limit) + tp_margin) - 1e-12:
            return None

        min_stop = max(spec.trade_stops_level, spec.trade_freeze_level) * spec.point
        if abs(cand_tp - actual_entry) <= min_stop + 1e-12:
            return None
        return cand_tp

    def _record_open_position(
        self,
        pos_obj: Any,
        modality: str,
        plan: TradePlan,
        entry_price: float,
        volume: float,
        fill_rr: float,
        risk_usd: float,
        session_name: str,
        entry_reason: str,
        setup_id: str,
        context_snapshot: dict[str, Any],
        reservation_id: str,
        post_fill_adjusted: bool = False,
    ) -> None:
        pos_id = int(pos_obj.identifier)
        open_ms = int(getattr(pos_obj, "open_time_msc", mt5_server_ts_to_utc(int(pos_obj.time)) * 1000))
        open_utc = int(open_ms // 1000)
        sig_ms = getattr(pos_obj, "signal_time_msc", context_snapshot.get("signal_time_msc"))
        req_ms = getattr(pos_obj, "request_time_msc", None)
        arr_ms = getattr(pos_obj, "broker_arrival_time_msc", None)
        fill_ms = getattr(pos_obj, "fill_time_msc", open_ms)
        active_ms = getattr(pos_obj, "sl_tp_active_from_msc", fill_ms)
        sl_audit = getattr(plan, "sl_audit", None) or context_snapshot.get("sl_audit") or {}
        setup_type = str(context_snapshot.get("setup_type") or ("NASDAQ_OPENING_RANGE" if modality == ModalityId.NASDAQ_OPENING_RANGE.value else ""))
        interm_refs = getattr(plan, "intermediate_structural_refs", None) or context_snapshot.get("intermediate_refs") or []
        tp_method = str(getattr(plan, "tp_method", "FIXED_4R") or "FIXED_4R")
        order_tk = context_snapshot.get("order_ticket") or getattr(pos_obj, "ticket", None)
        limit_emitted = context_snapshot.get("limit_emitted_utc")
        target_liq_id = plan.target_level.level_id if plan.target_level else str(context_snapshot.get("target_liquidity_id") or "")
        h4_bias = str(context_snapshot.get("h4_bias") or "")
        h1_bias = str(context_snapshot.get("h1_bias") or "")
        m15_bias = str(context_snapshot.get("m15_bias") or "")

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO positions(
                    position_id, ticket, modality, magic, symbol, direction, volume,
                    open_time_utc, requested_entry, entry_price, sl_initial, tp_initial,
                    sl_current, tp_current, expected_rr, fill_rr, risk_usd,
                    status, session_name, entry_reason, setup_id, context_snapshot_json, updated_utc,
                    signal_time_msc, request_time_msc, broker_arrival_time_msc, fill_time_msc,
                    sl_tp_active_from_msc, sl_audit_json, post_fill_adjusted, setup_type, intermediate_refs_json,
                    tp_method, order_ticket, limit_emitted_utc, target_liquidity_id, h4_bias, h1_bias, m15_bias, engine_version
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pos_id,
                    int(pos_obj.ticket),
                    modality,
                    self._magic_for_modality(modality),
                    plan.symbol,
                    plan.direction.value,
                    volume,
                    open_utc,
                    plan.entry_price,
                    entry_price,
                    plan.sl_price,
                    plan.tp_price,
                    float(pos_obj.sl or plan.sl_price),
                    float(pos_obj.tp or plan.tp_price),
                    plan.expected_rr,
                    fill_rr,
                    risk_usd,
                    session_name,
                    entry_reason,
                    setup_id,
                    json.dumps(context_snapshot, ensure_ascii=False, default=str),
                    self.clock.iso_now(),
                    sig_ms,
                    req_ms,
                    arr_ms,
                    fill_ms,
                    active_ms,
                    json.dumps(sl_audit, ensure_ascii=False, default=str),
                    1 if post_fill_adjusted else 0,
                    setup_type,
                    json.dumps(interm_refs, ensure_ascii=False, default=str),
                    tp_method,
                    order_tk,
                    limit_emitted,
                    target_liq_id,
                    h4_bias,
                    h1_bias,
                    m15_bias,
                    ENGINE_VERSION,
                ),
            )
            conn.execute(
                "UPDATE risk_reservations SET status='ACTIVE', position_id=? WHERE reservation_id=?",
                (pos_id, reservation_id),
            )

    def close_position_verified(self, position_id: int, reason: CloseReason, now_utc: int, max_retries: int = 3) -> tuple[bool, str]:
        """Cierra una posición exclusivamente de NanoLiquidity y verifica su cierre efectivo con MT5."""
        rows = self.gw.positions_get()
        if rows is None:
            return False, f"Error consultando posiciones en MT5: {self.gw.last_error()}"

        target = next((p for p in rows if int(p.identifier) == position_id), None)
        if target is None:
            # Ya no está abierta; reconciliar en deals para confirmar cierre
            self.reconcile_with_mt5(now_utc)
            return True, f"Posición {position_id} ya cerrada y reconciliada"

        magic = int(target.magic)
        if magic not in NANOLIQUIDITY_MAGICS:
            msg = f"SEGURIDAD: Bloqueado intento de cerrar posición ajena {position_id} (magic={magic})"
            self.db.log_audit("CRITICAL", "SECURITY_BLOCK", msg)
            return False, msg

        self._pending_close_reasons[position_id] = reason.value
        spec = self.gw.ensure_symbol(str(target.symbol))
        if spec is None:
            return False, f"Símbolo {target.symbol} no disponible para cierre"

        close_type = 1 if int(target.type) == 0 else 0  # opuesto a BUY(0)/SELL(1)
        filling = self.gw.resolve_filling_mode(spec)
        deviation = max(
            1,
            math.ceil(int(self.cfg["execution"]["slippage_buffer_ticks"][spec.symbol]) * spec.trade_tick_size / spec.point),
        )

        last_err = ""
        for attempt in range(max_retries):
            quote = self.gw.get_tick(spec.symbol, spec.broker_symbol)
            if quote is None or quote.bid <= 0 or quote.ask <= quote.bid:
                last_err = "Sin cotización válida para cerrar"
                self.clock.sleep(0.25)
                continue
            price = quote.bid if close_type == 1 else quote.ask
            req = {
                "action": 1,
                "position": int(target.ticket),
                "symbol": spec.broker_symbol,
                "volume": float(target.volume),
                "type": close_type,
                "price": price,
                "deviation": deviation,
                "magic": magic,
                "comment": f"NL:CLOSE:{reason.value[:12]}",
                "type_time": 0,
                "type_filling": filling,
            }
            res = self.gw.order_send(req)
            if res is not None and int(getattr(res, "retcode", -1)) in (10009, 10010):
                # Esperar confirmación en MT5
                for _ in range(12):
                    cur_rows = self.gw.positions_get() or []
                    if not any(int(p.identifier) == position_id for p in cur_rows):
                        self.reconcile_with_mt5(now_utc)
                        return True, f"Posición {position_id} cerrada y verificada ({reason.value})"
                    self.clock.sleep(0.2)
            rc = getattr(res, "retcode", None) if res is not None else None
            last_err = f"Intento {attempt + 1}/{max_retries} fallido (retcode={rc}, err={self.gw.last_error()})"
            self.clock.sleep(0.3)

        self.db.log_audit(
            "CRITICAL",
            "CLOSE_FAILED",
            f"Fallo crítico al cerrar posición {position_id} ({reason.value}): {last_err}",
            modality=NANOLIQUIDITY_MAGICS[magic],
            symbol=spec.symbol,
        )
        return False, last_err

    def close_all_nanoliquidity_positions(self, reason: CloseReason, now_utc: int) -> list[dict[str, Any]]:
        """Cierra todas las posiciones abiertas pertenecientes a NanoLiquidity con verificación individual."""
        rows = self.gw.positions_get() or []
        results: list[dict[str, Any]] = []
        for p in rows:
            if int(p.magic) not in NANOLIQUIDITY_MAGICS:
                continue
            pid = int(p.identifier)
            ok, msg = self.close_position_verified(pid, reason, now_utc)
            results.append({"position_id": pid, "symbol": p.symbol, "magic": int(p.magic), "closed": ok, "message": msg})
        return results

    def reconcile_with_mt5(self, now_utc: int) -> None:
        """Reconcilia órdenes en tránsito, posiciones abiertas, cerradas, deals y excursiones reales."""
        mt5_positions = self.gw.positions_get()
        if mt5_positions is None:
            return

        nl_open = {int(p.identifier): p for p in mt5_positions if int(p.magic) in NANOLIQUIDITY_MAGICS}
        self._reconcile_pending_attempts(nl_open, now_utc)
        self._reconcile_pending_limit_orders(nl_open, now_utc)

        db_open = self.db.query_all("SELECT * FROM positions WHERE status='OPEN'")
        db_open_ids = {int(r["position_id"]) for r in db_open}

        # 1) Incorporar posiciones NanoLiquidity visibles en MT5 que faltaran en DB (recuperación tras reinicio)
        for pid, p in nl_open.items():
            modality = NANOLIQUIDITY_MAGICS[int(p.magic)]
            if pid not in db_open_ids:
                direction = Side.BUY.value if int(p.type) == 0 else Side.SELL.value
                open_ms = int(getattr(p, "open_time_msc", mt5_server_ts_to_utc(int(p.time)) * 1000))
                open_utc = int(open_ms // 1000)
                spec = self.gw.ensure_symbol(str(p.symbol))
                est_risk = float(self.cfg["risk"]["max_risk_per_trade_usd"])
                if spec and float(p.sl or 0.0) > 0:
                    loss = self.gw.calc_profit(int(p.type), str(p.symbol), float(p.volume), float(p.price_open), float(p.sl))
                    comm = float(self.cfg["execution"]["commission_round_trip_per_lot"].get(spec.symbol, 0.0)) * float(p.volume)
                    if loss is not None and loss < 0:
                        est_risk = round(-loss + comm, 4)
                with self.db.transaction(immediate=True) as conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO positions(
                            position_id, ticket, modality, magic, symbol, direction, volume,
                            open_time_utc, requested_entry, entry_price, sl_initial, tp_initial,
                            sl_current, tp_current, expected_rr, fill_rr, risk_usd,
                            status, session_name, entry_reason, setup_id, updated_utc,
                            fill_time_msc, sl_tp_active_from_msc, engine_version
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 4.0, 4.0, ?, 'OPEN', 'RECUPERADA', 'Posición recuperada de MT5 tras reinicio', '', ?, ?, ?, '1.1.0')
                        """,
                        (
                            pid,
                            int(p.ticket),
                            modality,
                            int(p.magic),
                            str(p.symbol),
                            direction,
                            float(p.volume),
                            open_utc,
                            float(p.price_open),
                            float(p.price_open),
                            float(p.sl or 0.0),
                            float(p.tp or 0.0),
                            float(p.sl or 0.0),
                            float(p.tp or 0.0),
                            est_risk,
                            self.clock.iso_now(),
                            open_ms,
                            getattr(p, "sl_tp_active_from_msc", open_ms),
                        ),
                    )
                self.db.log_audit("INFO", "RECONCILIATION", f"Posición {pid} recuperada en SQLite desde MT5", modality=modality, symbol=str(p.symbol))
            else:
                with self.db.transaction(immediate=True) as conn:
                    conn.execute(
                        """
                        UPDATE positions SET sl_current=?, tp_current=?, gross_pnl=?, swap_total=?, net_pnl=?, updated_utc=?
                        WHERE position_id=?
                        """,
                        (
                            float(p.sl or 0.0),
                            float(p.tp or 0.0),
                            float(p.profit or 0.0),
                            float(p.swap or 0.0),
                            round(float(p.profit or 0.0) + float(p.swap or 0.0), 4),
                            self.clock.iso_now(),
                            pid,
                        ),
                    )

        # 2) Verificar posiciones que estaban OPEN en DB pero ya no están en MT5 -> confirmar cierre y sincronizar excursiones
        db_open = self.db.query_all("SELECT * FROM positions WHERE status='OPEN'")
        closed_candidates = [r for r in db_open if int(r["position_id"]) not in nl_open]
        if closed_candidates:
            start_dt = datetime.fromtimestamp(min(int(r["open_time_utc"]) for r in closed_candidates) - 3600, tz=UTC)
            end_dt = datetime.fromtimestamp(now_utc + 3600, tz=UTC)
            all_deals = self.gw.history_deals_get(start_dt, end_dt) or []

            for row in closed_candidates:
                pid = int(row["position_id"])
                pos_deals = [d for d in all_deals if int(d.position_id) == pid]
                if not pos_deals:
                    pos_deals = self.gw.history_deals_get(start_dt, end_dt, position_id=pid) or []
                outs = [d for d in pos_deals if int(d.entry) in (1, 3)]
                ins = [d for d in pos_deals if int(d.entry) == 0]
                if not outs or not ins:
                    continue

                vol_in = sum(float(d.volume) for d in ins)
                vol_out = sum(float(d.volume) for d in outs)
                if vol_out + 1e-7 < vol_in:
                    continue

                gross = sum(float(d.profit) for d in pos_deals)
                comm = sum(float(d.commission) for d in pos_deals)
                swap = sum(float(d.swap) for d in pos_deals)
                fee = sum(float(getattr(d, "fee", 0.0) or 0.0) for d in pos_deals)
                net = round(gross + comm + swap + fee, 4)
                last_out = max(outs, key=lambda d: int(getattr(d, "time_msc", int(d.time) * 1000)))
                close_utc = mt5_server_ts_to_utc(int(last_out.time))
                close_ms = int(getattr(last_out, "time_msc", close_utc * 1000))
                open_ms = int(row.get("fill_time_msc") or (int(row["open_time_utc"]) * 1000))
                dur_ms = max(0, close_ms - open_ms)
                duration = max(0, close_utc - int(row["open_time_utc"]))
                dur_exact_sec = round(dur_ms / 1000.0, 3)

                close_reason = self._infer_close_reason(pid, last_out)
                time_to_tp = dur_exact_sec if close_reason == CloseReason.TP.value else None
                time_to_sl = dur_exact_sec if close_reason == CloseReason.SL.value else None
                closed_under_60s = 1 if dur_ms < 60_000 else 0

                exc = self._reconstruct_closed_excursion(row, open_ms, close_ms, float(row.get("risk_usd") or 25.0), comm, swap)

                with self.db.transaction(immediate=True) as conn:
                    for d in pos_deals:
                        d_time = mt5_server_ts_to_utc(int(d.time))
                        d_net = round(float(d.profit) + float(d.commission) + float(d.swap) + float(getattr(d, "fee", 0.0) or 0.0), 4)
                        d_magic = int(d.magic) if int(d.magic) in NANOLIQUIDITY_MAGICS else int(row["magic"])
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO deals(
                                deal_ticket, order_ticket, position_id, modality, magic, symbol,
                                entry_type, deal_type, volume, price, profit, commission, swap, fee,
                                net_pnl, deal_time_utc, comment, reason_code
                            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                int(d.ticket),
                                int(d.order),
                                pid,
                                str(row["modality"]),
                                d_magic,
                                str(d.symbol),
                                int(d.entry),
                                int(d.type),
                                float(d.volume),
                                float(d.price),
                                float(d.profit),
                                float(d.commission),
                                float(d.swap),
                                float(getattr(d, "fee", 0.0) or 0.0),
                                d_net,
                                d_time,
                                str(getattr(d, "comment", "")),
                                int(getattr(d, "reason", 0) or 0),
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE positions SET
                            status='CLOSED', close_time_utc=?, close_time_msc=?, exit_price=?,
                            commission_total=?, swap_total=?, fee_total=?,
                            gross_pnl=?, net_pnl=?, close_reason=?, duration_seconds=?,
                            time_to_tp_seconds=?, time_to_sl_seconds=?, closed_under_60s=?,
                            mfe_usd=?, mae_usd=?, mfe_r=?, mae_r=?,
                            mfe_price=?, mae_price=?, mfe_ts_utc=?, mae_ts_utc=?,
                            milestone_times_json=?, excursion_samples=?, excursion_quality=?, excursion_coverage=?,
                            updated_utc=?
                        WHERE position_id=?
                        """,
                        (
                            close_utc,
                            close_ms,
                            float(last_out.price),
                            round(comm, 4),
                            round(swap, 4),
                            round(fee, 4),
                            round(gross, 4),
                            net,
                            close_reason,
                            duration,
                            time_to_tp,
                            time_to_sl,
                            closed_under_60s,
                            exc["mfe_usd"],
                            exc["mae_usd"],
                            exc["mfe_r"],
                            exc["mae_r"],
                            exc["mfe_price"],
                            exc["mae_price"],
                            exc["mfe_ts_utc"],
                            exc["mae_ts_utc"],
                            json.dumps(exc["milestones"], ensure_ascii=False),
                            exc["samples"],
                            exc["quality"],
                            exc["coverage"],
                            self.clock.iso_now(),
                            pid,
                        ),
                    )
                    conn.execute(
                        "UPDATE risk_reservations SET status='RELEASED', released_utc=? WHERE position_id=? AND status IN ('PENDING','ACTIVE')",
                        (self.clock.iso_now(), pid),
                    )
                self.db.log_audit(
                    "INFO",
                    "POSITION_CLOSED",
                    f"Posición {pid} ({row['modality']}) cerrada por {close_reason}: Neto USD {net:.2f}",
                    modality=str(row["modality"]),
                    symbol=str(row["symbol"]),
                    detail={"position_id": pid, "net_pnl": net, "close_reason": close_reason, "excursion_coverage": exc["coverage"]},
                )

    def place_pending_limit_order(
        self,
        *,
        modality: str,
        setup_id: str,
        plan: TradePlan,
        spec: SymbolSpec,
        expiry_utc: int,
        session_name: str,
        entry_reason: str,
        context_snapshot: dict[str, Any],
        equity_usd: float,
        now_utc: int,
    ) -> tuple[bool, str, int | None]:
        """Emite orden BUY LIMIT / SELL LIMIT en DEMO o Broker Virtual con reserva atómica de riesgo."""
        magic = self._magic_for_modality(modality)
        attempt_id = f"LIM-{modality[:6]}-{uuid.uuid4().hex[:8]}"

        dup = self.db.query_one(
            """
            SELECT order_ticket, state FROM orders
            WHERE setup_id = ? AND modality = ? AND order_kind = 'LIMIT' AND state IN ('PLACED', 'FILLED')
            """,
            (setup_id, modality),
        )
        if dup is not None:
            return False, f"Orden limit duplicada bloqueada ({dup['order_ticket']})", None

        reserved_ok, reservation_id, res_msg = self.budget_mgr.try_reserve_atomic(
            modality=modality,
            setup_id=setup_id,
            symbol=plan.symbol,
            amount_usd=plan.reserved_risk_usd,
            equity_usd=equity_usd,
            now_utc=now_utc,
        )
        if not reserved_ok or reservation_id is None:
            return False, res_msg, None

        is_buy = plan.direction == Side.BUY
        order_type = 2 if is_buy else 3  # ORDER_TYPE_BUY_LIMIT / ORDER_TYPE_SELL_LIMIT
        filling = self.gw.resolve_filling_mode(spec)
        req_signal_msc = int(context_snapshot.get("signal_time_msc") or (int(now_utc) * 1000))
        req_time_msc = int(round(self.clock.now_utc() * 1000))
        req: dict[str, Any] = {
            "action": 5,  # TRADE_ACTION_PENDING
            "symbol": spec.broker_symbol,
            "volume": plan.volume,
            "type": order_type,
            "price": plan.entry_price,
            "sl": plan.sl_price,
            "tp": plan.tp_price,
            "magic": magic,
            "comment": f"NL:SMC:{modality[-6:]}",
            "type_time": 1,  # ORDER_TIME_SPECIFIED
            "expiration": int(expiry_utc),
            "type_filling": filling,
            "signal_time_msc": req_signal_msc,
            "risk_usd": plan.reserved_risk_usd,
        }
        ctx_full = dict(context_snapshot or {})
        ctx_full["limit_emitted_utc"] = int(now_utc)
        ctx_full["target_liquidity_id"] = plan.target_level.level_id if plan.target_level else ""

        chk = self.gw.order_check(req)
        if chk is None or int(getattr(chk, "retcode", -1)) != 0:
            rc = getattr(chk, "retcode", None)
            msg = f"LIMIT ORDER_CHECK falló: retcode={rc}"
            self.budget_mgr.release_reservation(reservation_id, "RELEASED")
            self.db.log_audit("WARN", "LIMIT_ORDER_REJECTED", msg, modality=modality, symbol=plan.symbol)
            return False, msg, None

        res = self.gw.order_send(req)
        retcode = int(getattr(res, "retcode", -1)) if res is not None else -1
        order_tk = int(getattr(res, "order", 0) or 0) if res is not None else 0
        if res is None or retcode not in (10008, 10009) or order_tk <= 0:
            desc = RETCODE_DESCRIPTIONS.get(retcode, f"Retcode {retcode}")
            self.budget_mgr.release_reservation(reservation_id, "RELEASED")
            self.db.log_audit("WARN", "LIMIT_ORDER_REJECTED", f"Orden LIMIT rechazada: {desc}", modality=modality, symbol=plan.symbol)
            return False, desc, None

        ctx_full["order_ticket"] = order_tk
        raw_meta = {
            "tp_limit_price": plan.tp_price,
            "target_level_type": plan.target_level.level_type if plan.target_level else "",
            "tp_method": plan.tp_method,
            "expected_rr": plan.expected_rr,
            "risk_usd": plan.reserved_risk_usd,
            "commission_usd": plan.commission_usd,
            "swap_usd": plan.swap_usd,
            "sl_audit": plan.sl_audit,
        }
        now_iso = self.clock.iso_now()
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO orders(
                    order_ticket, attempt_id, modality, magic, symbol, direction, volume,
                    requested_price, sl_price, tp_price, state, created_utc, updated_utc, raw_json,
                    order_kind, expiry_utc, reservation_id, setup_id, session_name, entry_reason,
                    context_snapshot_json, engine_version
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PLACED', ?, ?, ?, 'LIMIT', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_tk, attempt_id, modality, magic, plan.symbol, plan.direction.value, plan.volume,
                    plan.entry_price, plan.sl_price, plan.tp_price, now_iso, now_iso,
                    json.dumps(raw_meta, ensure_ascii=False, default=str),
                    int(expiry_utc), reservation_id, setup_id, session_name, entry_reason,
                    json.dumps(ctx_full, ensure_ascii=False, default=str), ENGINE_VERSION,
                ),
            )
            conn.execute(
                "UPDATE setups SET state=?, order_ticket=?, limit_emitted_utc=?, updated_utc=? WHERE setup_id=?",
                ("PENDING_LIMIT_EMITTED", order_tk, int(now_utc), now_iso, setup_id),
            ) if self._has_setup_column("order_ticket") else conn.execute(
                "UPDATE setups SET state=?, updated_utc=? WHERE setup_id=?",
                ("PENDING_LIMIT_EMITTED", now_iso, setup_id),
            )
        self.db.log_audit(
            "INFO",
            "LIMIT_ORDER_PLACED",
            f"Orden {plan.direction.value} LIMIT #{order_tk} emitida @ {plan.entry_price} (SL={plan.sl_price}, TP={plan.tp_price}, RR={plan.expected_rr:.2f}R)",
            modality=modality,
            symbol=plan.symbol,
            detail={"order_ticket": order_tk, "expiry_utc": expiry_utc, "risk_usd": plan.reserved_risk_usd},
        )
        return True, f"Orden {plan.direction.value} LIMIT #{order_tk} colocada @ {plan.entry_price}", order_tk

    def _has_setup_column(self, col: str) -> bool:
        cols = {str(r["name"]) for r in self.db.query_all("PRAGMA table_info(setups)")}
        return col in cols

    def cancel_pending_limit_order(self, order_ticket: int, reason: str, now_utc: int, is_expired: bool = False) -> bool:
        """Cancela una orden limit pendiente y libera su reserva de riesgo atómicamente.

        Nota sobre ejecución real (DEMO/LIVE): el envío de TRADE_ACTION_REMOVE depende de la
        confirmación del broker y puede competir temporalmente con un fill en curso; si la orden
        ya se ejecutó antes de confirmarse la cancelación, se reconcilia como posición abierta.
        """
        row = self.db.query_one("SELECT * FROM orders WHERE order_ticket=? AND order_kind='LIMIT'", (int(order_ticket),))
        if row is None or str(row["state"]) != "PLACED":
            return False
        res = self.gw.order_send({"action": 8, "order": int(order_ticket), "symbol": str(row["symbol"]), "comment": reason})
        rc = int(getattr(res, "retcode", -1)) if res is not None else -1

        # En ejecución diferida por latencia (10008), registrar solicitud y esperar confirmación en reconciliación
        if rc == 10008:
            now_iso = self.clock.iso_now()
            with self.db.transaction(immediate=True) as conn:
                conn.execute(
                    "UPDATE orders SET cancel_reason=?, updated_utc=? WHERE order_ticket=? AND state='PLACED'",
                    (f"Cancelación pendiente confirmación broker: {reason}", now_iso, int(order_ticket)),
                )
            self.db.log_audit(
                "INFO",
                "LIMIT_ORDER_CANCEL_REQUESTED",
                f"Cancelación de LIMIT #{order_ticket} en tránsito (puede competir con fill): {reason}",
                modality=str(row["modality"]),
                symbol=str(row["symbol"]),
            )
            return False

        # Verificar si la orden realmente llenó en una carrera de latencia antes de marcar cancelación
        tk_int = int(order_ticket)
        open_pos = {int(getattr(p, "identifier", getattr(p, "ticket", 0))) for p in (self.gw.positions_get() or [])}
        if tk_int in open_pos:
            self.db.log_audit(
                "WARN",
                "CANCEL_LOST_RACE_TO_FILL",
                f"LIMIT #{tk_int} se ejecutó antes de confirmarse cancelación ({reason}); se conserva posición.",
                modality=str(row["modality"]),
                symbol=str(row["symbol"]),
            )
            return False
        start_dt = datetime.fromtimestamp(max(0, int(now_utc) - 86400), tz=UTC)
        end_dt = datetime.fromtimestamp(int(now_utc) + 3600, tz=UTC)
        deals = self.gw.history_deals_get(start_dt, end_dt, position_id=tk_int) or []
        if any(int(getattr(d, "entry", -1)) == 0 for d in deals):
            self.db.log_audit(
                "WARN",
                "CANCEL_LOST_RACE_TO_FILL",
                f"LIMIT #{tk_int} dejó deal de apertura previo a cancelación ({reason}); se reconciliará como FILLED.",
                modality=str(row["modality"]),
                symbol=str(row["symbol"]),
            )
            return False

        # Si ya no existe como orden ni como fill confirmado en broker/virtual, marcar estado terminal y liberar reserva
        broker_orders = {int(getattr(o, "order", getattr(o, "ticket", 0))) for o in (self.gw.orders_get() or [])}
        if rc in (10009, 10010) or tk_int not in broker_orders:
            new_st = "EXPIRED" if is_expired else "CANCELLED"
            setup_st = "SETUP_EXPIRED" if is_expired else "SETUP_INVALIDATED"
            rej_code = "PENDING_ORDER_EXPIRED" if is_expired else "PENDING_ORDER_CANCELLED"
            now_iso = self.clock.iso_now()
            with self.db.transaction(immediate=True) as conn:
                conn.execute(
                    "UPDATE orders SET state=?, cancel_reason=?, updated_utc=? WHERE order_ticket=?",
                    (new_st, reason, now_iso, tk_int),
                )
                conn.execute(
                    "UPDATE setups SET state=?, rejection_code=?, reason=?, updated_utc=? WHERE setup_id=?",
                    (setup_st, rej_code, reason, now_iso, str(row.get("setup_id") or "")),
                )
            res_id = str(row.get("reservation_id") or "")
            if res_id:
                self.budget_mgr.release_reservation(res_id, "RELEASED")
            self.db.log_audit(
                "INFO",
                f"LIMIT_ORDER_{new_st}",
                f"Orden LIMIT #{order_ticket} {new_st.lower()}: {reason}",
                modality=str(row["modality"]),
                symbol=str(row["symbol"]),
            )
            return True
        return False

    def _reconcile_pending_limit_orders(self, nl_open: dict[int, Any], now_utc: int) -> None:
        """Reconcilia órdenes BUY/SELL LIMIT colocadas: fills, fills+cierres rápidos, expiraciones y cancelaciones."""
        placed_rows = self.db.query_all("SELECT * FROM orders WHERE order_kind='LIMIT' AND state='PLACED'")
        if not placed_rows:
            return
        broker_orders = {int(getattr(o, "order", getattr(o, "ticket", 0))): o for o in (self.gw.orders_get() or [])}
        vb_orders_by_tk = {int(getattr(o, "order", 0)): o for o in (getattr(self.gw, "orders", []) or [])}

        for row in placed_rows:
            tk = int(row["order_ticket"])
            mod = str(row["modality"])
            sym = str(row["symbol"])
            res_id = str(row.get("reservation_id") or "")
            setup_id = str(row.get("setup_id") or "")
            raw_meta = json.loads(row.get("raw_json") or "{}")
            ctx_snap = json.loads(row.get("context_snapshot_json") or "{}")
            spec = self.gw.ensure_symbol(sym)
            if spec is None:
                continue

            # 1) Posición abierta proveniente de esta orden limit
            pos_obj = next((p for p in nl_open.values() if int(p.ticket) == tk or int(p.identifier) == tk), None)
            plan_stub = self._build_limit_plan_stub(row, raw_meta)
            if pos_obj is not None and plan_stub is not None:
                fill_px = float(pos_obj.price_open)
                fill_ms = int(getattr(pos_obj, "fill_time_msc", now_utc * 1000))
                now_iso = self.clock.iso_now()
                with self.db.transaction(immediate=True) as conn:
                    conn.execute(
                        "UPDATE orders SET state='FILLED', fill_price=?, fill_time_msc=?, updated_utc=? WHERE order_ticket=?",
                        (fill_px, fill_ms, now_iso, tk),
                    )
                    conn.execute(
                        "UPDATE setups SET state='POSITION_OPEN', updated_utc=? WHERE setup_id=?",
                        (now_iso, setup_id),
                    )
                self._verify_and_remediate_post_fill(
                    modality=mod,
                    magic=int(row["magic"]),
                    spec=spec,
                    pos_obj=pos_obj,
                    plan=plan_stub,
                    reservation_id=res_id,
                    session_name=str(row.get("session_name") or ""),
                    entry_reason=str(row.get("entry_reason") or ""),
                    setup_id=setup_id,
                    context_snapshot=ctx_snap,
                    now_utc=now_utc,
                )
                continue

            # 2) Orden aún vigente en el broker/virtual
            if tk in broker_orders:
                exp_u = int(row.get("expiry_utc") or 0)
                if exp_u > 0 and now_utc >= exp_u:
                    self.cancel_pending_limit_order(tk, f"Orden LIMIT expirada ({exp_u})", now_utc, is_expired=True)
                continue

            # 3) No está en broker_orders ni abierta: revisar si se ejecutó y cerró inmediatamente entre ciclos
            start_dt = datetime.fromtimestamp(max(0, now_utc - 86400), tz=UTC)
            end_dt = datetime.fromtimestamp(now_utc + 3600, tz=UTC)
            deals = self.gw.history_deals_get(start_dt, end_dt, position_id=tk) or []
            ins = [d for d in deals if int(d.entry) == 0]
            outs = [d for d in deals if int(d.entry) in (1, 3)]
            if ins and outs and plan_stub is not None:
                in_d = ins[0]
                fill_ms = int(getattr(in_d, "time_msc", mt5_server_ts_to_utc(int(in_d.time)) * 1000))
                now_iso = self.clock.iso_now()
                with self.db.transaction(immediate=True) as conn:
                    conn.execute(
                        "UPDATE orders SET state='FILLED', fill_price=?, fill_time_msc=?, updated_utc=? WHERE order_ticket=?",
                        (float(in_d.price), fill_ms, now_iso, tk),
                    )
                fake_pos = type(
                    "ClosedLimitPos",
                    (),
                    {
                        "identifier": tk,
                        "ticket": tk,
                        "time": int(in_d.time),
                        "open_time_msc": fill_ms,
                        "fill_time_msc": fill_ms,
                        "sl_tp_active_from_msc": fill_ms,
                        "signal_time_msc": ctx_snap.get("signal_time_msc"),
                        "request_time_msc": fill_ms,
                        "broker_arrival_time_msc": fill_ms,
                        "sl": plan_stub.sl_price,
                        "tp": plan_stub.tp_price,
                    },
                )()
                self._record_open_position(
                    fake_pos,
                    mod,
                    plan_stub,
                    float(in_d.price),
                    float(in_d.volume),
                    plan_stub.expected_rr,
                    plan_stub.reserved_risk_usd,
                    str(row.get("session_name") or ""),
                    str(row.get("entry_reason") or ""),
                    setup_id,
                    ctx_snap,
                    res_id,
                )
                continue

            # 4) Expirada o rechazada en el broker/virtual -> liberar reserva de riesgo
            vb_o = vb_orders_by_tk.get(tk)
            vb_st = str(getattr(vb_o, "state", "")) if vb_o is not None else ""
            vb_rsn = str(getattr(vb_o, "cancel_reason", "")) if vb_o is not None else ""
            exp_u = int(row.get("expiry_utc") or 0)
            is_exp = (vb_st == "EXPIRED") or (exp_u > 0 and now_utc >= exp_u and vb_st != "CANCELLED")
            final_st = "EXPIRED" if is_exp else "CANCELLED"
            reason = vb_rsn or ("Orden LIMIT expirada por ventana M5" if is_exp else "Orden LIMIT cancelada/rechazada")
            now_iso = self.clock.iso_now()
            with self.db.transaction(immediate=True) as conn:
                conn.execute(
                    "UPDATE orders SET state=?, cancel_reason=?, updated_utc=? WHERE order_ticket=?",
                    (final_st, reason, now_iso, tk),
                )
                conn.execute(
                    "UPDATE setups SET state=?, rejection_code=?, reason=?, updated_utc=? WHERE setup_id=?",
                    ("SETUP_EXPIRED" if is_exp else "SETUP_INVALIDATED", "PENDING_ORDER_EXPIRED" if is_exp else "PENDING_ORDER_CANCELLED", reason, now_iso, setup_id),
                )
            if res_id:
                self.budget_mgr.release_reservation(res_id, "RELEASED")

    @staticmethod
    def _build_limit_plan_stub(row: dict[str, Any], raw_meta: dict[str, Any]) -> TradePlan | None:
        from .models import LiquidityLevel
        from .risk import TradePlan
        try:
            direction = Side(str(row["direction"]))
            tp_lim = raw_meta.get("tp_limit_price", row.get("tp_price"))
            dummy_target = LiquidityLevel(
                level_id=str(json.loads(row.get("context_snapshot_json") or "{}").get("target_liquidity_id") or "SMC_TARGET"),
                symbol=str(row["symbol"]),
                level_type=str(raw_meta.get("target_level_type") or "EXT_LIQUIDITY"),
                direction_side="HIGH" if direction == Side.BUY else "LOW",
                price=float(tp_lim),
                formed_at_utc=0,
                available_from_utc=0,
                origin_session="",
                operational_date="",
            ) if tp_lim is not None else None
            risk_u = float(raw_meta.get("risk_usd") or 25.0)
            exp_rr = float(raw_meta.get("expected_rr") or 2.0)
            return TradePlan(
                approved=True,
                reason="Plan limit SMC reconstruido",
                symbol=str(row["symbol"]),
                direction=direction,
                entry_price=float(row["requested_price"]),
                sl_price=float(row["sl_price"]),
                tp_price=float(row["tp_price"]),
                target_level=dummy_target,
                volume=float(row["volume"]),
                risk_usd=risk_u,
                reserved_risk_usd=risk_u,
                gross_tp_usd=risk_u * exp_rr,
                net_tp_usd=risk_u * exp_rr,
                expected_rr=exp_rr,
                commission_usd=float(raw_meta.get("commission_usd") or 0.0),
                slippage_reserve_usd=0.0,
                estimated_swap_usd=float(raw_meta.get("swap_usd") or 0.0),
                spread_ticks=0.0,
                margin_required_usd=0.0,
                swap_is_estimate=False,
                tp_method=str(raw_meta.get("tp_method") or "STRUCTURAL_SMC"),
                tp_limit_price=float(tp_lim) if tp_lim is not None else None,
                swap_usd=float(raw_meta.get("swap_usd") or 0.0),
                sl_audit=dict(raw_meta.get("sl_audit") or {}),
            )
        except Exception:
            return None

    def _reconcile_pending_attempts(self, nl_open: dict[int, Any], now_utc: int) -> None:
        """Reconcilia órdenes diferidas por latencia (PENDING_FILL) una vez arribadas al broker."""
        pending_attempts = self.db.query_all("SELECT * FROM execution_attempts WHERE state='PENDING_FILL'")
        if not pending_attempts:
            return
        rejected_by_order = {int(r["order"]): r for r in (getattr(self.gw, "rejected_orders", []) or [])}

        for att in pending_attempts:
            att_id = str(att["attempt_id"])
            order_tk = int(att.get("order_ticket") or 0)
            req_wrap = json.loads(att.get("request_json") or "{}")
            pctx = req_wrap.get("pending_context") or {}
            reservation_id = str(pctx.get("reservation_id") or "")
            spec = self.gw.ensure_symbol(str(att["symbol"]))
            if spec is None:
                continue

            if order_tk in rejected_by_order:
                rej = rejected_by_order[order_tk]
                self._update_attempt(
                    att_id,
                    "REJECTED",
                    int(rej.get("retcode") or -1),
                    order_tk,
                    0,
                    None,
                    None,
                    None,
                    str(rej.get("reason") or "Rechazada al arribar al broker"),
                    rej,
                )
                if reservation_id:
                    self.budget_mgr.release_reservation(reservation_id, "RELEASED")
                continue

            pos_obj = next((p for p in nl_open.values() if int(p.ticket) == order_tk or int(p.identifier) == order_tk), None)
            meta_plan = self._build_plan_from_attempt(att, pctx)
            if pos_obj is not None and meta_plan is not None:
                pos_id = int(pos_obj.identifier)
                fill_ms = getattr(pos_obj, "fill_time_msc", None)
                self._update_attempt(
                    att_id,
                    "FILLED",
                    10009,
                    order_tk,
                    0,
                    pos_id,
                    float(pos_obj.price_open),
                    float(pos_obj.volume),
                    "Orden diferida ejecutada en broker",
                    {"order": order_tk, "fill_price": float(pos_obj.price_open)},
                    fill_time_msc=int(fill_ms) if fill_ms is not None else None,
                )
                self._verify_and_remediate_post_fill(
                    modality=str(att["modality"]),
                    magic=int(att["magic"]),
                    spec=spec,
                    pos_obj=pos_obj,
                    plan=meta_plan,
                    reservation_id=reservation_id,
                    session_name=str(pctx.get("session_name") or ""),
                    entry_reason=str(pctx.get("entry_reason") or ""),
                    setup_id=str(att["setup_id"]),
                    context_snapshot=dict(pctx.get("context_snapshot") or {}),
                    now_utc=now_utc,
                )
                continue

            # Si ya abrió y cerró dentro del mismo intervalo advance_to antes de conciliarse aquí
            start_dt = datetime.fromtimestamp(max(0, now_utc - 86400), tz=UTC)
            end_dt = datetime.fromtimestamp(now_utc + 3600, tz=UTC)
            deals = self.gw.history_deals_get(start_dt, end_dt, position_id=order_tk) or []
            ins = [d for d in deals if int(d.entry) == 0]
            outs = [d for d in deals if int(d.entry) in (1, 3)]
            if ins and outs and meta_plan is not None:
                in_d = ins[0]
                fill_ms = int(getattr(in_d, "time_msc", mt5_server_ts_to_utc(int(in_d.time)) * 1000))
                self._update_attempt(
                    att_id,
                    "FILLED_AND_CLOSED",
                    10009,
                    order_tk,
                    int(in_d.ticket),
                    order_tk,
                    float(in_d.price),
                    float(in_d.volume),
                    "Orden diferida ejecutada y cerrada en broker",
                    {"order": order_tk, "fill_price": float(in_d.price)},
                    fill_time_msc=fill_ms,
                )
                fake_pos = type(
                    "ClosedDeferredPos",
                    (),
                    {
                        "identifier": order_tk,
                        "ticket": order_tk,
                        "time": int(in_d.time),
                        "open_time_msc": fill_ms,
                        "fill_time_msc": fill_ms,
                        "sl_tp_active_from_msc": fill_ms,
                        "signal_time_msc": att.get("signal_time_msc"),
                        "request_time_msc": att.get("request_time_msc"),
                        "broker_arrival_time_msc": att.get("broker_arrival_time_msc"),
                        "sl": meta_plan.sl_price,
                        "tp": meta_plan.tp_price,
                    },
                )()
                self._record_open_position(
                    fake_pos,
                    str(att["modality"]),
                    meta_plan,
                    float(in_d.price),
                    float(in_d.volume),
                    meta_plan.expected_rr,
                    meta_plan.reserved_risk_usd,
                    str(pctx.get("session_name") or ""),
                    str(pctx.get("entry_reason") or ""),
                    str(att["setup_id"]),
                    dict(pctx.get("context_snapshot") or {}),
                    reservation_id,
                )

    @staticmethod
    def _build_plan_from_attempt(att: dict[str, Any], pctx: dict[str, Any]) -> TradePlan | None:
        from .models import LiquidityLevel
        from .risk import TradePlan

        try:
            direction = Side(str(att["direction"]))
            tp_lim = pctx.get("tp_limit_price")
            dummy_target = (
                LiquidityLevel(
                    level_id="RESTORED_TARGET",
                    symbol=str(att["symbol"]),
                    level_type=str(pctx.get("target_level_type") or "LIQUIDITY"),
                    direction_side="HIGH" if direction == Side.BUY else "LOW",
                    price=float(tp_lim),
                    formed_at_utc=0,
                    available_from_utc=0,
                    origin_session="",
                    operational_date="",
                )
                if tp_lim is not None
                else None
            )
            return TradePlan(
                approved=True,
                symbol=str(att["symbol"]),
                direction=direction,
                entry_price=float(att["requested_price"]),
                sl_price=float(att["sl_price"]),
                tp_price=float(att["tp_price"]),
                volume=float(att["volume"]),
                risk_usd=float(att["reserved_risk_usd"]),
                reserved_risk_usd=float(att["reserved_risk_usd"]),
                commission_usd=float(pctx.get("commission_usd") or 0.0),
                swap_usd=float(pctx.get("swap_usd") or 0.0),
                net_tp_usd=float(att["reserved_risk_usd"]) * float(att["expected_rr"]),
                expected_rr=float(att["expected_rr"]),
                target_level=dummy_target,
                reason="Plan diferido reconstruido",
                tp_limit_price=float(tp_lim) if tp_lim is not None else None,
                sl_before_margin=pctx.get("sl_before_margin"),
                sl_audit=dict(pctx.get("sl_audit") or {}),
            )
        except Exception:
            return None

    def _reconstruct_closed_excursion(
        self,
        row: dict[str, Any],
        open_ms: int,
        close_ms: int,
        risk_usd: float,
        comm: float,
        swap: float,
    ) -> dict[str, Any]:
        pid = int(row["position_id"])
        if hasattr(self.gw, "get_position_excursion"):
            vb_exc = self.gw.get_position_excursion(pid)
            if vb_exc is not None:
                cov = str(vb_exc.get("coverage") or "VERIFICADA_TICK")
                samples = int(vb_exc.get("samples") or 0)
                return {
                    "mfe_usd": round(float(vb_exc.get("mfe_usd") or 0.0), 4),
                    "mae_usd": round(float(vb_exc.get("mae_usd") or 0.0), 4),
                    "mfe_r": round(float(vb_exc.get("mfe_r") or 0.0), 3),
                    "mae_r": round(float(vb_exc.get("mae_r") or 0.0), 3),
                    "mfe_price": vb_exc.get("mfe_price"),
                    "mae_price": vb_exc.get("mae_price"),
                    "mfe_ts_utc": vb_exc.get("mfe_ts_utc"),
                    "mae_ts_utc": vb_exc.get("mae_ts_utc"),
                    "milestones": dict(vb_exc.get("milestones") or {}),
                    "samples": samples,
                    "quality": "COMPLETA" if cov == "VERIFICADA_TICK" else ("PARCIAL" if samples > 0 else "SIN_MUESTRAS"),
                    "coverage": cov,
                }

        # Reconstrucción en modo DEMO usando ticks reales MT5 [open, close] si el gateway los soporta
        sym = str(row["symbol"])
        is_buy = str(row["direction"]) == "BUY"
        vol = float(row["volume"])
        entry = float(row["entry_price"])
        if hasattr(self.gw, "copy_ticks_range") and risk_usd > 0:
            try:
                spec = self.gw.ensure_symbol(sym)
                bsym = spec.broker_symbol if spec else sym
                s_dt = datetime.fromtimestamp(max(0, (open_ms // 1000) - 1), tz=UTC)
                e_dt = datetime.fromtimestamp((close_ms // 1000) + 1, tz=UTC)
                raw_ticks = self.gw.copy_ticks_range(bsym, s_dt, e_dt)
                if raw_ticks is not None and len(raw_ticks) > 0:
                    mfe_usd = 0.0
                    mae_usd = 0.0
                    mfe_px = entry
                    mae_px = entry
                    mfe_ts = open_ms / 1000.0
                    mae_ts = open_ms / 1000.0
                    milestones: dict[str, Any] = {}
                    samples = 0
                    comm_abs = abs(comm)
                    for tk in raw_ticks:
                        t_ms = int(getattr(tk, "time_msc", 0) or (tk["time_msc"] if isinstance(tk, dict) else int(tk["time_msc"])))
                        if t_ms <= open_ms or t_ms > close_ms:
                            continue
                        px = float(tk["bid"] if is_buy else tk["ask"])
                        pnl = self.gw.calc_profit(0 if is_buy else 1, bsym, vol, entry, px)
                        if pnl is None:
                            continue
                        samples += 1
                        if pnl > mfe_usd:
                            mfe_usd = pnl
                            mfe_px = px
                            mfe_ts = t_ms / 1000.0
                        if pnl < mae_usd:
                            mae_usd = pnl
                            mae_px = px
                            mae_ts = t_ms / 1000.0
                        net_r = (pnl - comm_abs + swap) / risk_usd
                        for lvl_r in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0):
                            km = f"{lvl_r:.1f}R"
                            if km not in milestones and net_r >= lvl_r - 1e-9:
                                milestones[km] = {"ts_utc": t_ms / 1000.0, "r": lvl_r, "price": px}
                    if samples > 0:
                        return {
                            "mfe_usd": round(max(0.0, mfe_usd), 4),
                            "mae_usd": round(min(0.0, mae_usd), 4),
                            "mfe_r": round(max(0.0, mfe_usd) / risk_usd, 3),
                            "mae_r": round(min(0.0, mae_usd) / risk_usd, 3),
                            "mfe_price": mfe_px,
                            "mae_price": mae_px,
                            "mfe_ts_utc": mfe_ts,
                            "mae_ts_utc": mae_ts,
                            "milestones": milestones,
                            "samples": samples,
                            "quality": "COMPLETA",
                            "coverage": "VERIFICADA_TICK",
                        }
            except Exception:
                pass

        # Respaldo explícito cuando no hay ticks suficientes
        try:
            old_m = json.loads(row.get("milestone_times_json") or "{}")
        except Exception:
            old_m = {}
        samples = int(row.get("excursion_samples") or 0)
        return {
            "mfe_usd": float(row.get("mfe_usd") or 0.0),
            "mae_usd": float(row.get("mae_usd") or 0.0),
            "mfe_r": float(row.get("mfe_r") or 0.0),
            "mae_r": float(row.get("mae_r") or 0.0),
            "mfe_price": row.get("mfe_price"),
            "mae_price": row.get("mae_price"),
            "mfe_ts_utc": row.get("mfe_ts_utc"),
            "mae_ts_utc": row.get("mae_ts_utc"),
            "milestones": old_m,
            "samples": samples,
            "quality": "PARCIAL" if samples > 0 else "SIN_MUESTRAS",
            "coverage": "ESTIMADA_INCOMPLETA" if samples > 0 else "SIN_MUESTRAS",
        }

    def _infer_close_reason(self, position_id: int, close_deal: Any) -> str:
        if position_id in self._pending_close_reasons:
            return self._pending_close_reasons.pop(position_id)
        comment = str(getattr(close_deal, "comment", "")).lower()
        reason_code = int(getattr(close_deal, "reason", 0) or 0)
        if reason_code == 5 or "[tp" in comment:
            return CloseReason.TP.value
        if reason_code == 4 or "[sl" in comment:
            return CloseReason.SL.value
        if "cierre_semanal" in comment or "weekly" in comment:
            return CloseReason.WEEKLY_CLOSE.value
        if "cierre_manual" in comment or "manual" in comment:
            return CloseReason.MANUAL_CLOSE.value
        if "correctivo" in comment:
            return CloseReason.CORRECTIVE_EXECUTION_ERROR.value
        return CloseReason.OTHER.value

    def _save_attempt(
        self,
        attempt_id: str,
        setup_id: str,
        modality: str,
        magic: int,
        plan: TradePlan,
        state: str,
        retcode: int | None,
        order_ticket: int | None,
        deal_ticket: int | None,
        position_id: int | None,
        executed_price: float | None,
        executed_volume: float | None,
        error_message: str,
        req: dict[str, Any],
        resp: dict[str, Any],
        signal_time_msc: int | None = None,
        request_time_msc: int | None = None,
    ) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO execution_attempts(
                    attempt_id, ts_utc, setup_id, modality, magic, symbol, direction,
                    volume, requested_price, sl_price, tp_price, expected_rr, reserved_risk_usd,
                    state, retcode, order_ticket, deal_ticket, position_id,
                    executed_price, executed_volume, error_message, request_json, response_json,
                    signal_time_msc, request_time_msc
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    self.clock.iso_now(),
                    setup_id,
                    modality,
                    magic,
                    plan.symbol,
                    plan.direction.value,
                    plan.volume,
                    plan.entry_price,
                    plan.sl_price,
                    plan.tp_price,
                    plan.expected_rr,
                    plan.reserved_risk_usd,
                    state,
                    retcode,
                    order_ticket,
                    deal_ticket,
                    position_id,
                    executed_price,
                    executed_volume,
                    error_message,
                    json.dumps(req, default=str),
                    json.dumps(resp, default=str),
                    signal_time_msc,
                    request_time_msc,
                ),
            )

    def _update_attempt(
        self,
        attempt_id: str,
        state: str,
        retcode: int | None,
        order_ticket: int | None,
        deal_ticket: int | None,
        position_id: int | None,
        executed_price: float | None,
        executed_volume: float | None,
        error_message: str,
        resp: dict[str, Any],
        broker_arrival_time_msc: int | None = None,
        fill_time_msc: int | None = None,
    ) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                UPDATE execution_attempts
                SET state=?, retcode=?, order_ticket=?, deal_ticket=?, position_id=?,
                    executed_price=?, executed_volume=?, error_message=?, response_json=?,
                    broker_arrival_time_msc=COALESCE(?, broker_arrival_time_msc),
                    fill_time_msc=COALESCE(?, fill_time_msc)
                WHERE attempt_id=?
                """,
                (
                    state,
                    retcode,
                    order_ticket,
                    deal_ticket,
                    position_id,
                    executed_price,
                    executed_volume,
                    error_message,
                    json.dumps(resp, default=str),
                    broker_arrival_time_msc,
                    fill_time_msc,
                    attempt_id,
                ),
            )
