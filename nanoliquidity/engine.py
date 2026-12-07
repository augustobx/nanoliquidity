"""Motor autónomo principal de NanoLiquidity V1.1."""

from __future__ import annotations

import argparse
import json
import msvcrt
import signal
import sys
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .accounting import AccountingService
from .calendar_service import EconomicCalendarService
from .clock import Clock, RealClock
from .config import load_config
from .db import Database
from .execution import ExecutionManager, NANOLIQUIDITY_MAGICS, resolve_effective_weekly_close
from .liquidity import LiquidityLevel, classify_h1_structure, compute_sessions_and_liquidity, detect_pivots
from .market_data import MarketDataService, SymbolFeedSnapshot
from .models import CloseReason, ENGINE_VERSION, LevelStatus, ModalityId, OperationalMode, RejectionCode, SetupState, Side
from .mt5_gateway import MT5Gateway, RealMT5Gateway
from .parity import RuntimeEventAdapter
from .risk import RiskBudgetManager, evaluate_trade_plan
from .strategy_liquidity import LiquidityHunterEngine, check_h1_filter
from .strategy_orb import NasdaqORBEngine
from .time_utils import TZ_NY, UTC


ROOT_DIR = Path(__file__).resolve().parent.parent


class SingleInstanceLock:
    """Bloqueo exclusivo de sistema operativo en Windows para impedir múltiples instancias del motor."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fh: Any = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+b")
        self._fh.seek(0, 2)
        if self._fh.tell() == 0:
            self._fh.write(b"0")
            self._fh.flush()
        self._fh.seek(0)
        try:
            msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self._fh.close()
            self._fh = None
            raise RuntimeError("Ya existe otra instancia activa del motor NanoLiquidity.") from exc

    def release(self) -> None:
        if self._fh is not None:
            try:
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                self._fh.close()
            finally:
                self._fh = None


class NanoLiquidityEngine:
    """Orquestador determinista de datos, estrategias A/B, riesgo, noticias y ejecución MT5."""

    def __init__(
        self,
        cfg_path: str | Path,
        gw: MT5Gateway | None = None,
        demo_orders_authorized: bool = False,
        clock: Clock | None = None,
        persist_live_state: bool = True,
        parity_recorder: Any = None,
        cfg_override: dict[str, Any] | None = None,
    ) -> None:
        self.cfg_path = Path(cfg_path)
        self.cfg = cfg_override if cfg_override is not None else load_config(self.cfg_path)
        self.clock: Clock = clock or RealClock()
        self.demo_orders_authorized = demo_orders_authorized
        self.persist_live_state = persist_live_state
        self.parity_recorder = parity_recorder

        if self.cfg["operational_mode"] == OperationalMode.BACKTEST.value:
            if gw is None or isinstance(gw, RealMT5Gateway) or not self.clock.is_virtual:
                raise RuntimeError("SEGURIDAD: El modo BACKTEST requiere reloj virtual y broker virtual aislado.")
        elif demo_orders_authorized and self.cfg["operational_mode"] == OperationalMode.MONITOR_ONLY.value:
            self.cfg["operational_mode"] = OperationalMode.DEMO_ORDERS.value

        db_path = Path(self.cfg["db_path"])
        if not db_path.is_absolute():
            db_path = self.cfg_path.parent / db_path
        self.db = Database(db_path, clock=self.clock)
        self.gw = gw or RealMT5Gateway()
        self.market_data = MarketDataService(self.gw, self.cfg)
        self.budget_mgr = RiskBudgetManager(self.db, self.cfg, clock=self.clock)
        self.calendar = EconomicCalendarService(self.db, self.cfg, clock=self.clock)
        self.execution = ExecutionManager(self.gw, self.db, self.cfg, self.budget_mgr, clock=self.clock)
        self.accounting = AccountingService(self.db)

        self.gold_engine = LiquidityHunterEngine(self.cfg, clock=self.clock)
        self.orb_engine = NasdaqORBEngine(self.cfg, clock=self.clock)

        self.expected_account_key: str | None = None
        self.last_calendar_refresh_utc: int = 0
        self.last_config_mtime: float = self.cfg_path.stat().st_mtime if self.cfg_path.exists() else 0.0
        self.persisted_levels: dict[str, dict[str, LiquidityLevel]] = {"XAUUSD": {}, "NAS100": {}}
        self._cached_sessions_levels: dict[str, tuple[tuple[int, int], list[Any], list[LiquidityLevel]]] = {}
        self._last_persisted_bar: dict[tuple[str, str], int] = {}
        self._last_or_status_persisted: str = ""
        self._last_modality_live: dict[str, Any] = {}
        self.event_adapter = RuntimeEventAdapter()
        self._cycle_count: int = 0
        self._running = False

    def startup(self, now_utc: int | None = None) -> None:
        """Inicializa conexión MT5, verifica cuenta, recupera estado y reconcilia posiciones."""
        now_ts = int(now_utc if now_utc is not None else self.clock.now_utc())
        if not self.gw.initialize():
            raise RuntimeError(f"No se pudo inicializar MT5: {self.gw.last_error()}")

        require_send = self._is_demo_orders_active()
        acct = self.gw.validate_account(
            broker_substr=str(self.cfg["broker"]),
            require_demo=True,
            require_usd=True,
            require_hedge=True,
            require_trade_permissions=require_send,
        )
        if not acct.ok:
            raise RuntimeError(f"Validación de cuenta MT5 fallida: {acct.reason}")

        self.expected_account_key = acct.account_key
        self._load_persisted_levels()
        self._discard_expired_persisted_setups(now_ts)
        self.execution.reconcile_with_mt5(now_ts)
        self.calendar.refresh(now_ts)
        self.last_calendar_refresh_utc = now_ts

        self.db.log_audit(
            "INFO",
            "ENGINE_START",
            f"Motor NanoLiquidity V{ENGINE_VERSION} iniciado en modo {self.cfg['operational_mode']} (cuenta {acct.account_key})",
            detail={"account": acct.account_key, "mode": self.cfg["operational_mode"], "engine_version": ENGINE_VERSION},
        )

    def _is_demo_orders_active(self) -> bool:
        if self.cfg["operational_mode"] == OperationalMode.BACKTEST.value:
            return self.clock.is_virtual and not isinstance(self.gw, RealMT5Gateway)
        return (
            self.demo_orders_authorized
            and self.cfg["operational_mode"] == OperationalMode.DEMO_ORDERS.value
        )

    def _maybe_reload_config(self) -> None:
        if self.clock.is_virtual or not self.cfg_path.exists():
            return
        mtime = self.cfg_path.stat().st_mtime
        if mtime <= self.last_config_mtime:
            return
        try:
            new_cfg = load_config(self.cfg_path)
            # Preservar el modo seguro: nunca auto-activar DEMO_ORDERS sin bandera explícita de autorización
            if not self.demo_orders_authorized and new_cfg["operational_mode"] == OperationalMode.DEMO_ORDERS.value:
                new_cfg["operational_mode"] = OperationalMode.MONITOR_ONLY.value
            self.cfg = new_cfg
            self.market_data.cfg = new_cfg
            self.budget_mgr.cfg = new_cfg
            self.calendar.cfg = new_cfg
            self.execution.cfg = new_cfg
            self.gold_engine.cfg = new_cfg
            self.orb_engine.cfg = new_cfg
            self.last_config_mtime = mtime
            self.db.log_audit("INFO", "CONFIG_RELOAD", "Configuración recargada en caliente sin alterar posiciones abiertas")
        except Exception as exc:
            self.db.log_audit("ERROR", "CONFIG_ERROR", f"Error recargando config.json: {exc}", dedupe_key=str(exc))

    def _load_persisted_levels(self) -> None:
        rows = self.db.query_all("SELECT * FROM liquidity_levels")
        for r in rows:
            sym = str(r["symbol"])
            if sym not in self.persisted_levels:
                continue
            lvl = LiquidityLevel(
                level_id=str(r["level_id"]),
                symbol=sym,
                level_type=str(r["level_type"]),
                direction_side=str(r["direction_side"]),
                price=float(r["price"]),
                formed_at_utc=int(r["formed_at_utc"]),
                available_from_utc=int(r["available_from_utc"]),
                origin_session=str(r["origin_session"]),
                operational_date=str(r["operational_date"]),
                status=LevelStatus(str(r["status"])),
                reached_at_utc=r["reached_at_utc"],
                swept_at_utc=r["swept_at_utc"],
                consumed_at_utc=r.get("consumed_at_utc"),
                invalidated_at_utc=r["invalidated_at_utc"],
                expired_at_utc=r.get("expired_at_utc"),
                invalidation_reason=str(r.get("invalidation_reason") or ""),
                merged_labels=json.loads(r["merged_labels_json"]),
                associated_setups=json.loads(r["associated_setups_json"]),
                category=str(r.get("category") or "SESSION"),
                zone_low=r.get("zone_low"),
                zone_high=r.get("zone_high"),
                confirmed_at_utc=r.get("confirmed_at_utc"),
                expires_at_utc=r.get("expires_at_utc"),
                constituent_pivots=json.loads(r.get("constituent_pivots_json") or "[]"),
            )
            self.persisted_levels[sym][lvl.level_id] = lvl
            if lvl.status in (LevelStatus.SWEPT, LevelStatus.CONSUMED, LevelStatus.INVALIDATED, LevelStatus.EXPIRED):
                self.gold_engine.consumed_level_ids.add(lvl.level_id)

    def _discard_expired_persisted_setups(self, now_utc: int) -> None:
        active_states = ("WAITING_LIQUIDITY_SWEEP", "SWEEP_DETECTED", "WAITING_RECLAIM", "RECLAIM_CONFIRMED", "WAITING_CONFIRMATION", "CONFIRMATION_DETECTED", "WAITING_MSS", "MSS_CONFIRMED", "WAITING_RETEST", "RETEST_DETECTED", "WAITING_TRIGGER")
        rows = self.db.query_all(
            f"SELECT setup_id, state, stage_deadline_utc FROM setups WHERE state IN ({','.join('?' for _ in active_states)})",
            active_states,
        )
        with self.db.transaction(immediate=True) as conn:
            for r in rows:
                conn.execute(
                    "UPDATE setups SET state='SETUP_EXPIRED', reason='Setup expirado/descartado al reiniciar el motor para evitar entradas retroactivas', updated_utc=? WHERE setup_id=?",
                    (self.clock.iso_now(), r["setup_id"]),
                )

    def run_once(self, now_utc: int | None = None) -> dict[str, Any]:
        """Ejecuta un ciclo completo determinista del motor."""
        now_ts = int(now_utc if now_utc is not None else self.clock.now_utc())
        self._cycle_count += 1
        self._maybe_reload_config()

        # 1) Validar cuenta y terminal MT5
        acct = self.gw.validate_account(
            broker_substr=str(self.cfg["broker"]),
            require_demo=True,
            require_usd=True,
            require_hedge=True,
            require_trade_permissions=self._is_demo_orders_active(),
        )
        lock_reason = ""
        if not acct.ok:
            lock_reason = acct.reason
            self.db.log_audit("CRITICAL", "MT5_BLOCK", acct.reason, dedupe_key=acct.reason)
        elif self.expected_account_key and acct.account_key != self.expected_account_key:
            lock_reason = f"Cuenta cambiada de {self.expected_account_key} a {acct.account_key}; ejecución bloqueada"
            self.db.log_audit("CRITICAL", "ACCOUNT_CHANGED", lock_reason, dedupe_key=lock_reason)

        # Verificar lock operativo manual o de pausa
        state_row = self.db.query_one("SELECT pause_new_entries FROM engine_state WHERE id=1")
        pause_flag = bool(state_row["pause_new_entries"]) if state_row else False
        effective_paused = pause_flag or self.cfg["operational_mode"] == OperationalMode.PAUSED.value

        # 2) Refrescar calendario económico si corresponde
        refresh_sec = int(self.cfg["news"]["refresh_interval_minutes"]) * 60
        if now_ts - self.last_calendar_refresh_utc >= refresh_sec:
            self.calendar.refresh(now_ts)
            self.last_calendar_refresh_utc = now_ts
        news_block = self.calendar.evaluate_block(now_ts)

        # 3) Obtener snapshots de mercado si la terminal responde
        feeds: dict[str, SymbolFeedSnapshot] = {}
        quotes_map: dict[str, Any] = {}
        if acct.terminal_connected:
            for sym in ("XAUUSD", "NAS100"):
                snap = self.market_data.fetch_symbol_snapshot(sym, now_ts)
                feeds[sym] = snap
                if snap.quote is not None and snap.quote_fresh:
                    quotes_map[sym] = snap.quote

        # 4) Reconciliar posiciones y actualizar MFE/MAE (siempre incluso en PAUSED/MONITOR_ONLY)
        if acct.ok and not lock_reason:
            self.execution.reconcile_with_mt5(now_ts)
            if quotes_map:
                self.accounting.update_open_excursions(quotes_map, self.gw)

        # 5) Cierre semanal obligatorio independiente por símbolo
        today_ny_iso = datetime.fromtimestamp(now_ts, tz=UTC).astimezone(TZ_NY).date().isoformat()
        holiday_titles = self.calendar.get_holidays_for_date(today_ny_iso)
        weekly_statuses: dict[str, Any] = {}
        for sym in ("XAUUSD", "NAS100"):
            spec = feeds[sym].spec if sym in feeds else None
            wc = resolve_effective_weekly_close(self.cfg, sym, spec, now_ts, holiday_titles=holiday_titles)
            weekly_statuses[sym] = wc
            if wc.force_close_active and acct.ok and not lock_reason:
                open_sym = self.db.query_all("SELECT position_id FROM positions WHERE status='OPEN' AND symbol=?", (sym,))
                for op in open_sym:
                    pid = int(op["position_id"])
                    self.db.log_audit("WARN", "WEEKLY_CLOSE", f"Ejecutando cierre semanal obligatorio de {sym} pos={pid}: {wc.reason}", symbol=sym)
                    self.execution.close_position_verified(pid, CloseReason.WEEKLY_CLOSE, now_ts)

        # 6) Clasificar eventos discretos compartidos (evita recalcular estructura en ticks redundantes sin cambios)
        today_ny_dt = datetime.fromtimestamp(now_ts, tz=UTC).astimezone(TZ_NY).date()
        cal_holidays: set[date] = set()
        if holiday_titles:
            cal_holidays.add(today_ny_dt)

        bars_map = {sym: feeds[sym].bars for sym in feeds if feeds[sym].spec is not None}
        has_open_pos = bool(self.db.query_one("SELECT 1 FROM positions WHERE status='OPEN' LIMIT 1"))
        has_active_setups = any(
            s.state not in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.POSITION_CLOSED, SetupState.READY_TO_EXECUTE)
            for s in list(self.gold_engine.active_setups.values()) + list(self.orb_engine.active_setups.values())
        )
        _ev_list, _changed_syms, needs_eval = self.event_adapter.classify_cycle_events(
            now_ts=now_ts,
            bars_by_sym=bars_map,
            quotes_by_sym=quotes_map,
            has_open_positions=has_open_pos,
            has_active_setups=has_active_setups,
        )

        budget_snap = self.budget_mgr.get_budget_snapshot(now_ts)
        modality_live: dict[str, Any] = dict(self._last_modality_live) if (not needs_eval and self._last_modality_live and self._cycle_count > 1) else {}

        if (needs_eval or self._cycle_count == 1 or not modality_live) and "XAUUSD" in feeds and feeds["XAUUSD"].spec is not None:
            xau_feed = feeds["XAUUSD"]
            xau_m5 = xau_feed.bars.get("M5", [])
            xau_m1 = xau_feed.bars.get("M1", [])
            xau_h1 = xau_feed.bars.get("H1", [])
            xau_m15 = xau_feed.bars.get("M15", [])

            xau_m5_close = xau_m5[-1].close_time if xau_m5 else 0
            xau_h1_close = xau_h1[-1].close_time if xau_h1 else 0
            xau_m15_close = xau_m15[-1].close_time if xau_m15 else 0
            cache_key_x = (xau_m5_close, xau_m15_close)

            cached_x = self._cached_sessions_levels.get("XAUUSD")
            forming_ended_x = cached_x is not None and any(s.status == "FORMING" and now_ts >= s.end_utc for s in cached_x[1])
            ttl_expired_x = cached_x is not None and any(
                l.expires_at_utc is not None and now_ts >= l.expires_at_utc and l.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED)
                for l in cached_x[2]
            )
            if cached_x is None or cached_x[0] != cache_key_x or forming_ended_x or ttl_expired_x:
                xau_sessions, xau_levels = compute_sessions_and_liquidity(
                    "XAUUSD",
                    xau_m5,
                    now_ts,
                    xau_feed.spec.trade_tick_size,
                    int(self.cfg["strategy_liquidity"]["level_consolidate_ticks"]),
                    self.persisted_levels["XAUUSD"],
                    m15_bars=xau_m15,
                    calendar_holidays=cal_holidays,
                    cfg=self.cfg,
                )
                self._cached_sessions_levels["XAUUSD"] = (cache_key_x, xau_sessions, xau_levels)
                self._persist_sessions(xau_sessions)
                self._persist_levels("XAUUSD", xau_levels)
            else:
                _, xau_sessions, xau_levels = cached_x

            if xau_h1_close and self._last_persisted_bar.get(("XAUUSD", "H1")) != xau_h1_close:
                self._persist_pivots("XAUUSD", "H1", detect_pivots(xau_h1, 2, 2, now_ts)[-20:])
                self._last_persisted_bar[("XAUUSD", "H1")] = xau_h1_close
                h1_changed = True
            else:
                h1_changed = False

            if xau_m5_close and self._last_persisted_bar.get(("XAUUSD", "M5")) != xau_m5_close:
                self._persist_pivots("XAUUSD", "M5", detect_pivots(xau_m5, 2, 2, now_ts)[-30:])
                self._last_persisted_bar[("XAUUSD", "M5")] = xau_m5_close

            if xau_m15_close and self._last_persisted_bar.get(("XAUUSD", "M15")) != xau_m15_close:
                self._persist_pivots("XAUUSD", "M15", detect_pivots(xau_m15, 2, 2, now_ts)[-30:])
                m15_snap = classify_h1_structure(xau_m15, now_ts, 2, 2)
                self._persist_structure("XAUUSD", "M15", m15_snap)
                self._last_persisted_bar[("XAUUSD", "M15")] = xau_m15_close
                self._cached_m15_snap = m15_snap
            else:
                m15_snap = getattr(self, "_cached_m15_snap", None)

            xau_spread_px = (xau_feed.quote.ask - xau_feed.quote.bid) if xau_feed.quote is not None else 0.0
            shared_signals, trs, h1_snap = self.gold_engine.process_closed_bars(
                xau_m5,
                xau_m1,
                xau_h1,
                xau_levels,
                xau_feed.spec.trade_tick_size,
                now_ts,
                observed_spread_px=xau_spread_px,
            )
            if h1_changed:
                self._persist_structure("XAUUSD", "H1", h1_snap)
            if trs:
                self._persist_levels("XAUUSD", xau_levels)
                self._persist_gold_setups_and_transitions(trs)

            # Evaluar señales compartidas para V1 y V2 con prioridad alternada
            for sig in shared_signals:
                self._handle_gold_signal(
                    sig=sig,
                    xau_feed=xau_feed,
                    xau_levels=xau_levels,
                    acct=acct,
                    lock_reason=lock_reason,
                    effective_paused=effective_paused,
                    news_block=news_block,
                    wc_block=weekly_statuses["XAUUSD"].block_new_entries,
                    wc_reason=weekly_statuses["XAUUSD"].reason,
                    now_ts=now_ts,
                )

            if not self.clock.is_virtual or self._cycle_count % 60 == 0 or trs or shared_signals:
                modality_live.update(
                    self._build_gold_live_views(xau_feed, xau_levels, h1_snap, m15_snap, news_block, weekly_statuses["XAUUSD"], budget_snap, now_ts)
                )
        elif needs_eval or self._cycle_count == 1 or not modality_live:
            for mod_id in (ModalityId.GOLD_LIQUIDITY_TREND.value, ModalityId.GOLD_LIQUIDITY_FREE.value):
                modality_live[mod_id] = self._unavailable_live_view(mod_id, "XAUUSD", feeds.get("XAUUSD"))

        if (needs_eval or self._cycle_count == 1 or ModalityId.NASDAQ_OPENING_RANGE.value not in modality_live) and "NAS100" in feeds and feeds["NAS100"].spec is not None:
            nas_feed = feeds["NAS100"]
            nas_m5 = nas_feed.bars.get("M5", [])
            nas_m1 = nas_feed.bars.get("M1", [])
            nas_m15 = nas_feed.bars.get("M15", [])

            nas_m5_close = nas_m5[-1].close_time if nas_m5 else 0
            nas_m15_close = nas_m15[-1].close_time if nas_m15 else 0
            cache_key_n = (nas_m5_close, nas_m15_close)

            cached_n = self._cached_sessions_levels.get("NAS100")
            forming_ended_n = cached_n is not None and any(s.status == "FORMING" and now_ts >= s.end_utc for s in cached_n[1])
            if cached_n is None or cached_n[0] != cache_key_n or forming_ended_n:
                nas_sessions, nas_levels = compute_sessions_and_liquidity(
                    "NAS100",
                    nas_m5,
                    now_ts,
                    nas_feed.spec.trade_tick_size,
                    int(self.cfg["strategy_liquidity"]["level_consolidate_ticks"]),
                    self.persisted_levels["NAS100"],
                    m15_bars=nas_m15,
                    calendar_holidays=cal_holidays,
                    cfg=self.cfg,
                )
                self._cached_sessions_levels["NAS100"] = (cache_key_n, nas_sessions, nas_levels)
                self._persist_sessions(nas_sessions)
                self._persist_levels("NAS100", nas_levels)
            else:
                _, nas_sessions, nas_levels = cached_n

            if nas_m5_close and self._last_persisted_bar.get(("NAS100", "M5")) != nas_m5_close:
                self._persist_pivots("NAS100", "M5", detect_pivots(nas_m5, 2, 2, now_ts)[-30:])
                self._last_persisted_bar[("NAS100", "M5")] = nas_m5_close
            if nas_m15_close and self._last_persisted_bar.get(("NAS100", "M15")) != nas_m15_close:
                self._persist_pivots("NAS100", "M15", detect_pivots(nas_m15, 2, 2, now_ts)[-20:])
                self._last_persisted_bar[("NAS100", "M15")] = nas_m15_close

            nas_spread_px = (nas_feed.quote.ask - nas_feed.quote.bid) if nas_feed.quote is not None else 0.0
            or_state, orb_signals, orb_trs = self.orb_engine.process_closed_bars(
                nas_m5,
                nas_m1,
                nas_levels,
                nas_feed.spec.trade_tick_size,
                now_ts,
                holiday_titles,
                observed_spread_px=nas_spread_px,
            )
            or_sig = f"{or_state.or_id}:{or_state.status}:{or_state.bar_count}"
            if or_sig != self._last_or_status_persisted:
                self._persist_opening_range(or_state)
                self._last_or_status_persisted = or_sig
            if orb_trs:
                self._persist_orb_setups_and_transitions(orb_trs)

            for sig in orb_signals:
                self._handle_orb_signal(
                    sig=sig,
                    nas_feed=nas_feed,
                    nas_levels=nas_levels,
                    acct=acct,
                    lock_reason=lock_reason,
                    effective_paused=effective_paused,
                    news_block=news_block,
                    wc_block=weekly_statuses["NAS100"].block_new_entries,
                    wc_reason=weekly_statuses["NAS100"].reason,
                    now_ts=now_ts,
                )

            if not self.clock.is_virtual or self._cycle_count % 60 == 0 or orb_trs or orb_signals:
                modality_live[ModalityId.NASDAQ_OPENING_RANGE.value] = self._build_orb_live_view(
                    nas_feed, nas_levels, or_state, news_block, weekly_statuses["NAS100"], budget_snap, now_ts
                )
        if needs_eval or self._cycle_count == 1 or ModalityId.NASDAQ_OPENING_RANGE.value not in modality_live:
            if "NAS100" not in feeds or feeds["NAS100"].spec is None:
                modality_live[ModalityId.NASDAQ_OPENING_RANGE.value] = self._unavailable_live_view(
                    ModalityId.NASDAQ_OPENING_RANGE.value, "NAS100", feeds.get("NAS100")
                )
        if modality_live:
            self._last_modality_live = dict(modality_live)

        # 7) Actualizar engine_state en SQLite
        engine_status = "BLOQUEADO" if lock_reason else ("PAUSADO" if effective_paused else "ACTIVO")
        if self.persist_live_state and (not self.clock.is_virtual or self._cycle_count % 60 == 0 or modality_live):
            feed_health = {
                sym: {
                    "feed_ok": f.feed_ok,
                    "quote_fresh": f.quote_fresh,
                    "market_open": f.market_open,
                    "reason": f.reason,
                    "bid": f.quote.bid if f.quote else None,
                    "ask": f.quote.ask if f.quote else None,
                    "spread_ticks": f.spread_ticks,
                    "quote_time_utc": int(f.quote.time_utc) if f.quote else None,
                    "gaps": f.data_gaps,
                    "weekly_close": {
                        "block_new_entries": weekly_statuses[sym].block_new_entries,
                        "force_close_active": weekly_statuses[sym].force_close_active,
                        "reason": weekly_statuses[sym].reason,
                        "source": weekly_statuses[sym].source,
                    }
                    if sym in weekly_statuses
                    else {},
                }
                for sym, f in feeds.items()
            }

            with self.db.transaction(immediate=True) as conn:
                conn.execute(
                    """
                    UPDATE engine_state SET
                        status=?, operational_mode=?, account_key=?, account_mode=?, margin_mode=?,
                        equity=?, balance=?, free_margin=?, lock_reason=?,
                        feed_health_json=?, modality_states_json=?, heartbeat_utc=?
                    WHERE id=1
                    """,
                    (
                        engine_status,
                        self.cfg["operational_mode"],
                        acct.account_key,
                        "DEMO" if acct.trade_mode == 0 else f"NO_DEMO({acct.trade_mode})",
                        acct.margin_mode,
                        acct.equity,
                        acct.balance,
                        acct.margin_free,
                        lock_reason,
                        json.dumps(feed_health, ensure_ascii=False, default=str),
                        json.dumps(modality_live, ensure_ascii=False, default=str),
                        self.clock.iso_now(),
                    ),
                )

        if self.parity_recorder is not None:
            self.parity_recorder.record_cycle(now_ts, feeds, self.gold_engine, self.orb_engine, self.db)

        budget_snap = self.budget_mgr.get_budget_snapshot(now_ts)
        return {"status": engine_status, "account": acct.account_key, "budget": budget_snap}

    def _handle_gold_signal(
        self,
        sig: Any,
        xau_feed: SymbolFeedSnapshot,
        xau_levels: list[LiquidityLevel],
        acct: Any,
        lock_reason: str,
        effective_paused: bool,
        news_block: Any,
        wc_block: bool,
        wc_reason: str,
        now_ts: int,
    ) -> None:
        assert xau_feed.spec is not None
        candidates = [ModalityId.GOLD_LIQUIDITY_TREND, ModalityId.GOLD_LIQUIDITY_FREE]
        ordered = self.budget_mgr.order_gold_modalities_by_priority(candidates)

        for mod in ordered:
            mod_id = mod.value
            mod_cfg = self.cfg["modalities"][mod_id]
            if not mod_cfg["enabled"]:
                self._record_signal(sig.setup_id, mod_id, "XAUUSD", sig.direction.value, False, "Modalidad deshabilitada", False, sig.shared_key, None, sig.sl_price, None, None, None, sig.session_name, {})
                continue

            # Recalcular snapshot de presupuesto en cada iteración por si la primera tomó el último USD 25 disponible
            snap = self.budget_mgr.get_budget_snapshot(now_ts)
            h1_ok, h1_reason = check_h1_filter(mod, sig.direction, sig.h1_snapshot.bias)

            # Evaluar plan técnico/económico antes de registrar para saber si el ÚNICO rechazo fue H1
            plan = None
            block_reason = ""
            block_code = ""
            if lock_reason:
                block_reason = lock_reason
                block_code = RejectionCode.EXECUTION_ERROR.value
            elif not xau_feed.feed_ok or xau_feed.quote is None:
                block_reason = f"Feed no operable: {xau_feed.reason}"
                block_code = RejectionCode.MARKET_CLOSED.value if not xau_feed.market_open else RejectionCode.FEED_STALE.value
            elif wc_block:
                block_reason = wc_reason
                block_code = RejectionCode.MARKET_CLOSED.value
            elif news_block.blocked:
                block_reason = news_block.reason
                block_code = RejectionCode.NEWS_BLOCKED.value
            else:
                avail_ok, avail_usd, avail_msg = self.budget_mgr.max_available_for_new_trade(snap, mod_id, acct.equity)
                plan = evaluate_trade_plan(
                    gw=self.gw,
                    cfg=self.cfg,
                    spec=xau_feed.spec,
                    quote=xau_feed.quote,
                    direction=sig.direction,
                    sl_price_raw=sig.sl_price,
                    levels=xau_levels,
                    free_margin_usd=acct.margin_free,
                    risk_budget_for_trade_usd=avail_usd if avail_ok else float(self.cfg["risk"]["max_risk_per_trade_usd"]),
                    now_utc=now_ts,
                    sl_audit=getattr(sig, "sl_audit", None),
                )
                if not avail_ok:
                    block_reason = avail_msg
                    block_code = RejectionCode.RISK_BUDGET_EXHAUSTED.value
                elif not plan.approved:
                    block_reason = plan.reason
                    block_code = plan.rejection_code or RejectionCode.EXECUTION_ERROR.value

            if not h1_ok:
                rejected_only_h1 = (block_reason == "" and plan is not None and plan.approved)
                self._record_signal(
                    sig.setup_id,
                    mod_id,
                    "XAUUSD",
                    sig.direction.value,
                    False,
                    h1_reason,
                    rejected_only_h1,
                    sig.shared_key,
                    plan.entry_price if plan else None,
                    sig.sl_price,
                    plan.tp_price if plan else None,
                    plan.expected_rr if plan else None,
                    plan.reserved_risk_usd if plan else None,
                    sig.session_name,
                    {"h1_bias": sig.h1_snapshot.bias.value, "source_level_type": sig.source_level.level_type, "setup_type": getattr(sig, "setup_type", "")},
                    rejection_code=RejectionCode.H1_DIRECTION_REJECTED.value,
                    available_liquidity_rr=plan.available_liquidity_rr if plan else None,
                    tp_method=plan.tp_method if plan else "FIXED_4R",
                    setup_type=getattr(sig, "setup_type", ""),
                    intermediate_refs=getattr(plan, "intermediate_structural_refs", []) if plan else [],
                )
                self.db.log_audit("INFO", "SIGNAL_REJECTED_H1", h1_reason, modality=mod_id, symbol="XAUUSD")
                continue

            if block_reason or plan is None or not plan.approved:
                final_reason = block_reason or (plan.reason if plan else "Validación fallida")
                final_code = block_code or (plan.rejection_code if plan else RejectionCode.EXECUTION_ERROR.value)
                self._record_signal(
                    sig.setup_id,
                    mod_id,
                    "XAUUSD",
                    sig.direction.value,
                    False,
                    final_reason,
                    False,
                    sig.shared_key,
                    plan.entry_price if plan else None,
                    sig.sl_price,
                    plan.tp_price if plan else None,
                    plan.expected_rr if plan else None,
                    plan.reserved_risk_usd if plan else None,
                    sig.session_name,
                    {"h1_bias": sig.h1_snapshot.bias.value, "source_level_type": sig.source_level.level_type, "setup_type": getattr(sig, "setup_type", "")},
                    rejection_code=final_code,
                    available_liquidity_rr=plan.available_liquidity_rr if plan else None,
                    tp_method=plan.tp_method if plan else "FIXED_4R",
                    setup_type=getattr(sig, "setup_type", ""),
                    intermediate_refs=getattr(plan, "intermediate_structural_refs", []) if plan else [],
                )
                self.db.log_audit("INFO", "SIGNAL_REJECTED", final_reason, modality=mod_id, symbol="XAUUSD")
                continue

            # Señal técnicamente y económicamente APROBADA
            stype_val = str(getattr(sig, "setup_type", "LIQUIDITY_SWEEP"))
            self._record_signal(
                sig.setup_id,
                mod_id,
                "XAUUSD",
                sig.direction.value,
                True,
                f"Señal aprobada ({plan.reason})",
                False,
                sig.shared_key,
                plan.entry_price,
                plan.sl_price,
                plan.tp_price,
                plan.expected_rr,
                plan.reserved_risk_usd,
                sig.session_name,
                {
                    "h1_bias": sig.h1_snapshot.bias.value,
                    "source_level_type": sig.source_level.level_type,
                    "target_level_type": plan.target_level.level_type if plan.target_level else "",
                    "available_liquidity_rr": plan.available_liquidity_rr,
                    "setup_type": stype_val,
                    "wick_ratio": getattr(sig, "wick_ratio", None),
                },
                rejection_code="",
                available_liquidity_rr=plan.available_liquidity_rr,
                tp_method=plan.tp_method,
                setup_type=stype_val,
                intermediate_refs=getattr(plan, "intermediate_structural_refs", []),
            )

            if effective_paused:
                self.db.log_audit("INFO", "SIGNAL_PAUSED", f"Señal aprobada no ejecutada por modo PAUSADO ({mod_id})", modality=mod_id, symbol="XAUUSD")
                continue
            if not self._is_demo_orders_active():
                self.db.log_audit("INFO", "MONITOR_SIGNAL", f"[MONITOR_ONLY] Señal aprobada simulada sin envío a MT5: {plan.reason}", modality=mod_id, symbol="XAUUSD")
                continue

            # Doble verificación H1 previa a enviar para V1
            if mod == ModalityId.GOLD_LIQUIDITY_TREND:
                latest_h1 = classify_h1_structure(xau_feed.bars.get("H1", []), now_ts, 2, 2)
                ok_recheck, msg_recheck = check_h1_filter(mod, sig.direction, latest_h1.bias)
                if not ok_recheck:
                    self.db.log_audit("WARN", "H1_RECHECK_BLOCK", msg_recheck, modality=mod_id, symbol="XAUUSD")
                    continue

            ctx_snap = {
                "h1_bias": sig.h1_snapshot.bias.value,
                "m15_bias": self._cached_m15_snap.bias.value if getattr(self, "_cached_m15_snap", None) else "",
                "setup_type": stype_val,
                "wick_ratio": getattr(sig, "wick_ratio", None),
                "source_level_type": sig.source_level.level_type,
                "source_level_category": getattr(sig.source_level, "category", ""),
                "source_level_price": sig.source_level.price,
                "target_level_type": plan.target_level.level_type if plan.target_level else "",
                "target_level_price": plan.target_level.price if plan.target_level else None,
                "available_liquidity_rr": plan.available_liquidity_rr,
                "intermediate_refs": getattr(plan, "intermediate_structural_refs", []),
                "tp_method": plan.tp_method,
                "cross_kind": getattr(sig, "cross_kind", "NORMAL_CROSS"),
                "sweep_bar_time": sig.sweep_bar.open_time,
                "reclaim_bar_time": sig.reclaim_bar.open_time,
                "mss_level": sig.mss_level,
                "mss_bar_time": sig.mss_bar.open_time,
                "trigger_bar_time": sig.trigger_bar.open_time,
                "signal_time_msc": int(sig.trigger_bar.close_time) * 1000,
                "sl_audit": getattr(sig, "sl_audit", {}),
            }
            self.execution.execute_trade_plan(
                modality=mod_id,
                setup_id=sig.setup_id,
                plan=plan,
                spec=xau_feed.spec,
                session_name=sig.session_name,
                entry_reason=sig.human_reason,
                context_snapshot=ctx_snap,
                equity_usd=acct.equity,
                now_utc=now_ts,
            )

    def _handle_orb_signal(
        self,
        sig: Any,
        nas_feed: SymbolFeedSnapshot,
        nas_levels: list[LiquidityLevel],
        acct: Any,
        lock_reason: str,
        effective_paused: bool,
        news_block: Any,
        wc_block: bool,
        wc_reason: str,
        now_ts: int,
    ) -> None:
        assert nas_feed.spec is not None
        mod_id = ModalityId.NASDAQ_OPENING_RANGE.value
        if not self.cfg["modalities"][mod_id]["enabled"]:
            self._record_signal(sig.setup_id, mod_id, "NAS100", sig.direction.value, False, "Modalidad deshabilitada", False, sig.shared_key, None, sig.sl_price, None, None, None, sig.session_name, {})
            return

        snap = self.budget_mgr.get_budget_snapshot(now_ts)
        avail_ok, avail_usd, avail_msg = self.budget_mgr.max_available_for_new_trade(snap, mod_id, acct.equity)

        block_reason = ""
        block_code = ""
        plan = None
        if lock_reason:
            block_reason = lock_reason
            block_code = RejectionCode.EXECUTION_ERROR.value
        elif not nas_feed.feed_ok or nas_feed.quote is None:
            block_reason = f"Feed no operable: {nas_feed.reason}"
            block_code = RejectionCode.MARKET_CLOSED.value if not nas_feed.market_open else RejectionCode.FEED_STALE.value
        elif wc_block:
            block_reason = wc_reason
            block_code = RejectionCode.MARKET_CLOSED.value
        elif news_block.blocked:
            block_reason = news_block.reason
            block_code = RejectionCode.NEWS_BLOCKED.value
        else:
            plan = evaluate_trade_plan(
                gw=self.gw,
                cfg=self.cfg,
                spec=nas_feed.spec,
                quote=nas_feed.quote,
                direction=sig.direction,
                sl_price_raw=sig.sl_price,
                levels=nas_levels,
                free_margin_usd=acct.margin_free,
                risk_budget_for_trade_usd=avail_usd if avail_ok else float(self.cfg["risk"]["max_risk_per_trade_usd"]),
                now_utc=now_ts,
                sl_audit=getattr(sig, "sl_audit", None),
            )
            if not avail_ok:
                block_reason = avail_msg
                block_code = RejectionCode.RISK_BUDGET_EXHAUSTED.value
            elif not plan.approved:
                block_reason = plan.reason
                block_code = plan.rejection_code or RejectionCode.EXECUTION_ERROR.value

        if block_reason or plan is None or not plan.approved:
            final_reason = block_reason or (plan.reason if plan else "Validación ORB fallida")
            final_code = block_code or (plan.rejection_code if plan else RejectionCode.EXECUTION_ERROR.value)
            self._record_signal(
                sig.setup_id,
                mod_id,
                "NAS100",
                sig.direction.value,
                False,
                final_reason,
                False,
                sig.shared_key,
                plan.entry_price if plan else None,
                sig.sl_price,
                plan.tp_price if plan else None,
                plan.expected_rr if plan else None,
                plan.reserved_risk_usd if plan else None,
                sig.session_name,
                {"or_high": sig.or_high, "or_low": sig.or_low, "source_level_type": "ORB"},
                rejection_code=final_code,
                available_liquidity_rr=plan.available_liquidity_rr if plan else None,
                tp_method=plan.tp_method if plan else "FIXED_4R",
                setup_type="NASDAQ_OPENING_RANGE",
                intermediate_refs=getattr(plan, "intermediate_structural_refs", []) if plan else [],
            )
            self.db.log_audit("INFO", "SIGNAL_REJECTED", final_reason, modality=mod_id, symbol="NAS100")
            return

        self._record_signal(
            sig.setup_id,
            mod_id,
            "NAS100",
            sig.direction.value,
            True,
            f"Señal ORB aprobada ({plan.reason})",
            False,
            sig.shared_key,
            plan.entry_price,
            plan.sl_price,
            plan.tp_price,
            plan.expected_rr,
            plan.reserved_risk_usd,
            sig.session_name,
            {
                "or_high": sig.or_high,
                "or_low": sig.or_low,
                "source_level_type": plan.target_level.level_type if plan.target_level else "ORB",
                "available_liquidity_rr": plan.available_liquidity_rr,
            },
            rejection_code="",
            available_liquidity_rr=plan.available_liquidity_rr,
            tp_method=plan.tp_method,
            setup_type="NASDAQ_OPENING_RANGE",
            intermediate_refs=getattr(plan, "intermediate_structural_refs", []),
        )

        if effective_paused or not self._is_demo_orders_active():
            if not effective_paused:
                self.db.log_audit("INFO", "MONITOR_SIGNAL", f"[MONITOR_ONLY] Señal ORB simulada sin envío a MT5: {plan.reason}", modality=mod_id, symbol="NAS100")
            return

        ctx_snap = {
            "setup_type": "NASDAQ_OPENING_RANGE",
            "or_high": sig.or_high,
            "or_low": sig.or_low,
            "breakout_level": sig.breakout_level,
            "breakout_bar_time": sig.breakout_bar.open_time,
            "retest_extreme": sig.retest_extreme,
            "trigger_bar_time": sig.trigger_bar.open_time,
            "source_level_type": "ORB",
            "target_level_type": plan.target_level.level_type if plan.target_level else "",
            "target_level_price": plan.target_level.price if plan.target_level else None,
            "available_liquidity_rr": plan.available_liquidity_rr,
            "intermediate_refs": getattr(plan, "intermediate_structural_refs", []),
            "tp_method": plan.tp_method,
            "signal_time_msc": int(sig.trigger_bar.close_time) * 1000,
            "sl_audit": getattr(sig, "sl_audit", {}),
        }
        self.execution.execute_trade_plan(
            modality=mod_id,
            setup_id=sig.setup_id,
            plan=plan,
            spec=nas_feed.spec,
            session_name=sig.session_name,
            entry_reason=sig.human_reason,
            context_snapshot=ctx_snap,
            equity_usd=acct.equity,
            now_utc=now_ts,
        )

    def _record_signal(
        self,
        setup_id: str,
        modality: str,
        symbol: str,
        direction: str,
        accepted: bool,
        reason: str,
        rejected_only_h1: bool,
        shared_key: str,
        entry_est: float | None,
        sl_price: float | None,
        tp_price: float | None,
        expected_rr: float | None,
        risk_usd: float | None,
        session_name: str,
        payload: dict[str, Any],
        now_ts: int | None = None,
        rejection_code: str = "",
        available_liquidity_rr: float | None = None,
        tp_method: str = "FIXED_4R",
        setup_type: str = "",
        intermediate_refs: list[dict[str, Any]] | None = None,
    ) -> None:
        ts_val = datetime.fromtimestamp(now_ts, tz=UTC).isoformat() if now_ts is not None else self.clock.iso_now()
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO signals(
                    signal_id, ts_utc, setup_id, modality, symbol, direction, accepted,
                    decision_reason, rejected_only_by_h1, shared_key, entry_est, sl_price,
                    tp_price, expected_rr, risk_usd, session_name, payload_json,
                    rejection_code, setup_type, intermediate_refs_json, tp_method, available_liquidity_rr, engine_version
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"SIG-{uuid.uuid4().hex[:12]}",
                    ts_val,
                    setup_id,
                    modality,
                    symbol,
                    direction,
                    1 if accepted else 0,
                    reason,
                    1 if rejected_only_h1 else 0,
                    shared_key,
                    entry_est,
                    sl_price,
                    tp_price,
                    expected_rr,
                    risk_usd,
                    session_name,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    rejection_code,
                    setup_type or ("NASDAQ_OPENING_RANGE" if modality == ModalityId.NASDAQ_OPENING_RANGE.value else ""),
                    json.dumps(intermediate_refs or [], ensure_ascii=False, default=str),
                    tp_method,
                    available_liquidity_rr,
                    ENGINE_VERSION,
                ),
            )

    def _persist_sessions(self, sessions: list[Any]) -> None:
        with self.db.transaction(immediate=True) as conn:
            for s in sessions:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sessions(
                        session_id, symbol, session_name, operational_date, start_utc, end_utc,
                        high, low, status, bar_count, expected_bars, integrity_ok, updated_utc
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        s.session_id,
                        s.symbol,
                        s.session_name,
                        s.operational_date,
                        s.start_utc,
                        s.end_utc,
                        s.high,
                        s.low,
                        s.status,
                        s.bar_count,
                        s.expected_bars,
                        1 if s.integrity_ok else 0,
                        self.clock.iso_now(),
                    ),
                )

    def _persist_levels(self, symbol: str, levels: list[LiquidityLevel]) -> None:
        for lvl in levels:
            self.persisted_levels[symbol][lvl.level_id] = lvl
        with self.db.transaction(immediate=True) as conn:
            for lvl in levels:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO liquidity_levels(
                        level_id, symbol, level_type, direction_side, price, formed_at_utc,
                        available_from_utc, origin_session, operational_date, status,
                        reached_at_utc, swept_at_utc, consumed_at_utc, invalidated_at_utc, expired_at_utc,
                        invalidation_reason, category, zone_low, zone_high, confirmed_at_utc, expires_at_utc,
                        constituent_pivots_json, merged_labels_json, associated_setups_json
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lvl.level_id,
                        lvl.symbol,
                        lvl.level_type,
                        lvl.direction_side,
                        lvl.price,
                        lvl.formed_at_utc,
                        lvl.available_from_utc,
                        lvl.origin_session,
                        lvl.operational_date,
                        lvl.status.value,
                        lvl.reached_at_utc,
                        lvl.swept_at_utc,
                        lvl.consumed_at_utc,
                        lvl.invalidated_at_utc,
                        lvl.expired_at_utc,
                        lvl.invalidation_reason,
                        getattr(lvl, "category", "SESSION"),
                        lvl.effective_zone()[0],
                        lvl.effective_zone()[1],
                        getattr(lvl, "confirmed_at_utc", None) or lvl.formed_at_utc,
                        getattr(lvl, "expires_at_utc", None),
                        json.dumps(getattr(lvl, "constituent_pivots", []), ensure_ascii=False),
                        json.dumps(lvl.merged_labels or [lvl.level_type], ensure_ascii=False),
                        json.dumps(lvl.associated_setups, ensure_ascii=False),
                    ),
                )

    def _persist_pivots(self, symbol: str, tf: str, pivots: list[Any]) -> None:
        with self.db.transaction(immediate=True) as conn:
            for p in pivots:
                pid = f"{symbol}:{tf}:{p.kind}:{p.bar_open_time}"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pivots(
                        pivot_id, symbol, timeframe, kind, price, bar_open_time, bar_close_time, confirmed_at_utc
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, symbol, tf, p.kind, p.price, p.bar_open_time, p.bar_close_time, p.confirmed_at_utc),
                )

    def _persist_structure(self, symbol: str, tf: str, snap: Any) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO structure_context(ts_utc, symbol, timeframe, bias, sh_json, sl_json, reason)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.clock.iso_now(),
                    symbol,
                    tf,
                    snap.bias.value,
                    json.dumps([{"price": p.price, "time": p.bar_open_time} for p in snap.swing_highs]),
                    json.dumps([{"price": p.price, "time": p.bar_open_time} for p in snap.swing_lows]),
                    snap.reason,
                ),
            )

    def _persist_opening_range(self, or_state: Any) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO opening_ranges(
                    or_id, symbol, operational_date, start_utc, end_utc,
                    or_high, or_low, amplitude, status, integrity_ok, bar_count, missing_bars, notes, updated_utc
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    or_state.or_id,
                    or_state.symbol,
                    or_state.operational_date,
                    or_state.start_utc,
                    or_state.end_utc,
                    or_state.or_high,
                    or_state.or_low,
                    or_state.amplitude,
                    or_state.status,
                    1 if or_state.integrity_ok else 0,
                    or_state.bar_count,
                    or_state.missing_bars,
                    or_state.notes,
                    self.clock.iso_now(),
                ),
            )

    def _persist_gold_setups_and_transitions(self, transitions: list[Any]) -> None:
        with self.db.transaction(immediate=True) as conn:
            for s in self.gold_engine.active_setups.values():
                conn.execute(
                    """
                    INSERT OR REPLACE INTO setups(
                        setup_id, modality, symbol, engine_type, direction, state,
                        source_level_id, source_level_price, source_level_type,
                        sweep_bar_time, sweep_extreme, reclaim_bar_time, mss_level, mss_bar_time,
                        retest_bar_time, trigger_bar_time, sl_price, reason,
                        stage_deadline_utc, shared_key, created_utc, updated_utc,
                        rejection_code, setup_family, setup_type, wick_ratio, sl_justification_json, engine_version
                    ) VALUES(?, 'SHARED_GOLD_LIQUIDITY', ?, 'MOTOR_A_LIQUIDITY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        s.setup_id,
                        s.symbol,
                        s.direction.value,
                        s.state.value,
                        s.source_level.level_id,
                        s.source_level.price,
                        "/".join(s.source_level.merged_labels or [s.source_level.level_type]),
                        s.sweep_bar.open_time,
                        s.sweep_extreme,
                        s.reclaim_bar.open_time if s.reclaim_bar else None,
                        s.mss_level,
                        s.mss_bar.open_time if s.mss_bar else None,
                        s.retest_bar.open_time if s.retest_bar else None,
                        s.trigger_bar.open_time if s.trigger_bar else None,
                        s.sl_price,
                        s.human_status,
                        s.confirmation_deadline_utc or s.retest_deadline_utc or s.mss_deadline_bar_time or s.reclaim_deadline_bar_time,
                        s.shared_key,
                        s.created_utc,
                        s.updated_utc,
                        getattr(s, "rejection_code", ""),
                        getattr(s, "setup_type", "LIQUIDITY_SWEEP"),
                        getattr(s, "setup_type", "LIQUIDITY_SWEEP"),
                        getattr(s, "wick_ratio", None),
                        json.dumps(getattr(s, "sl_audit", {}) or {}, ensure_ascii=False, default=str),
                        ENGINE_VERSION,
                    ),
                )
            for t in transitions:
                conn.execute(
                    """
                    INSERT INTO setup_transitions(
                        ts_utc, symbol, modality, setup_id, from_state, to_state, reason, candles_json, prices_json, decision_data_json, rejection_code
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        t.ts_utc,
                        t.symbol,
                        t.modality,
                        t.setup_id,
                        t.from_state,
                        t.to_state,
                        t.reason,
                        json.dumps(t.candles),
                        json.dumps(t.prices),
                        json.dumps(t.decision_data),
                        getattr(t, "rejection_code", ""),
                    ),
                )

    def _persist_orb_setups_and_transitions(self, transitions: list[Any]) -> None:
        with self.db.transaction(immediate=True) as conn:
            for s in self.orb_engine.active_setups.values():
                conn.execute(
                    """
                    INSERT OR REPLACE INTO setups(
                        setup_id, modality, symbol, engine_type, direction, state,
                        source_level_price, source_level_type, mss_level, mss_bar_time,
                        trigger_bar_time, sl_price, reason, stage_deadline_utc,
                        shared_key, created_utc, updated_utc,
                        rejection_code, setup_family, setup_type, retest_start_time, structural_pivot_price, sl_justification_json, engine_version
                    ) VALUES(?, 'NASDAQ_OPENING_RANGE', ?, 'MOTOR_B_ORB', ?, ?, ?, 'OPENING_RANGE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NASDAQ_OPENING_RANGE', 'NASDAQ_OPENING_RANGE', ?, ?, ?, ?)
                    """,
                    (
                        s.setup_id,
                        s.symbol,
                        s.direction.value,
                        s.state.value,
                        s.breakout_level,
                        s.breakout_level,
                        s.breakout_bar.open_time,
                        s.trigger_bar.open_time if s.trigger_bar else None,
                        s.sl_price,
                        s.human_status,
                        s.retest_deadline_utc,
                        s.shared_key,
                        s.created_utc,
                        s.updated_utc,
                        getattr(s, "rejection_code", ""),
                        getattr(s, "retest_start_utc", None),
                        getattr(s, "structural_pivot_used", None),
                        json.dumps(getattr(s, "sl_audit", {}) or {}, ensure_ascii=False, default=str),
                        ENGINE_VERSION,
                    ),
                )
            for t in transitions:
                conn.execute(
                    """
                    INSERT INTO setup_transitions(
                        ts_utc, symbol, modality, setup_id, from_state, to_state, reason, candles_json, prices_json, decision_data_json, rejection_code
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        t.ts_utc,
                        t.symbol,
                        t.modality,
                        t.setup_id,
                        t.from_state,
                        t.to_state,
                        t.reason,
                        json.dumps(t.candles),
                        json.dumps(t.prices),
                        json.dumps(t.decision_data),
                        getattr(t, "rejection_code", ""),
                    ),
                )

    def _build_gold_live_views(
        self,
        feed: SymbolFeedSnapshot,
        levels: list[LiquidityLevel],
        h1_snap: Any,
        m15_snap: Any,
        news_block: Any,
        wc: Any,
        budget_snap: Any,
        now_ts: int,
    ) -> dict[str, Any]:
        active = [
            s
            for s in self.gold_engine.active_setups.values()
            if s.state not in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.POSITION_CLOSED)
        ]
        latest = active[-1] if active else None

        views: dict[str, Any] = {}
        for mod_id in (ModalityId.GOLD_LIQUIDITY_TREND.value, ModalityId.GOLD_LIQUIDITY_FREE.value):
            enabled = bool(self.cfg["modalities"][mod_id]["enabled"])
            if not enabled:
                state_str = SetupState.PAUSED.value
                narrative = "Modalidad deshabilitada desde configuración."
            elif news_block.blocked:
                state_str = SetupState.NEWS_BLOCKED.value
                narrative = news_block.reason
            elif wc.block_new_entries:
                state_str = SetupState.MARKET_CLOSED.value
                narrative = wc.reason
            elif latest is not None:
                state_str = latest.state.value
                narrative = latest.human_status
                if mod_id == ModalityId.GOLD_LIQUIDITY_TREND.value:
                    h1_ok, h1_msg = check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, latest.direction, h1_snap.bias)
                    if not h1_ok:
                        narrative = f"{latest.human_status} — Nota V1: {h1_msg}."
            else:
                state_str = SetupState.WAITING_LIQUIDITY_SWEEP.value
                if mod_id == ModalityId.GOLD_LIQUIDITY_TREND.value:
                    narrative = f"XAUUSD con estructura H1 {h1_snap.bias.value}. Vigilando liquidez diaria/sesión/M15/EQH-EQL para barrido o rechazo directo M1."
                else:
                    narrative = f"XAUUSD libre (H1 actual: {h1_snap.bias.value}). Vigilando liquidez diaria/sesión/M15/EQH-EQL para barrido o rechazo directo M1."

            views[mod_id] = {
                "modality": mod_id,
                "enabled": enabled,
                "symbol": "XAUUSD",
                "state": state_str,
                "h1_context": {"bias": h1_snap.bias.value, "reason": h1_snap.reason},
                "m15_context": {"bias": m15_snap.bias.value, "reason": m15_snap.reason} if m15_snap else None,
                "relevant_levels": [l.to_dict() for l in levels if l.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED)],
                "current_setup": {
                    "setup_id": latest.setup_id,
                    "setup_type": getattr(latest, "setup_type", "LIQUIDITY_SWEEP"),
                    "wick_ratio": getattr(latest, "wick_ratio", None),
                    "direction": latest.direction.value,
                    "swept_level": f"{'/'.join(latest.source_level.merged_labels or [latest.source_level.level_type])} ({latest.source_level.price})",
                    "level_category": getattr(latest.source_level, "category", "SESSION"),
                    "level_status": latest.source_level.status.value,
                    "sweep_extreme": latest.sweep_extreme,
                    "mss_level": latest.mss_level,
                    "sl_est": latest.sl_price,
                    "time_remaining_sec": max(0, (latest.confirmation_deadline_utc or latest.retest_deadline_utc or 0) - now_ts) if (latest.confirmation_deadline_utc or latest.retest_deadline_utc) else None,
                }
                if latest
                else None,
                "narrative": narrative,
                "budget_remaining_usd": budget_snap.budget_remaining_usd,
            }
        return views

    def _build_orb_live_view(
        self,
        feed: SymbolFeedSnapshot,
        levels: list[LiquidityLevel],
        or_state: Any,
        news_block: Any,
        wc: Any,
        budget_snap: Any,
        now_ts: int,
    ) -> dict[str, Any]:
        mod_id = ModalityId.NASDAQ_OPENING_RANGE.value
        enabled = bool(self.cfg["modalities"][mod_id]["enabled"])
        active = [
            s
            for s in self.orb_engine.active_setups.values()
            if s.operational_date == or_state.operational_date
            and s.state not in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.POSITION_CLOSED)
        ]
        latest = active[-1] if active else None

        if not enabled:
            state_str = SetupState.PAUSED.value
            narrative = "Modalidad deshabilitada desde configuración."
        elif news_block.blocked:
            state_str = SetupState.NEWS_BLOCKED.value
            narrative = news_block.reason
        elif wc.block_new_entries:
            state_str = SetupState.MARKET_CLOSED.value
            narrative = wc.reason
        elif latest is not None:
            state_str = latest.state.value
            narrative = latest.human_status
        else:
            state_str = SetupState.SCANNING.value if or_state.status == "COMPLETE" else SetupState.INITIALIZING.value
            narrative = or_state.notes

        return {
            "modality": mod_id,
            "enabled": enabled,
            "symbol": "NAS100",
            "state": state_str,
            "opening_range": {
                "date": or_state.operational_date,
                "status": or_state.status,
                "or_high": or_state.or_high,
                "or_low": or_state.or_low,
                "amplitude": or_state.amplitude,
                "integrity_ok": or_state.integrity_ok,
                "bar_count": or_state.bar_count,
            },
            "relevant_levels": [l.to_dict() for l in levels if l.status == LevelStatus.AVAILABLE],
            "current_setup": {
                "setup_id": latest.setup_id,
                "direction": latest.direction.value,
                "breakout_level": latest.breakout_level,
                "retest_extreme": latest.retest_extreme,
                "sl_est": latest.sl_price,
                "time_remaining_sec": max(0, latest.retest_deadline_utc - now_ts) if latest.retest_deadline_utc else None,
            }
            if latest
            else None,
            "narrative": narrative,
            "budget_remaining_usd": budget_snap.budget_remaining_usd,
        }

    def _unavailable_live_view(self, mod_id: str, symbol: str, feed: SymbolFeedSnapshot | None) -> dict[str, Any]:
        return {
            "modality": mod_id,
            "enabled": bool(self.cfg["modalities"][mod_id]["enabled"]),
            "symbol": symbol,
            "state": SetupState.DATA_UNAVAILABLE.value,
            "narrative": feed.reason if feed else "Datos de mercado no disponibles o terminal MT5 desconectado.",
            "relevant_levels": [],
            "current_setup": None,
        }

    def run_forever(self) -> None:
        self._running = True
        poll = float(self.cfg["execution"]["poll_interval_seconds"])
        try:
            while self._running:
                try:
                    self.run_once()
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    self.db.log_audit("ERROR", "ENGINE_LOOP", f"Error en ciclo del motor: {exc}", dedupe_key=str(exc))
                time.sleep(poll)
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._running = False
        try:
            with self.db.transaction(immediate=True) as conn:
                conn.execute("UPDATE engine_state SET status='DETENIDO', heartbeat_utc=? WHERE id=1", (self.clock.iso_now(),))
        except Exception:
            pass
        self.db.close()
        self.gw.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="Motor autónomo NanoLiquidity V1.0")
    parser.add_argument("--config", default=str(ROOT_DIR / "config.json"), help="Ruta a config.json")
    parser.add_argument(
        "--enable-demo-orders",
        action="store_true",
        help="Autorización explícita del propietario para operar en cuenta DEMO Pepperstone.",
    )
    args = parser.parse_args()

    lock = SingleInstanceLock(ROOT_DIR / "data" / "engine.lock")
    lock.acquire()
    engine = NanoLiquidityEngine(args.config, demo_orders_authorized=args.enable_demo_orders)

    def handle_sig(_signum: int, _frame: Any) -> None:
        engine._running = False

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    try:
        engine.startup()
        engine.run_forever()
    finally:
        engine.shutdown()
        lock.release()


if __name__ == "__main__":
    main()
