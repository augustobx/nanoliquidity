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
from .models import CloseReason, ModalityId, Side, SymbolSpec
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


def _read_mql5_session_close(symbol: str, weekday_ny: int) -> str | None:
    base = Path.home() / "AppData" / "Roaming" / "MetaQuotes" / "Terminal"
    if not base.exists():
        return None
    for term_dir in base.iterdir():
        cand = term_dir / "MQL5" / "Files" / "nanoliquidity_sessions.json"
        if not cand.exists():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8-sig"))
            sym_map = (data.get("symbols") or {}).get(symbol) or {}
            # MQL5 DayOfWeek: Sun=0..Sat=6; Python weekday(): Mon=0..Sun=6
            mql_dow = str((weekday_ny + 1) % 7)
            val = sym_map.get(mql_dow)
            if isinstance(val, str) and ":" in val:
                return val
        except Exception:
            continue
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

        # Verificar que no haya intento ya confirmado/enviado para el mismo setup y modalidad
        dup = self.db.query_one(
            """
            SELECT attempt_id, state FROM execution_attempts
            WHERE setup_id = ? AND modality = ? AND state IN ('SUBMITTED', 'FILLED', 'UNCERTAIN')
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
        }

        # Validación previa con order_check de MT5
        chk = self.gw.order_check(req)
        if chk is None or int(getattr(chk, "retcode", -1)) != 0:
            rc = getattr(chk, "retcode", None)
            msg = f"ORDER_CHECK falló: retcode={rc} ({RETCODE_DESCRIPTIONS.get(int(rc), '') if rc is not None else self.gw.last_error()})"
            self._save_attempt(attempt_id, setup_id, modality, magic, plan, "REJECTED_CHECK", rc, None, None, None, None, None, msg, req, {})
            self.budget_mgr.release_reservation(reservation_id, "RELEASED")
            self.db.log_audit("WARN", "EXECUTION", msg, modality=modality, symbol=plan.symbol)
            return False, msg, None

        # Persistir intento ANTES de enviar para prevenir duplicados si ocurre caída o resultado incierto
        self._save_attempt(attempt_id, setup_id, modality, magic, plan, "SUBMITTED", None, None, None, None, None, None, "Enviando orden a MT5", req, {})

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
        resp_dict = {
            "retcode": retcode,
            "order": order_tk,
            "deal": deal_tk,
            "volume": fill_vol,
            "price": fill_price,
            "comment": str(getattr(res, "comment", "")),
        }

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
        self._update_attempt(attempt_id, "FILLED", retcode, order_tk, deal_tk, pos_id, float(pos_obj.price_open), float(pos_obj.volume), "Ejecución confirmada", resp_dict)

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

        actual_risk_usd = round(-loss_fill + comm_total, 4)
        actual_net_tp_usd = round(gain_fill - comm_total, 4)
        fill_rr = round(actual_net_tp_usd / actual_risk_usd, 4) if actual_risk_usd > 0 else 0.0

        max_risk = float(self.cfg["risk"]["max_risk_per_trade_usd"])
        min_rr = float(self.cfg["risk"]["min_net_rr"])

        if actual_risk_usd > max_risk + 1e-6:
            self.db.log_audit(
                "CRITICAL",
                "POST_FILL_RISK_BREACH",
                f"Posición {pos_id} excedió riesgo permitido tras fill (USD {actual_risk_usd:.2f} > {max_risk:.2f}). Cerrando por seguridad sin ampliar SL.",
                modality=modality,
                symbol=plan.symbol,
            )
            self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, fill_rr, actual_risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id)
            self.close_position_verified(pos_id, CloseReason.CORRECTIVE_RISK_EXCEEDED, now_utc)
            return False, f"Cierre correctivo: riesgo post-fill USD {actual_risk_usd:.2f} supera USD {max_risk:.2f}"

        if fill_rr + 1e-6 < min_rr:
            self.db.log_audit(
                "CRITICAL",
                "POST_FILL_RR_BREACH",
                f"Posición {pos_id} quedó por debajo de {min_rr}R neto tras fill ({fill_rr:.2f}R). Ejecutando cierre correctivo sin inventar nuevo TP.",
                modality=modality,
                symbol=plan.symbol,
            )
            self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, fill_rr, actual_risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id)
            self.close_position_verified(pos_id, CloseReason.CORRECTIVE_RR_BREACH, now_utc)
            return False, f"Cierre correctivo: RR post-fill ({fill_rr:.2f}R) inferior a {min_rr:.2f}R"

        self._record_open_position(pos_obj, modality, plan, actual_entry, actual_vol, fill_rr, actual_risk_usd, session_name, entry_reason, setup_id, context_snapshot, reservation_id)
        self.db.log_audit(
            "INFO",
            "POSITION_OPENED",
            f"Posición {pos_id} confirmada: {modality} {plan.symbol} {plan.direction.value} vol={actual_vol} @ {actual_entry} | SL={actual_sl} TP={actual_tp} | Riesgo=USD {actual_risk_usd:.2f} | RR={fill_rr:.2f}R",
            modality=modality,
            symbol=plan.symbol,
            detail={"position_id": pos_id, "fill_rr": fill_rr, "risk_usd": actual_risk_usd},
        )
        return True, f"Posición {pos_id} abierta y validada (RR={fill_rr:.2f}R)"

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
    ) -> None:
        from .config import utc_iso_now

        pos_id = int(pos_obj.identifier)
        open_utc = mt5_server_ts_to_utc(int(pos_obj.time))
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO positions(
                    position_id, ticket, modality, magic, symbol, direction, volume,
                    open_time_utc, requested_entry, entry_price, sl_initial, tp_initial,
                    sl_current, tp_current, expected_rr, fill_rr, risk_usd,
                    status, session_name, entry_reason, setup_id, context_snapshot_json, updated_utc
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?)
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
        """Reconcilia posiciones abiertas, cerradas y deals exclusivamente de NanoLiquidity."""
        from .config import utc_iso_now

        mt5_positions = self.gw.positions_get()
        if mt5_positions is None:
            return

        nl_open = {int(p.identifier): p for p in mt5_positions if int(p.magic) in NANOLIQUIDITY_MAGICS}
        db_open = self.db.query_all("SELECT * FROM positions WHERE status='OPEN'")
        db_open_ids = {int(r["position_id"]) for r in db_open}

        # 1) Incorporar posiciones NanoLiquidity visibles en MT5 que faltaran en DB (recuperación tras reinicio)
        for pid, p in nl_open.items():
            modality = NANOLIQUIDITY_MAGICS[int(p.magic)]
            if pid not in db_open_ids:
                direction = Side.BUY.value if int(p.type) == 0 else Side.SELL.value
                open_utc = mt5_server_ts_to_utc(int(p.time))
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
                            status, session_name, entry_reason, setup_id, updated_utc
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 4.0, 4.0, ?, 'OPEN', 'RECUPERADA', 'Posición recuperada de MT5 tras reinicio', '', ?)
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
                            utc_iso_now(),
                        ),
                    )
                self.db.log_audit("INFO", "RECONCILIATION", f"Posición {pid} recuperada en SQLite desde MT5", modality=modality, symbol=str(p.symbol))
            else:
                # Actualizar P&L flotante y SL/TP actuales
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
                            utc_iso_now(),
                            pid,
                        ),
                    )

        # 2) Verificar posiciones que estaban OPEN en DB pero ya no están en MT5 -> confirmar cierre en deals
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
                last_out = max(outs, key=lambda d: int(d.time))
                close_utc = mt5_server_ts_to_utc(int(last_out.time))
                duration = max(0, close_utc - int(row["open_time_utc"]))

                close_reason = self._infer_close_reason(pid, last_out)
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
                            status='CLOSED', close_time_utc=?, exit_price=?,
                            commission_total=?, swap_total=?, fee_total=?,
                            gross_pnl=?, net_pnl=?, close_reason=?, duration_seconds=?, updated_utc=?
                        WHERE position_id=?
                        """,
                        (
                            close_utc,
                            float(last_out.price),
                            round(comm, 4),
                            round(swap, 4),
                            round(fee, 4),
                            round(gross, 4),
                            net,
                            close_reason,
                            duration,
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
                    detail={"position_id": pid, "net_pnl": net, "close_reason": close_reason},
                )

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
    ) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO execution_attempts(
                    attempt_id, ts_utc, setup_id, modality, magic, symbol, direction,
                    volume, requested_price, sl_price, tp_price, expected_rr, reserved_risk_usd,
                    state, retcode, order_ticket, deal_ticket, position_id,
                    executed_price, executed_volume, error_message, request_json, response_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
    ) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                UPDATE execution_attempts
                SET state=?, retcode=?, order_ticket=?, deal_ticket=?, position_id=?,
                    executed_price=?, executed_volume=?, error_message=?, response_json=?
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
                    attempt_id,
                ),
            )
