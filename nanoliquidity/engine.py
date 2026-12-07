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
from .models import CloseReason, ENGINE_VERSION, LevelStatus, ModalityId, OperationalMode, RejectionCode, SMC_MODALITIES, SetupState, Side, ZoneStatus
from .mt5_gateway import MT5Gateway, RealMT5Gateway
from .parity import RuntimeEventAdapter
from .risk import RiskBudgetManager, evaluate_smc_trade_plan, evaluate_trade_plan
from .strategy_liquidity import LiquidityHunterEngine, check_h1_filter
from .strategy_orb import NasdaqORBEngine
from .strategy_smc import SMCStrategyEngine, check_smc_trading_window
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
        self.smc_engine = SMCStrategyEngine(self.cfg, clock=self.clock)

        self.expected_account_key: str | None = None
        self.last_calendar_refresh_utc: int = 0
        self.last_config_mtime: float = self.cfg_path.stat().st_mtime if self.cfg_path.exists() else 0.0
        self.persisted_levels: dict[str, dict[str, LiquidityLevel]] = {"XAUUSD": {}, "NAS100": {}}
        self._cached_sessions_levels: dict[str, tuple[tuple[int, int], list[Any], list[LiquidityLevel]]] = {}
        self._mixed_smc_levels: dict[str, dict[str, LiquidityLevel]] = {"XAUUSD": {}, "NAS100": {}}
        self._mixed_smc_cache: dict[str, tuple[tuple[int, ...], list[Any], list[LiquidityLevel]]] = {}
        self._last_persisted_bar: dict[tuple[str, str], int] = {}
        self._last_or_status_persisted: str = ""
        self._last_modality_live: dict[str, Any] = {}
        self.event_adapter = RuntimeEventAdapter()
        self._cycle_count: int = 0
        self._running = False
        self._watches_cache_seq: int = -1
        self._watches_cache: list[dict[str, Any]] = []
        self._persisted_zone_sig: dict[str, tuple[Any, ...]] = {}
        self._persisted_setup_sig: dict[str, tuple[Any, ...]] = {}
        self._persisted_smc_events: set[str] = set()
        self.perf_stats: dict[str, int] = {"smc_engine_ns": 0, "pending_orders_ns": 0, "persist_smc_ns": 0}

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
            self.smc_engine.cfg = new_cfg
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
        active_states = ("WAITING_LIQUIDITY_SWEEP", "SWEEP_DETECTED", "WAITING_RECLAIM", "RECLAIM_CONFIRMED", "WAITING_CONFIRMATION", "CONFIRMATION_DETECTED", "WAITING_MSS", "MSS_CONFIRMED", "WAITING_DISPLACEMENT", "WAITING_FVG", "FVG_OB_READY", "PENDING_LIMIT_EMITTED", "WAITING_RETEST", "RETEST_DETECTED", "WAITING_TRIGGER")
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
        today_ny_dt = datetime.fromtimestamp(now_ts, tz=UTC).astimezone(TZ_NY).date()
        today_ny_iso = today_ny_dt.isoformat()
        holiday_titles = self.calendar.get_holidays_for_date(today_ny_iso)
        cal_holidays: set[date] = set()
        if holiday_titles:
            cal_holidays.add(today_ny_dt)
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

        # Cancelación temprana de órdenes limit SMC vivas en eventos de noticias/cierre/fin de ventana incluso si falla el feed
        active_watches = self.get_active_limit_watches()
        has_active_limits = bool(active_watches)
        if acct.ok and not lock_reason and has_active_limits:
            t_pend0 = time.perf_counter_ns()
            for sym_w in ("XAUUSD", "NAS100"):
                wc_w = weekly_statuses.get(sym_w)
                if wc_w is not None and (news_block.blocked or wc_w.block_new_entries or not check_smc_trading_window(sym_w, now_ts, self.cfg, calendar_holidays=cal_holidays)[0]):
                    f_w = feeds.get(sym_w)
                    self._cancel_stale_smc_orders(
                        symbol=sym_w,
                        levels=self._smc_boundary_levels(sym_w),
                        feed=f_w,
                        news_block=news_block,
                        wc=wc_w,
                        cal_holidays=cal_holidays,
                        now_ts=now_ts,
                    )
            self.perf_stats["pending_orders_ns"] += time.perf_counter_ns() - t_pend0

        # 6) Clasificar eventos discretos compartidos (evita recalcular estructura en ticks redundantes sin cambios)

        bars_map = {sym: feeds[sym].bars for sym in feeds if feeds[sym].spec is not None}
        has_open_pos = bool(self.db.query_one("SELECT 1 FROM positions WHERE status='OPEN' LIMIT 1")) or has_active_limits
        has_active_setups = any(
            s.state not in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.POSITION_CLOSED, SetupState.READY_TO_EXECUTE)
            for s in list(self.gold_engine.active_setups.values()) + list(self.orb_engine.active_setups.values()) + list(self.smc_engine.active_setups.values())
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
            xau_h4 = xau_feed.bars.get("H4", [])
            xau_m15_close = xau_m15[-1].close_time if xau_m15 else 0
            cache_key_x = (xau_m5_close, xau_m15_close, xau_h1_close)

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
                    h1_bars=xau_h1,
                    h4_bars=xau_h4,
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
            gold_legacy_enabled = (
                bool(self.cfg["modalities"][ModalityId.GOLD_LIQUIDITY_TREND.value]["enabled"])
                or bool(self.cfg["modalities"][ModalityId.GOLD_LIQUIDITY_FREE.value]["enabled"])
            )
            if gold_legacy_enabled:
                shared_signals, trs, h1_snap = self.gold_engine.process_closed_bars(
                    xau_m5,
                    xau_m1,
                    xau_h1,
                    xau_levels,
                    xau_feed.spec.trade_tick_size,
                    now_ts,
                    observed_spread_px=xau_spread_px,
                )
            else:
                shared_signals, trs = [], []
                h1_snap = classify_h1_structure(xau_h1, now_ts, 2, 2)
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

            # SMC V1.3 sobre XAUUSD (Reversal + Continuation) usando la misma infraestructura
            if any(m in self.cfg["modalities"] for m in (ModalityId.XAUUSD_SMC_REVERSAL.value, ModalityId.XAUUSD_SMC_CONTINUATION.value)):
                smc_x_views = self._run_smc_for_symbol(
                    symbol="XAUUSD",
                    feed=xau_feed,
                    levels=xau_levels,
                    acct=acct,
                    lock_reason=lock_reason,
                    effective_paused=effective_paused,
                    news_block=news_block,
                    wc=weekly_statuses["XAUUSD"],
                    cal_holidays=cal_holidays,
                    budget_snap=budget_snap,
                    now_ts=now_ts,
                )
                modality_live.update(smc_x_views)
        elif needs_eval or self._cycle_count == 1 or not modality_live:
            for mod_id in (ModalityId.GOLD_LIQUIDITY_TREND.value, ModalityId.GOLD_LIQUIDITY_FREE.value, ModalityId.XAUUSD_SMC_REVERSAL.value, ModalityId.XAUUSD_SMC_CONTINUATION.value):
                if mod_id in self.cfg["modalities"]:
                    modality_live[mod_id] = self._unavailable_live_view(mod_id, "XAUUSD", feeds.get("XAUUSD"))

        if (needs_eval or self._cycle_count == 1 or ModalityId.NASDAQ_OPENING_RANGE.value not in modality_live) and "NAS100" in feeds and feeds["NAS100"].spec is not None:
            nas_feed = feeds["NAS100"]
            nas_m5 = nas_feed.bars.get("M5", [])
            nas_m1 = nas_feed.bars.get("M1", [])
            nas_m15 = nas_feed.bars.get("M15", [])
            nas_h1 = nas_feed.bars.get("H1", [])
            nas_h4 = nas_feed.bars.get("H4", [])

            nas_m5_close = nas_m5[-1].close_time if nas_m5 else 0
            nas_m15_close = nas_m15[-1].close_time if nas_m15 else 0
            nas_h1_close = nas_h1[-1].close_time if nas_h1 else 0
            cache_key_n = (nas_m5_close, nas_m15_close, nas_h1_close)

            cached_n = self._cached_sessions_levels.get("NAS100")
            forming_ended_n = cached_n is not None and any(s.status == "FORMING" and now_ts >= s.end_utc for s in cached_n[1])
            ttl_expired_n = cached_n is not None and any(
                l.expires_at_utc is not None and now_ts >= l.expires_at_utc and l.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED)
                for l in cached_n[2]
            )
            if cached_n is None or cached_n[0] != cache_key_n or forming_ended_n or ttl_expired_n:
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
                    h1_bars=nas_h1,
                    h4_bars=nas_h4,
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

            orb_mod = ModalityId.NASDAQ_OPENING_RANGE.value
            if self.cfg["modalities"][orb_mod]["enabled"]:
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
            else:
                modality_live[orb_mod] = {
                    "modality": orb_mod, "enabled": False, "symbol": "NAS100",
                    "state": SetupState.PAUSED.value,
                    "narrative": "Modalidad deshabilitada desde configuración.",
                    "relevant_levels": [], "current_setup": None,
                }
            if any(m in self.cfg["modalities"] for m in (ModalityId.NAS100_SMC_REVERSAL.value, ModalityId.NAS100_SMC_CONTINUATION.value)):
                modality_live.update(
                    self._run_smc_for_symbol(
                        symbol="NAS100",
                        feed=nas_feed,
                        levels=nas_levels,
                        acct=acct,
                        lock_reason=lock_reason,
                        effective_paused=effective_paused,
                        news_block=news_block,
                        wc=weekly_statuses["NAS100"],
                        cal_holidays=cal_holidays,
                        budget_snap=budget_snap,
                        now_ts=now_ts,
                    )
                )
        if needs_eval or self._cycle_count == 1 or ModalityId.NASDAQ_OPENING_RANGE.value not in modality_live:
            if "NAS100" not in feeds or feeds["NAS100"].spec is None:
                for mod_id in (ModalityId.NASDAQ_OPENING_RANGE.value, ModalityId.NAS100_SMC_REVERSAL.value, ModalityId.NAS100_SMC_CONTINUATION.value):
                    if mod_id in self.cfg["modalities"]:
                        modality_live[mod_id] = self._unavailable_live_view(mod_id, "NAS100", feeds.get("NAS100"))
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
                        invalidation_reason, category, liquidity_scope, zone_low, zone_high, confirmed_at_utc, expires_at_utc,
                        constituent_pivots_json, merged_labels_json, associated_setups_json
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        getattr(lvl, "liquidity_scope", "EXTERNAL"),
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

    def _legacy_enabled_for_symbol(self, symbol: str) -> bool:
        mods = self.cfg["modalities"]
        ids = (ModalityId.GOLD_LIQUIDITY_TREND.value, ModalityId.GOLD_LIQUIDITY_FREE.value) if symbol == "XAUUSD" else (ModalityId.NASDAQ_OPENING_RANGE.value,)
        return any(bool(mods.get(mid, {}).get("enabled", False)) for mid in ids)

    def _smc_boundary_levels(self, symbol: str) -> list[LiquidityLevel]:
        inventory = self._mixed_smc_levels if self._legacy_enabled_for_symbol(symbol) else self.persisted_levels
        return list(inventory.get(symbol, {}).values())

    def _isolated_smc_levels(self, symbol: str, feed: SymbolFeedSnapshot, now_ts: int, cal_holidays: Any) -> list[LiquidityLevel]:
        """Rebuild from market data, never from objects mutated by legacy scanners."""
        assert feed.spec is not None
        bars = feed.bars
        key = tuple(bars[tf][-1].close_time if bars.get(tf) else 0 for tf in ("M5", "M15", "H1", "H4"))
        cached = self._mixed_smc_cache.get(symbol)
        if cached is not None and cached[0] == key and not any(
            ss.status == "FORMING" and now_ts >= ss.end_utc for ss in cached[1]
        ) and not any(
            lv.expires_at_utc is not None and now_ts >= lv.expires_at_utc
            and lv.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED, LevelStatus.SWEPT)
            for lv in cached[2]
        ):
            return cached[2]
        sessions, levels = compute_sessions_and_liquidity(
            symbol, bars.get("M5", []), now_ts, feed.spec.trade_tick_size,
            int(self.cfg["strategy_liquidity"]["level_consolidate_ticks"]),
            self._mixed_smc_levels[symbol],
            m15_bars=bars.get("M15", []), calendar_holidays=cal_holidays,
            cfg=self.cfg, h1_bars=bars.get("H1", []), h4_bars=bars.get("H4", []),
        )
        self._mixed_smc_levels[symbol].update({lv.level_id: lv for lv in levels})
        self._mixed_smc_cache[symbol] = (key, sessions, levels)
        return levels

    def _run_smc_for_symbol(
        self,
        *,
        symbol: str,
        feed: SymbolFeedSnapshot,
        levels: list[LiquidityLevel],
        acct: Any,
        lock_reason: str,
        effective_paused: bool,
        news_block: Any,
        wc: Any,
        cal_holidays: Any,
        budget_snap: Any,
        now_ts: int,
    ) -> dict[str, Any]:
        assert feed.spec is not None
        mods_cfg = self.cfg.get("modalities") or {}
        if symbol == "XAUUSD":
            smc_sym_enabled = bool((mods_cfg.get(ModalityId.XAUUSD_SMC_REVERSAL.value) or {}).get("enabled", False) or (mods_cfg.get(ModalityId.XAUUSD_SMC_CONTINUATION.value) or {}).get("enabled", False))
        else:
            smc_sym_enabled = bool((mods_cfg.get(ModalityId.NAS100_SMC_REVERSAL.value) or {}).get("enabled", False) or (mods_cfg.get(ModalityId.NAS100_SMC_CONTINUATION.value) or {}).get("enabled", False))
        if not smc_sym_enabled and not any(w["symbol"] == symbol for w in self.get_active_limit_watches()):
            return {}
        mixed = self._legacy_enabled_for_symbol(symbol)
        if mixed:
            levels = self._isolated_smc_levels(symbol, feed, now_ts, cal_holidays)
        # The canonical table is SMC's inventory for SMC-only runs. In mixed
        # runs keep legacy persistence untouched; SMC uses its own inventory.
        prior_status = {lv.level_id: (lv.status, lv.reached_at_utc, lv.swept_at_utc, lv.consumed_at_utc, lv.expired_at_utc) for lv in levels} if not mixed else {}
        spread_px = (feed.quote.ask - feed.quote.bid) if feed.quote is not None else 0.0
        t_smc0 = time.perf_counter_ns()
        smc_sigs, smc_trs, smc_info = self.smc_engine.process_closed_bars(
            symbol=symbol,
            m1_bars=feed.bars.get("M1", []),
            m5_bars=feed.bars.get("M5", []),
            m15_bars=feed.bars.get("M15", []),
            h1_bars=feed.bars.get("H1", []),
            h4_bars=feed.bars.get("H4", []),
            levels=levels,
            tick_size=feed.spec.trade_tick_size,
            now_utc=now_ts,
            observed_spread_px=spread_px,
            calendar_holidays=cal_holidays,
        )
        self.perf_stats["smc_engine_ns"] += time.perf_counter_ns() - t_smc0
        if not mixed:
            changed = [lv for lv in levels if prior_status.get(lv.level_id) != (lv.status, lv.reached_at_utc, lv.swept_at_utc, lv.consumed_at_utc, lv.expired_at_utc)]
            if changed:
                self._persist_levels(symbol, changed)

        # Cancelación causal de órdenes limit SMC vivas si cambia el entorno (noticias, cierre, ventana, invalidación o consumo de liquidez objetivo)
        t_pend0 = time.perf_counter_ns()
        self._cancel_stale_smc_orders(symbol=symbol, levels=levels, feed=feed, news_block=news_block, wc=wc, cal_holidays=cal_holidays, now_ts=now_ts)
        self.perf_stats["pending_orders_ns"] += time.perf_counter_ns() - t_pend0

        if smc_trs or smc_sigs or (self._cycle_count % 12 == 0):
            self._persist_smc_data(symbol, smc_trs, smc_info, now_ts)

        for sig in smc_sigs:
            self._handle_smc_signal(
                sig=sig,
                feed=feed,
                levels=levels,
                acct=acct,
                lock_reason=lock_reason,
                effective_paused=effective_paused,
                news_block=news_block,
                wc_block=wc.block_new_entries,
                wc_reason=wc.reason,
                now_ts=now_ts,
            )

        if not self.clock.is_virtual or self._cycle_count % 60 == 0 or smc_trs or smc_sigs:
            return self._build_smc_live_views(symbol, feed, levels, smc_info, news_block, wc, budget_snap, now_ts)
        return {}

    def process_boundary_limit_cancellations(self, now_ts: int) -> None:
        """Evalúa cancelaciones de órdenes limit pendientes exactamente en un borde horario/noticias sin anticipar ticks futuros."""
        watches = self.get_active_limit_watches()
        if not watches:
            return
        t_pend0 = time.perf_counter_ns()
        try:
            refresh_sec = int(self.cfg["news"]["refresh_interval_minutes"]) * 60
            if now_ts - self.last_calendar_refresh_utc >= refresh_sec:
                self.calendar.refresh(now_ts)
                self.last_calendar_refresh_utc = now_ts
            news_block = self.calendar.evaluate_block(now_ts)
            today_ny_dt = datetime.fromtimestamp(now_ts, tz=UTC).astimezone(TZ_NY).date()
            holiday_titles = self.calendar.get_holidays_for_date(today_ny_dt.isoformat())
            cal_holidays: set[date] = {today_ny_dt} if holiday_titles else set()
            active_syms = {str(w["symbol"]) for w in watches}
            for sym_w in ("XAUUSD", "NAS100"):
                if sym_w not in active_syms:
                    continue
                spec_w = self.gw.ensure_symbol(sym_w)
                wc_w = resolve_effective_weekly_close(self.cfg, sym_w, spec_w, now_ts, holiday_titles=holiday_titles)
                win_ok, _ = check_smc_trading_window(sym_w, now_ts, self.cfg, calendar_holidays=cal_holidays)
                if news_block.blocked or wc_w.block_new_entries or not win_ok:
                    self._cancel_stale_smc_orders(
                        symbol=sym_w,
                        levels=self._smc_boundary_levels(sym_w),
                        feed=None,
                        news_block=news_block,
                        wc=wc_w,
                        cal_holidays=cal_holidays,
                        now_ts=now_ts,
                    )
        finally:
            self.perf_stats["pending_orders_ns"] += time.perf_counter_ns() - t_pend0

    def get_active_limit_watches(self) -> list[dict[str, Any]]:
        """Retorna umbrales numéricos (limit/SL/TP) de órdenes LIMIT activas para despertar al planificador cronológico."""
        t_pend0 = time.perf_counter_ns()
        try:
            tx_seq = getattr(self.db, "tx_seq", -1)
            if tx_seq >= 0 and tx_seq == self._watches_cache_seq:
                return list(self._watches_cache)
            rows = self.db.query_all("SELECT symbol, direction, requested_price, sl_price, tp_price, context_snapshot_json FROM orders WHERE order_kind='LIMIT' AND state='PLACED'")
            out: list[dict[str, Any]] = []
            for r in rows:
                ctx = {}
                try:
                    ctx = json.loads(r.get("context_snapshot_json") or "{}")
                except Exception:
                    ctx = {}
                emitted_s = int(ctx.get("limit_emitted_utc") or 0)
                out.append(
                    {
                        "symbol": str(r["symbol"]),
                        "direction": str(r["direction"]),
                        "limit": float(r["requested_price"]),
                        "sl": float(r["sl_price"] or 0.0),
                        "tp": float(r["tp_price"] or 0.0),
                        "after_ms": emitted_s * 1000 if emitted_s > 0 else 0,
                    }
                )
            if tx_seq >= 0:
                self._watches_cache = list(out)
                self._watches_cache_seq = tx_seq
            return out
        finally:
            self.perf_stats["pending_orders_ns"] += time.perf_counter_ns() - t_pend0

    def _cancel_stale_smc_orders(
        self,
        *,
        symbol: str,
        levels: list[LiquidityLevel],
        feed: SymbolFeedSnapshot | None,
        news_block: Any,
        wc: Any,
        now_ts: int,
        cal_holidays: set[date] | None = None,
    ) -> None:
        placed = self.db.query_all(
            "SELECT * FROM orders WHERE symbol=? AND order_kind='LIMIT' AND state='PLACED'",
            (symbol,),
        )
        if not placed:
            return
        lvl_map = {lv.level_id: lv for lv in levels}
        z_map = self.smc_engine.zones_by_sym.get(symbol, {})
        win_ok, win_reason = check_smc_trading_window(symbol, now_ts, self.cfg, calendar_holidays=cal_holidays)
        for row in placed:
            tk = int(row["order_ticket"])
            reason = ""
            if news_block.blocked:
                reason = f"Cancelada por noticia de alto impacto: {news_block.reason}"
            elif wc.block_new_entries:
                reason = f"Cancelada por cierre de mercado/semanal: {wc.reason}"
            elif not win_ok:
                reason = f"Cancelada por fin de ventana operativa SMC: {win_reason}"
            else:
                ctx = json.loads(row.get("context_snapshot_json") or "{}")
                t_lid = str(ctx.get("target_liquidity_id") or "")
                t_lv = lvl_map.get(t_lid)
                if t_lv is not None and t_lv.status in (LevelStatus.CONSUMED, LevelStatus.INVALIDATED, LevelStatus.EXPIRED):
                    reason = f"Liquidez objetivo {t_lv.level_type} consumida/invalidada antes del retroceso"
                elif not reason:
                    fvg_id = str(ctx.get("fvg_id") or "")
                    z = z_map.get(fvg_id)
                    if z is not None and z.status in (ZoneStatus.INVALIDATED, ZoneStatus.EXPIRED):
                        reason = f"Zona FVG {z.status.value}: {z.invalidation_reason or 'caducada'}"
                if not reason and feed is not None and feed.quote is not None:
                    sl_p = float(row["sl_price"])
                    tp_p = float(row["tp_price"])
                    is_buy = str(row["direction"]) == "BUY"
                    if sl_p > 0 and ((is_buy and feed.quote.bid <= sl_p + 1e-12) or ((not is_buy) and feed.quote.ask >= sl_p - 1e-12)):
                        reason = "Invalidación de extremo estructural SL antes del fill de la orden limit"
                    elif tp_p > 0 and ((is_buy and feed.quote.bid >= tp_p - 1e-12) or ((not is_buy) and feed.quote.ask <= tp_p + 1e-12)):
                        reason = "Objetivo estructural TP alcanzado sin retroceso previo a la orden limit"
            if reason:
                self.execution.cancel_pending_limit_order(tk, reason, now_ts, is_expired=False)

    def _persist_smc_data(
        self,
        symbol: str,
        transitions: list[Any],
        smc_info: dict[str, Any],
        now_ts: int,
    ) -> None:
        t_ps0 = time.perf_counter_ns()
        try:
            z_map = self.smc_engine.zones_by_sym.get(symbol, {})
            zones_dirty: list[tuple[Any, tuple[Any, ...]]] = []
            for z in z_map.values():
                sig = (
                    z.status.value,
                    z.first_touch_utc,
                    z.mitigated_at_utc,
                    z.invalidated_at_utc,
                    z.expired_at_utc,
                    z.invalidation_reason,
                )
                if self._persisted_zone_sig.get(z.zone_id) != sig:
                    zones_dirty.append((z, sig))

            events_dirty: list[Any] = []
            for tf_k in ("H4_ctx", "H1_ctx", "M15_ctx", "M5_ctx"):
                ctx = smc_info.get(tf_k.lower())
                if ctx is None:
                    continue
                for ev in ctx.events[-15:]:
                    if ev.event_id not in self._persisted_smc_events:
                        events_dirty.append(ev)

            setups_dirty: list[tuple[Any, tuple[Any, ...]]] = []
            for s in self.smc_engine.active_setups.values():
                if s.symbol != symbol:
                    continue
                s_sig = (
                    s.state.value,
                    s.updated_utc,
                    s.order_ticket,
                    s.fvg.zone_id if s.fvg else "",
                    s.ob.zone_id if s.ob else "",
                    s.rejection_code,
                    s.invalid_reason,
                )
                if self._persisted_setup_sig.get(s.setup_id) != s_sig:
                    setups_dirty.append((s, s_sig))

            if not (zones_dirty or events_dirty or setups_dirty or transitions):
                return

            now_iso = self.clock.iso_now()
            with self.db.transaction(immediate=True) as conn:
                for z, z_sig in zones_dirty:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO smc_zones(
                            zone_id, zone_kind, symbol, timeframe, direction, formed_at_utc, available_from_utc,
                            expires_at_utc, zone_low, zone_high, midpoint, wick_low, wick_high,
                            displacement_ratio, associated_break_id, status, first_touch_utc,
                            mitigated_at_utc, invalidated_at_utc, expired_at_utc, invalidation_reason, updated_utc
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            z.zone_id,
                            "OB" if hasattr(z, "wick_low") else "FVG",
                            z.symbol,
                            z.timeframe,
                            z.direction,
                            z.formed_at_utc,
                            z.available_from_utc,
                            z.expires_at_utc,
                            z.zone_low,
                            z.zone_high,
                            z.midpoint,
                            getattr(z, "wick_low", None),
                            getattr(z, "wick_high", None),
                            float(z.displacement_ratio),
                            z.associated_break_id,
                            z.status.value,
                            z.first_touch_utc,
                            z.mitigated_at_utc,
                            z.invalidated_at_utc,
                            z.expired_at_utc,
                            z.invalidation_reason,
                            now_iso,
                        ),
                    )
                    self._persisted_zone_sig[z.zone_id] = z_sig
                for ev in events_dirty:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO smc_events(
                            event_id, symbol, timeframe, kind, direction, scope, broken_swing_price,
                            broken_swing_open_utc, break_bar_open_utc, confirmed_at_utc,
                            break_close_price, displacement_ratio, is_displacement, reason
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev.event_id, ev.symbol, ev.timeframe, ev.kind, ev.direction, ev.scope,
                            ev.broken_swing_price, ev.broken_swing_open_utc, ev.break_bar_open_utc,
                            ev.confirmed_at_utc, ev.break_close_price, ev.displacement_ratio,
                            1 if ev.is_displacement else 0, ev.reason,
                        ),
                    )
                    self._persisted_smc_events.add(ev.event_id)
                for s, s_sig in setups_dirty:
                    ctx_d = {
                        "setup_family": s.setup_family,
                        "h4_bias": s.h4_bias,
                        "h1_bias": s.h1_bias,
                        "m15_bias": s.m15_bias,
                        "displacement_ratio": round(s.displacement_ratio, 4),
                        "fvg_id": s.fvg.zone_id if s.fvg else "",
                        "fvg_zone": [s.fvg.zone_low, s.fvg.zone_high] if s.fvg else None,
                        "fvg_formed_utc": s.fvg.formed_at_utc if s.fvg else None,
                        "fvg_available_utc": s.fvg.available_from_utc if s.fvg else None,
                        "ob_id": s.ob.zone_id if s.ob else "",
                        "ob_zone": [s.ob.zone_low, s.ob.zone_high] if s.ob else None,
                        "ob_formed_utc": s.ob.formed_at_utc if s.ob else None,
                        "ob_available_utc": s.ob.available_from_utc if s.ob else None,
                        "zone_selection_reason": s.zone_selection_reason,
                        "dealing_range": s.dealing_range.to_dict() if s.dealing_range else None,
                        "limit_expiry_utc": s.limit_expiry_utc,
                        "order_ticket": s.order_ticket,
                        "checklist": s.build_checklist(now_ts),
                    }
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO setups(
                            setup_id, modality, symbol, engine_type, direction, state,
                            source_level_id, source_level_price, source_level_type,
                            sweep_bar_time, sweep_extreme, reclaim_bar_time, mss_level, mss_bar_time,
                            trigger_bar_time, entry_est, sl_price, reason,
                            stage_deadline_utc, shared_key, context_json, created_utc, updated_utc,
                            rejection_code, setup_family, setup_type, sl_justification_json, engine_version
                        ) VALUES(?, ?, ?, 'MOTOR_SMC', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            s.setup_id,
                            s.modality,
                            s.symbol,
                            s.direction.value,
                            s.state.value,
                            s.source_level.level_id if s.source_level else (s.break_event.event_id if s.break_event else None),
                            s.source_level.price if s.source_level else (s.break_event.broken_swing_price if s.break_event else None),
                            s.source_level.level_type if s.source_level else (f"BOS_{s.h1_bias}" if s.break_event else s.setup_family),
                            s.sweep_bar.open_time if s.sweep_bar else None,
                            s.sweep_extreme,
                            s.reclaim_bar.open_time if s.reclaim_bar else None,
                            s.break_event.broken_swing_price if s.break_event else None,
                            s.displacement_bar.open_time if s.displacement_bar else None,
                            s.fvg.bar3_open_utc if s.fvg else None,
                            s.entry_limit_price,
                            s.sl_price,
                            s.invalid_reason or s.zone_selection_reason or s.setup_family,
                            s.limit_expiry_utc or s.stage_deadline_utc,
                            s.shared_key,
                            json.dumps(ctx_d, ensure_ascii=False, default=str),
                            s.created_utc,
                            s.updated_utc,
                            s.rejection_code,
                            s.setup_family,
                            s.setup_family,
                            json.dumps(s.sl_audit or {}, ensure_ascii=False, default=str),
                            ENGINE_VERSION,
                        ),
                    )
                    self._persisted_setup_sig[s.setup_id] = s_sig
                for t in transitions:
                    conn.execute(
                        """
                        INSERT INTO setup_transitions(
                            ts_utc, symbol, modality, setup_id, from_state, to_state, reason, candles_json, prices_json, decision_data_json, rejection_code
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            t.ts_utc, t.symbol, t.modality, t.setup_id, t.from_state, t.to_state, t.reason,
                            json.dumps(t.candles), json.dumps(t.prices), json.dumps(t.decision_data), t.rejection_code,
                        ),
                    )
        finally:
            self.perf_stats["persist_smc_ns"] += time.perf_counter_ns() - t_ps0

    def _handle_smc_signal(
        self,
        *,
        sig: Any,
        feed: SymbolFeedSnapshot,
        levels: list[LiquidityLevel],
        acct: Any,
        lock_reason: str,
        effective_paused: bool,
        news_block: Any,
        wc_block: bool,
        wc_reason: str,
        now_ts: int,
    ) -> None:
        assert feed.spec is not None
        mod_id = sig.modality
        sym = sig.symbol
        if not self.cfg["modalities"][mod_id]["enabled"]:
            self._record_signal(sig.setup.setup_id, mod_id, sym, sig.direction.value, False, "Modalidad SMC deshabilitada", False, sig.setup.shared_key, sig.entry_limit_price, sig.sl_price, None, None, None, sig.session_name, {}, setup_type=sig.setup_family)
            return

        snap = self.budget_mgr.get_budget_snapshot(now_ts)
        plan = None
        block_reason = ""
        block_code = ""
        if lock_reason:
            block_reason = lock_reason
            block_code = RejectionCode.EXECUTION_ERROR.value
        elif not feed.feed_ok or feed.quote is None:
            block_reason = f"Feed no operable: {feed.reason}"
            block_code = RejectionCode.MARKET_CLOSED.value if not feed.market_open else RejectionCode.FEED_STALE.value
        elif wc_block:
            block_reason = wc_reason
            block_code = RejectionCode.MARKET_CLOSED.value
        elif news_block.blocked:
            block_reason = news_block.reason
            block_code = RejectionCode.NEWS_BLOCKED.value
        elif int(sig.expiry_utc) <= int(now_ts):
            block_reason = "Orden SMC expirada antes de colocación tras retraso/reinicio del motor"
            block_code = RejectionCode.PENDING_ORDER_EXPIRED.value
        else:
            avail_ok, avail_usd, avail_msg = self.budget_mgr.max_available_for_new_trade(snap, mod_id, acct.equity)
            plan = evaluate_smc_trade_plan(
                gw=self.gw,
                cfg=self.cfg,
                spec=feed.spec,
                quote=feed.quote,
                direction=sig.direction,
                entry_limit_price_raw=sig.entry_limit_price,
                sl_price_raw=sig.sl_price,
                levels=levels,
                free_margin_usd=acct.margin_free,
                risk_budget_for_trade_usd=avail_usd if avail_ok else float(self.cfg["risk"]["max_risk_per_trade_usd"]),
                now_utc=now_ts,
                sl_audit=sig.sl_audit,
            )
            if not avail_ok:
                block_reason = avail_msg
                block_code = RejectionCode.RISK_BUDGET_EXHAUSTED.value
            elif not plan.approved:
                block_reason = plan.reason
                block_code = plan.rejection_code or RejectionCode.EXECUTION_ERROR.value

        dr_ctx = sig.setup.dealing_range.classify_price(sig.entry_limit_price, sig.direction.value) if sig.setup.dealing_range else {}
        sig_payload = {
            "setup_family": sig.setup_family,
            "h4_bias": sig.h4_bias,
            "h1_bias": sig.h1_bias,
            "m15_bias": sig.m15_bias,
            "source_level_type": sig.setup.source_level.level_type if sig.setup.source_level else f"BOS_{sig.h1_bias}",
            "target_level_type": plan.target_level.level_type if (plan and plan.target_level) else "",
            "displacement_ratio": round(sig.setup.displacement_ratio, 4),
            "fvg_id": sig.setup.fvg.zone_id if sig.setup.fvg else "",
            "ob_id": sig.setup.ob.zone_id if sig.setup.ob else "",
            "zone_selection_reason": sig.setup.zone_selection_reason,
            "dealing_range_ctx": dr_ctx,
            "expiry_utc": sig.expiry_utc,
        }

        if block_reason or plan is None or not plan.approved:
            final_reason = block_reason or (plan.reason if plan else "Validación SMC fallida")
            final_code = block_code or (plan.rejection_code if plan else RejectionCode.EXECUTION_ERROR.value)
            sig.setup.rejection_code = final_code
            sig.setup.invalid_reason = final_reason
            sig.setup.state = SetupState.SETUP_INVALIDATED
            self._record_signal(
                sig.setup.setup_id, mod_id, sym, sig.direction.value, False, final_reason, False, sig.setup.shared_key,
                plan.entry_price if plan else sig.entry_limit_price, sig.sl_price,
                plan.tp_price if plan else None, plan.expected_rr if plan else None,
                plan.reserved_risk_usd if plan else None, sig.session_name, sig_payload,
                rejection_code=final_code, available_liquidity_rr=plan.available_liquidity_rr if plan else None,
                tp_method="STRUCTURAL_SMC", setup_type=sig.setup_family,
                intermediate_refs=getattr(plan, "intermediate_structural_refs", []) if plan else [],
            )
            self.db.log_audit("INFO", "SMC_SIGNAL_REJECTED", final_reason, modality=mod_id, symbol=sym)
            return

        self._record_signal(
            sig.setup.setup_id, mod_id, sym, sig.direction.value, True, f"Señal SMC aprobada ({plan.reason})", False, sig.setup.shared_key,
            plan.entry_price, plan.sl_price, plan.tp_price, plan.expected_rr, plan.reserved_risk_usd,
            sig.session_name, sig_payload, rejection_code="", available_liquidity_rr=plan.available_liquidity_rr,
            tp_method=plan.tp_method, setup_type=sig.setup_family,
            intermediate_refs=getattr(plan, "intermediate_structural_refs", []),
        )

        if effective_paused or not self._is_demo_orders_active():
            if not effective_paused:
                self.db.log_audit("INFO", "MONITOR_SIGNAL", f"[MONITOR_ONLY] Orden LIMIT SMC simulada sin envío a MT5: {plan.reason}", modality=mod_id, symbol=sym)
            return

        ctx_snap = {
            **sig_payload,
            "setup_type": sig.setup_family,
            "source_level_price": sig.setup.source_level.price if sig.setup.source_level else None,
            "target_level_price": plan.target_level.price if plan.target_level else None,
            "target_liquidity_id": plan.target_level.level_id if plan.target_level else "",
            "sweep_bar_time": sig.setup.sweep_bar.open_time if sig.setup.sweep_bar else None,
            "sweep_extreme": sig.setup.sweep_extreme,
            "mss_bar_time": sig.setup.displacement_bar.open_time if sig.setup.displacement_bar else None,
            "trigger_bar_time": sig.setup.fvg.bar3_open_utc if sig.setup.fvg else None,
            "intermediate_refs": getattr(plan, "intermediate_structural_refs", []),
            "tp_method": plan.tp_method,
            "signal_time_msc": int(now_ts) * 1000,
            "sl_audit": sig.sl_audit,
        }
        ok_pl, _msg_pl, order_tk = self.execution.place_pending_limit_order(
            modality=mod_id,
            setup_id=sig.setup.setup_id,
            plan=plan,
            spec=feed.spec,
            expiry_utc=sig.expiry_utc,
            session_name=sig.session_name,
            entry_reason=sig.human_reason,
            context_snapshot=ctx_snap,
            equity_usd=acct.equity,
            now_utc=now_ts,
        )
        if ok_pl and order_tk is not None:
            sig.setup.order_ticket = order_tk
            sig.setup.limit_emitted_utc = now_ts
            sig.setup.state = SetupState.PENDING_LIMIT_EMITTED

    def _build_smc_live_views(
        self,
        symbol: str,
        feed: SymbolFeedSnapshot,
        levels: list[LiquidityLevel],
        smc_info: dict[str, Any],
        news_block: Any,
        wc: Any,
        budget_snap: Any,
        now_ts: int,
    ) -> dict[str, Any]:
        views: dict[str, Any] = {}
        mods = (
            (ModalityId.XAUUSD_SMC_REVERSAL.value, ModalityId.XAUUSD_SMC_CONTINUATION.value)
            if symbol == "XAUUSD"
            else (ModalityId.NAS100_SMC_REVERSAL.value, ModalityId.NAS100_SMC_CONTINUATION.value)
        )
        h4_ctx = smc_info.get("h4_ctx")
        h1_ctx = smc_info.get("h1_ctx")
        m15_ctx = smc_info.get("m15_ctx")
        dr = smc_info.get("dealing_range")
        pending_orders = self.db.query_all("SELECT * FROM orders WHERE symbol=? AND order_kind='LIMIT' AND state='PLACED'", (symbol,))
        open_positions = self.db.query_all("SELECT * FROM positions WHERE symbol=? AND status='OPEN'", (symbol,))

        for mod_id in mods:
            if mod_id not in self.cfg["modalities"]:
                continue
            enabled = bool(self.cfg["modalities"][mod_id]["enabled"])
            mod_pend = next((o for o in pending_orders if str(o["modality"]) == mod_id), None)
            mod_open = next((p for p in open_positions if str(p["modality"]) == mod_id), None)
            act_setups = [
                s for s in self.smc_engine.active_setups.values()
                if s.modality == mod_id and s.state not in (SetupState.SETUP_INVALIDATED, SetupState.SETUP_EXPIRED, SetupState.POSITION_CLOSED)
            ]
            latest = act_setups[-1] if act_setups else None

            if not enabled:
                state_str = SetupState.PAUSED.value
                narrative = "Modalidad SMC deshabilitada desde configuración."
            elif mod_open is not None:
                state_str = SetupState.POSITION_OPEN.value
                narrative = f"Posición {mod_open['direction']} ABIERTA #{mod_open['position_id']} @ {mod_open['entry_price']} (SL={mod_open['sl_initial']}, TP={mod_open['tp_initial']})."
            elif mod_pend is not None:
                state_str = SetupState.PENDING_LIMIT_EMITTED.value
                rem_s = max(0, int((mod_pend.get("expiry_utc") or now_ts) - now_ts))
                narrative = f"Orden {mod_pend['direction']} LIMIT pendiente #{mod_pend['order_ticket']} @ {mod_pend['requested_price']} esperando retroceso ({rem_s // 60}m {rem_s % 60}s restantes; NO ejecutada aún)."
            elif news_block.blocked:
                state_str = SetupState.NEWS_BLOCKED.value
                narrative = news_block.reason
            elif wc.block_new_entries:
                state_str = SetupState.MARKET_CLOSED.value
                narrative = wc.reason
            elif latest is not None:
                state_str = latest.state.value
                narrative = latest.zone_selection_reason or f"Setup {latest.setup_family} en curso ({latest.direction.value})."
            else:
                state_str = SetupState.SCANNING.value
                narrative = (
                    f"{symbol} H4={h4_ctx.bias.value if h4_ctx else 'N/D'} · H1={h1_ctx.bias.value if h1_ctx else 'N/D'} · "
                    f"M15={m15_ctx.bias.value if m15_ctx else 'N/D'}. Escaneando estructura causal SMC y liquidez externa."
                )

            views[mod_id] = {
                "modality": mod_id,
                "enabled": enabled,
                "symbol": symbol,
                "state": state_str,
                "is_smc": True,
                "h4_context": {"bias": h4_ctx.bias.value, "reason": h4_ctx.reason} if h4_ctx else None,
                "h1_context": {"bias": h1_ctx.bias.value, "reason": h1_ctx.reason} if h1_ctx else None,
                "m15_context": {"bias": m15_ctx.bias.value, "reason": m15_ctx.reason} if m15_ctx else None,
                "dealing_range": dr.to_dict() if dr else None,
                "pending_limit_order": dict(mod_pend) if mod_pend else None,
                "open_position": dict(mod_open) if mod_open else None,
                "checklist": latest.build_checklist(now_ts) if latest else [],
                "relevant_levels": [l.to_dict() for l in levels if l.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED)],
                "narrative": narrative,
                "budget_remaining_usd": budget_snap.budget_remaining_usd,
            }
        return views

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
