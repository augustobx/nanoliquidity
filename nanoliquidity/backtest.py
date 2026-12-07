"""Orquestador de backtesting con motor único, replay cronológico, checkpoints e informes."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import pickle
import shutil
import sqlite3
import threading
import time
import traceback
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .accounting import AccountingService
from .clock import VirtualClock
from .config import load_config, validate_config
from .db import Database
from .engine import NanoLiquidityEngine
from .history_downloader import CoverageReport, HistoryWarehouse
from .models import ENGINE_VERSION, Bar, ModalityId, OperationalMode, SMC_MODALITIES, SymbolSpec
from .parity import ChronologicalEventPlanner, compute_code_manifest
from .smc_core import analyze_smc_structure, build_causal_h4_bars, compute_dealing_range
from .time_utils import (
    TIMEFRAME_SECONDS,
    TZ_ARG,
    TZ_NY,
    UTC,
    arg_date_bounds,
    arg_day_bounds,
    us_known_early_close_ny,
    us_observed_holiday,
)
from .virtual_broker import VirtualBrokerConfig, VirtualBrokerGateway


ALL_MODALITIES = [
    ModalityId.GOLD_LIQUIDITY_TREND.value,
    ModalityId.GOLD_LIQUIDITY_FREE.value,
    ModalityId.NASDAQ_OPENING_RANGE.value,
    ModalityId.XAUUSD_SMC_REVERSAL.value,
    ModalityId.XAUUSD_SMC_CONTINUATION.value,
    ModalityId.NAS100_SMC_REVERSAL.value,
    ModalityId.NAS100_SMC_CONTINUATION.value,
]

V12_MODALITIES_SET = {
    ModalityId.GOLD_LIQUIDITY_TREND.value,
    ModalityId.GOLD_LIQUIDITY_FREE.value,
    ModalityId.NASDAQ_OPENING_RANGE.value,
}


@dataclass
class BacktestRunConfig:
    start_utc: int
    end_utc: int
    warmup_days: int = 14
    modalities: list[str] = field(default_factory=lambda: list(ALL_MODALITIES))
    initial_capital_usd: float = 10000.0
    risk_per_trade_usd: float = 25.0
    daily_budget_usd: float = 100.0
    daily_target_usd: float = 100.0
    min_rr: float = 4.0
    latency_ms: int = 0
    extra_slippage_ticks: int = 0
    commission_round_trip_per_lot: dict[str, float] = field(default_factory=lambda: {"XAUUSD": 7.34, "NAS100": 0.0})
    use_ticks_if_available: bool = True
    apply_news_filter: bool = True
    checkpoint_interval_events: int = 2000
    note: str = ""

    def validate(self) -> None:
        if int(self.start_utc) >= int(self.end_utc):
            raise ValueError("La fecha de inicio del backtest debe ser anterior a la fecha de fin")
        if int(self.warmup_days) < 0 or int(self.warmup_days) > 90:
            raise ValueError("warmup_days debe estar entre 0 y 90")
        if not self.modalities:
            raise ValueError("Debe habilitar al menos una modalidad")
        invalid_m = [m for m in self.modalities if m not in ALL_MODALITIES]
        if invalid_m:
            raise ValueError(f"Modalidades inválidas: {invalid_m}")
        if float(self.initial_capital_usd) <= 0:
            raise ValueError("El capital inicial debe ser mayor a 0")
        if float(self.risk_per_trade_usd) <= 0:
            raise ValueError("El riesgo por operación debe ser mayor a 0")
        if float(self.daily_budget_usd) < float(self.risk_per_trade_usd):
            raise ValueError("El presupuesto diario debe ser >= riesgo por operación")
        has_v12 = any(m in V12_MODALITIES_SET for m in self.modalities)
        req_rr = 4.0 if has_v12 else 2.0
        if float(self.min_rr) < req_rr:
            raise ValueError(f"El ratio riesgo-beneficio neto mínimo requerido es 1:{int(req_rr)} (>= {req_rr})")

    def active_symbols(self) -> list[str]:
        syms: list[str] = []
        if any(m in self.modalities for m in (
            ModalityId.GOLD_LIQUIDITY_TREND.value,
            ModalityId.GOLD_LIQUIDITY_FREE.value,
            ModalityId.XAUUSD_SMC_REVERSAL.value,
            ModalityId.XAUUSD_SMC_CONTINUATION.value,
        )):
            syms.append("XAUUSD")
        if any(m in self.modalities for m in (
            ModalityId.NASDAQ_OPENING_RANGE.value,
            ModalityId.NAS100_SMC_REVERSAL.value,
            ModalityId.NAS100_SMC_CONTINUATION.value,
        )):
            syms.append("NAS100")
        return syms or ["XAUUSD", "NAS100"]


class BacktestStore:
    """Índice SQLite WAL para corridas de backtest, progreso real y control de pausa/cancelación."""

    def __init__(self, backtests_root: str | Path) -> None:
        self.root = Path(backtests_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "runs_index.sqlite3"
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> Any:
        import sqlite3

        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS backtest_runs (
                        run_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        phase TEXT NOT NULL DEFAULT 'INICIALIZANDO',
                        created_utc TEXT NOT NULL,
                        started_utc TEXT,
                        finished_utc TEXT,
                        updated_utc TEXT NOT NULL,
                        start_utc INTEGER NOT NULL,
                        end_utc INTEGER NOT NULL,
                        warmup_start_utc INTEGER NOT NULL,
                        total_events INTEGER NOT NULL DEFAULT 0,
                        processed_events INTEGER NOT NULL DEFAULT 0,
                        current_utc INTEGER NOT NULL DEFAULT 0,
                        closed_trades INTEGER NOT NULL DEFAULT 0,
                        checkpoint_utc INTEGER NOT NULL DEFAULT 0,
                        elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                        events_per_second REAL NOT NULL DEFAULT 0.0,
                        pause_requested INTEGER NOT NULL DEFAULT 0,
                        cancel_requested INTEGER NOT NULL DEFAULT 0,
                        error_message TEXT NOT NULL DEFAULT '',
                        config_json TEXT NOT NULL,
                        code_manifest_json TEXT NOT NULL DEFAULT '{}',
                        coverage_snapshot_json TEXT NOT NULL DEFAULT '{}',
                        metrics_json TEXT NOT NULL DEFAULT '{}',
                        db_path TEXT NOT NULL,
                        report_path TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bt_created ON backtest_runs(created_utc DESC);
                    """
                )
                existing_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(backtest_runs)").fetchall()}
                for col_name, col_ddl in (
                    ("error_traceback", "TEXT NOT NULL DEFAULT ''"),
                    ("error_diagnostics_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("perf_stats_json", "TEXT NOT NULL DEFAULT '{}'"),
                ):
                    if col_name not in existing_cols:
                        conn.execute(f"ALTER TABLE backtest_runs ADD COLUMN {col_name} {col_ddl}")
            finally:
                conn.close()

    def create_run(
        self,
        cfg: BacktestRunConfig,
        code_manifest: dict[str, Any],
        coverage_snapshot: dict[str, Any],
        warmup_start_utc: int,
        run_id: str | None = None,
    ) -> str:
        rid = run_id or f"bt_{datetime.now(tz=UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        run_dir = self.root / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(tz=UTC).isoformat()
        db_path = str(run_dir / "run.sqlite3")
        report_path = str(run_dir / "report.json")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO backtest_runs(
                        run_id, status, phase, created_utc, updated_utc,
                        start_utc, end_utc, warmup_start_utc,
                        config_json, code_manifest_json, coverage_snapshot_json,
                        db_path, report_path
                    ) VALUES(?, 'QUEUED', 'EN_COLA', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        now_iso,
                        now_iso,
                        int(cfg.start_utc),
                        int(cfg.end_utc),
                        int(warmup_start_utc),
                        json.dumps(asdict(cfg), ensure_ascii=False),
                        json.dumps(code_manifest, ensure_ascii=False),
                        json.dumps(coverage_snapshot, ensure_ascii=False),
                        db_path,
                        report_path,
                    ),
                )
                conn.execute("COMMIT")
            finally:
                conn.close()
        return rid

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_utc"] = datetime.now(tz=UTC).isoformat()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [run_id]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(f"UPDATE backtest_runs SET {cols} WHERE run_id=?", vals)
                conn.execute("COMMIT")
            finally:
                conn.close()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM backtest_runs WHERE run_id=?", (run_id,)).fetchone()
            return self._decode_row(dict(row)) if row else None
        finally:
            conn.close()

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM backtest_runs ORDER BY created_utc DESC LIMIT ?", (limit,)).fetchall()
            return [self._decode_row(dict(r)) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _decode_row(row: dict[str, Any]) -> dict[str, Any]:
        for k in ("config_json", "code_manifest_json", "coverage_snapshot_json", "metrics_json", "error_diagnostics_json", "perf_stats_json"):
            try:
                row[k.removesuffix("_json")] = json.loads(row.get(k) or "{}")
            except Exception:
                row[k.removesuffix("_json")] = {}
        row.setdefault("error_traceback", "")
        tot = int(row.get("total_events") or 0)
        proc = int(row.get("processed_events") or 0)
        row["progress_pct"] = round(100.0 * proc / tot, 2) if tot > 0 else 0.0
        cur_ts = int(row.get("current_utc") or 0)
        row["current_arg"] = (
            datetime.fromtimestamp(cur_ts, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")
            if cur_ts > 0
            else ""
        )
        met = row.get("metrics") or {}
        cm = row.get("code_manifest") or {}
        row["engine_version"] = str(met.get("engine_version") or cm.get("engine_version") or "1.0.0")
        return row

    def request_pause(self, run_id: str) -> None:
        self.update_run(run_id, pause_requested=1)

    def clear_pause(self, run_id: str) -> None:
        self.update_run(run_id, pause_requested=0)

    def request_cancel(self, run_id: str) -> None:
        self.update_run(run_id, cancel_requested=1)

    def get_flags(self, run_id: str) -> tuple[bool, bool]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT pause_requested, cancel_requested FROM backtest_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if not row:
                return False, True
            return bool(row["pause_requested"]), bool(row["cancel_requested"])
        finally:
            conn.close()


def _df_to_bars(df: Any, symbol: str, timeframe: str) -> list[Bar]:
    if df is None or len(df) == 0:
        return []
    tf_sec = TIMEFRAME_SECONDS[timeframe]
    opens = df["open_time"].to_numpy(dtype=np.int64)
    if "close_time" in df.columns:
        closes = df["close_time"].to_numpy(dtype=np.int64)
    else:
        closes = opens + tf_sec
    o_arr = df["open"].to_numpy(dtype=np.float64)
    h_arr = df["high"].to_numpy(dtype=np.float64)
    l_arr = df["low"].to_numpy(dtype=np.float64)
    c_arr = df["close"].to_numpy(dtype=np.float64)
    tv_arr = df["tick_volume"].to_numpy(dtype=np.int64) if "tick_volume" in df.columns else np.zeros(len(opens), dtype=np.int64)
    sp_arr = df["spread"].to_numpy(dtype=np.int64) if "spread" in df.columns else np.zeros(len(opens), dtype=np.int64)
    return [
        Bar(
            symbol=symbol,
            timeframe=timeframe,
            open_time=int(opens[i]),
            close_time=int(closes[i]),
            open=float(o_arr[i]),
            high=float(h_arr[i]),
            low=float(l_arr[i]),
            close=float(c_arr[i]),
            tick_volume=int(tv_arr[i]),
            spread=int(sp_arr[i]),
        )
        for i in range(len(opens))
    ]


def _default_spec(sym: str, digits: int, tick_size: float, contract_size: float) -> SymbolSpec:
    tv = round(contract_size * tick_size, 6)
    return SymbolSpec(
        symbol=sym,
        broker_symbol=sym,
        digits=digits,
        point=tick_size,
        trade_tick_size=tick_size,
        trade_tick_value=tv,
        trade_tick_value_profit=tv,
        trade_tick_value_loss=tv,
        trade_contract_size=contract_size,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
        trade_stops_level=0,
        trade_freeze_level=0,
        trade_mode=4,
        filling_mode=2,
        swap_long=0.0,
        swap_short=0.0,
        swap_mode=0,
        currency_profit="USD",
    )


def _classify_days(
    active_symbols: list[str],
    m5_bars_by_sym: dict[str, list[Bar]],
    start_utc: int,
    end_utc: int,
    positions: list[dict[str, Any]],
    initial_capital: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Clasifica todas las fechas contables ART del rango en válidas (incluyendo días 0-ops), excluidas o no operativas."""
    start_arg = datetime.fromtimestamp(start_utc, tz=UTC).astimezone(TZ_ARG).date()
    end_arg = datetime.fromtimestamp(max(start_utc, end_utc - 1), tz=UTC).astimezone(TZ_ARG).date()

    # Contar barras M5 cerradas por fecha ART y símbolo
    m5_counts: dict[tuple[str, str], int] = defaultdict(int)
    for sym in active_symbols:
        for b in m5_bars_by_sym.get(sym, []):
            if start_utc <= b.close_time <= end_utc:
                d_iso = datetime.fromtimestamp(b.open_time, tz=UTC).astimezone(TZ_ARG).date().isoformat()
                m5_counts[(d_iso, sym)] += 1

    # Agrupar posiciones cerradas por fecha contable Argentina
    trades_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in positions:
        close_ts = p.get("close_time_utc")
        if close_ts is None:
            continue
        _, _, d_iso = arg_day_bounds(datetime.fromtimestamp(int(close_ts), tz=UTC))
        trades_by_day[d_iso].append(p)

    days_list: list[dict[str, Any]] = []
    excluded_days: list[str] = []
    valid_days = 0
    positive_days = 0
    negative_days = 0
    zero_trade_days = 0
    days_ge_100 = 0
    running_eq = float(initial_capital)

    cur = start_arg
    while cur <= end_arg:
        d_iso = cur.isoformat()
        wd = cur.weekday()  # 0=Lun .. 5=Sáb, 6=Dom
        sym_counts = {sym: m5_counts.get((d_iso, sym), 0) for sym in active_symbols}
        total_m5 = sum(sym_counts.values())
        day_trades = trades_by_day.get(d_iso, [])
        day_net = round(sum(float(t["net_pnl"]) for t in day_trades), 2)
        day_costs = round(
            sum(
                abs(float(t.get("commission_total") or 0.0))
                + abs(float(t.get("fee_total") or 0.0))
                - float(t.get("swap_total") or 0.0)
                for t in day_trades
            ),
            2,
        )
        day_wins = sum(1 for t in day_trades if float(t["net_pnl"]) > 1e-6)
        day_losses = sum(1 for t in day_trades if float(t["net_pnl"]) < -1e-6)

        if wd == 5:
            # Sábado ART: sin sesión regular MT5 (solo posibles minutos residuales pre-cierre)
            status = "NO_OPERATIVO_FIN_DE_SEMANA"
            integrity_status = "FIN_DE_SEMANA"
        elif wd == 6:
            # Domingo ART: apertura parcial nocturna (17:00 NY / 19:00 ART), válido si hay datos o trades
            if total_m5 >= 12 or day_trades:
                status = "VALIDO"
                integrity_status = "DOMINGO_APERTURA" if day_trades else "DOMINGO_APERTURA"
            else:
                status = "NO_OPERATIVO_DOMINGO"
                integrity_status = "FIN_DE_SEMANA"
        else:
            # Lunes a Viernes: verificar feriado/cierre anticipado vs día completo esperado (~276 velas M5/día)
            hol = us_observed_holiday(cur)
            early = us_known_early_close_ny(cur)
            min_full = 220  # >=80% de las ~276 velas M5 esperadas en jornada completa con mantenimiento 1h
            min_partial = 60  # mínimo para cierre anticipado / festivo parcial verificable
            has_full = all(sym_counts[sym] >= min_full for sym in active_symbols)
            has_partial = all(sym_counts[sym] >= min_partial for sym in active_symbols)
            if has_full:
                status = "VALIDO"
                integrity_status = "COMPLETO" if day_trades else "SIN_OPERACIONES"
            elif has_partial and (early is not None or hol is not None or day_trades):
                status = "VALIDO"
                integrity_status = "PARCIAL"
            elif total_m5 == 0 and hol is not None and not day_trades:
                status = "NO_OPERATIVO_FERIADO"
                integrity_status = "FERIADO_SIN_SESION"
            elif has_partial:
                # Sesión parcialmente cubierta (<80% barras sin feriado declarado): contar como PARCIAL documentado o excluido si faltan datos críticos
                status = "VALIDO"
                integrity_status = "PARCIAL"
            else:
                status = "EXCLUIDO_DATOS_INSUFICIENTES"
                integrity_status = "EXCLUIDO_FALTA_DATOS"
                excluded_days.append(d_iso)

        if status == "VALIDO":
            valid_days += 1
            if not day_trades:
                zero_trade_days += 1
            elif day_net > 1e-6:
                positive_days += 1
            elif day_net < -1e-6:
                negative_days += 1
            if day_net >= 100.0 - 1e-9:
                days_ge_100 += 1

        running_eq = round(running_eq + day_net, 2)
        days_list.append(
            {
                "date": d_iso,
                "weekday": cur.strftime("%a"),
                "status": status,
                "integrity_status": integrity_status,
                "m5_counts": sym_counts,
                "trades": len(day_trades),
                "wins": day_wins,
                "losses": day_losses,
                "net_usd": day_net,
                "costs_usd": day_costs,
                "equity_end": running_eq,
                "target_100_met": day_net >= 100.0 - 1e-9,
            }
        )
        cur += timedelta(days=1)

    complete_days = sum(1 for d in days_list if d["status"] == "VALIDO" and d["integrity_status"] in ("COMPLETO", "SIN_OPERACIONES"))
    partial_days = sum(1 for d in days_list if d["status"] == "VALIDO" and d["integrity_status"] == "PARCIAL")
    sunday_days = sum(1 for d in days_list if d["status"] == "VALIDO" and d["integrity_status"] == "DOMINGO_APERTURA")
    summary = {
        "valid_operational_days": valid_days,
        "complete_days": complete_days,
        "partial_days": partial_days,
        "sunday_open_days": sunday_days,
        "excluded_insufficient_data_days": len(excluded_days),
        "excluded_dates": excluded_days,
        "positive_days": positive_days,
        "negative_days": negative_days,
        "zero_trade_days": zero_trade_days,
        "days_ge_100_usd": days_ge_100,
        "denominator_policy": "COMPLETO + SIN_OPERACIONES + PARCIAL + DOMINGO_APERTURA (excluye sábados, feriados sin sesión y EXCLUIDO_FALTA_DATOS)",
    }
    return days_list, summary


def compute_backtest_report(
    run_id: str,
    cfg: BacktestRunConfig,
    db: Database,
    vbroker: VirtualBrokerGateway,
    equity_curve: list[dict[str, Any]],
    m5_bars_by_sym: dict[str, list[Bar]],
    warmup_start_utc: int,
    elapsed_seconds: float,
    processed_events: int,
    code_manifest: dict[str, Any],
    news_events_loaded: int,
    calendar_covered: bool,
) -> dict[str, Any]:
    """Construye el informe integral auditable de un backtest."""
    closed = db.query_all("SELECT * FROM positions WHERE status='CLOSED' ORDER BY close_time_utc ASC, position_id ASC")
    open_left = db.query_all("SELECT * FROM positions WHERE status='OPEN' ORDER BY open_time_utc ASC")
    base_metrics = AccountingService.compute_metrics(closed)

    init_cap = float(cfg.initial_capital_usd)
    net_usd = round(float(vbroker.balance) - init_cap, 2)
    final_cap = round(float(vbroker.balance), 2)
    ret_pct = round(100.0 * net_usd / init_cap, 2) if init_cap > 0 else 0.0

    # Adjuntar certificación de ticks por operación
    enriched_trades: list[dict[str, Any]] = []
    verified_count = 0
    unverifiable_count = 0
    for p in closed:
        pid = int(p["position_id"])
        cert = vbroker.position_certification.get(pid, "UNVERIFIABLE")
        if cert == "VERIFIED":
            verified_count += 1
        else:
            unverifiable_count += 1
        row = dict(p)
        row["verification_status"] = cert
        row["open_time_arg"] = datetime.fromtimestamp(int(p["open_time_utc"]), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")
        row["close_time_arg"] = (
            datetime.fromtimestamp(int(p["close_time_utc"]), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")
            if p.get("close_time_utc")
            else ""
        )
        enriched_trades.append(row)

    # Rachas y estancamiento
    max_cons_wins = 0
    max_cons_losses = 0
    cur_wins = 0
    cur_losses = 0
    cur_loss_usd = 0.0
    max_loss_streak_usd = 0.0
    for p in closed:
        pnl = float(p["net_pnl"])
        if pnl > 1e-6:
            cur_wins += 1
            max_cons_wins = max(max_cons_wins, cur_wins)
            cur_losses = 0
            cur_loss_usd = 0.0
        elif pnl < -1e-6:
            cur_losses += 1
            cur_loss_usd += abs(pnl)
            max_cons_losses = max(max_cons_losses, cur_losses)
            max_loss_streak_usd = max(max_loss_streak_usd, cur_loss_usd)
            cur_wins = 0

    # Curva de equity y drawdown real (%)
    peak_eq = init_cap
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    peak_time_utc = int(cfg.start_utc)
    max_stag_seconds = 0
    dd_curve: list[dict[str, Any]] = []
    cleaned_eq_curve: list[dict[str, Any]] = []
    for pt in equity_curve:
        eq = float(pt["equity"])
        t = int(pt["time_utc"])
        if eq >= peak_eq:
            peak_eq = eq
            peak_time_utc = t
        else:
            max_stag_seconds = max(max_stag_seconds, t - peak_time_utc)
        dd_usd = round(max(0.0, peak_eq - eq), 2)
        dd_pct = round(100.0 * dd_usd / peak_eq, 3) if peak_eq > 0 else 0.0
        max_dd_usd = max(max_dd_usd, dd_usd)
        max_dd_pct = max(max_dd_pct, dd_pct)
        t_arg = datetime.fromtimestamp(t, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")
        cleaned_eq_curve.append(
            {
                "time_utc": t,
                "time_arg": t_arg,
                "balance": round(float(pt["balance"]), 2),
                "equity": round(eq, 2),
                "cumulative_usd": round(eq - init_cap, 2),
            }
        )
        dd_curve.append({"time_utc": t, "time_arg": t_arg, "drawdown_usd": dd_usd, "drawdown_pct": dd_pct})

    # Clasificación por jornadas (incluyendo días sin operaciones)
    daily_breakdown, day_summary = _classify_days(
        cfg.active_symbols(),
        m5_bars_by_sym,
        cfg.start_utc,
        cfg.end_utc,
        closed,
        init_cap,
    )
    valid_days = int(day_summary["valid_operational_days"])
    avg_daily_net = round(net_usd / valid_days, 2) if valid_days > 0 else None
    avg_trades_day = round(len(closed) / valid_days, 3) if valid_days > 0 else None

    # Desglose mensual
    by_month_buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"trades": [], "valid_days": 0, "days_ge_100": 0, "excluded_days": 0}
    )
    for d in daily_breakdown:
        ym = d["date"][:7]
        if d["status"] == "VALIDO":
            by_month_buckets[ym]["valid_days"] += 1
            if d["target_100_met"]:
                by_month_buckets[ym]["days_ge_100"] += 1
        elif d["status"] == "EXCLUIDO_DATOS_INSUFICIENTES":
            by_month_buckets[ym]["excluded_days"] += 1
    for p in closed:
        close_ts = int(p["close_time_utc"])
        _, _, d_iso = arg_day_bounds(datetime.fromtimestamp(close_ts, tz=UTC))
        by_month_buckets[d_iso[:7]]["trades"].append(p)

    monthly_breakdown: list[dict[str, Any]] = []
    for ym in sorted(by_month_buckets.keys()):
        b = by_month_buckets[ym]
        m_met = AccountingService.compute_metrics(b["trades"])
        m_net = float(m_met["net_positions_usd"])
        monthly_breakdown.append(
            {
                "month": ym,
                "valid_days": b["valid_days"],
                "excluded_days": b["excluded_days"],
                "days_ge_100_usd": b["days_ge_100"],
                "closed_count": m_met["closed_count"],
                "wins": m_met["wins"],
                "losses": m_met["losses"],
                "win_rate_pct": m_met["win_rate_pct"],
                "profit_factor": m_met["profit_factor"],
                "net_usd": m_net,
                "return_pct": round(100.0 * m_net / init_cap, 2) if init_cap > 0 else 0.0,
                "costs_usd": m_met["costs_usd"],
                "max_drawdown_usd": m_met["max_drawdown_usd"],
                "avg_daily_net_usd": round(m_net / b["valid_days"], 2) if b["valid_days"] > 0 else None,
            }
        )

    # Desglose por modalidad, instrumento y sesión
    by_modality = {}
    for mod_id in cfg.modalities:
        by_modality[mod_id] = AccountingService.compute_metrics([p for p in closed if p["modality"] == mod_id])
    by_symbol = {}
    for sym in ("XAUUSD", "NAS100"):
        by_symbol[sym] = AccountingService.compute_metrics([p for p in closed if p["symbol"] == sym])

    session_names = sorted({str(p.get("session_name") or "OTRA") for p in closed})
    by_session = {
        sname: AccountingService.compute_metrics([p for p in closed if (p.get("session_name") or "OTRA") == sname])
        for sname in session_names
    }

    # Señales e intentos bloqueados (auditoría del motor único)
    signals_total = int((db.query_one("SELECT COUNT(*) AS n FROM signals") or {}).get("n") or 0)
    signals_accepted = int((db.query_one("SELECT COUNT(*) AS n FROM signals WHERE accepted=1") or {}).get("n") or 0)
    signals_h1_rejected = int((db.query_one("SELECT COUNT(*) AS n FROM signals WHERE rejected_only_by_h1=1") or {}).get("n") or 0)
    excursion_audit = AccountingService.compute_excursion_audit(enriched_trades)
    funnel = AccountingService.compute_funnel_report(db, engine_version=ENGINE_VERSION, active_start_utc=cfg.start_utc)
    all_setups = db.query_all("SELECT * FROM setups")
    extended_breakdowns = AccountingService.compute_extended_breakdowns(enriched_trades, setups=all_setups)
    planned_rr_vals = [float(t.get("expected_rr") or t.get("fill_rr") or 0.0) for t in enriched_trades if (t.get("expected_rr") or t.get("fill_rr"))]

    eps = round(processed_events / elapsed_seconds, 1) if elapsed_seconds > 0 else 0.0
    only_smc = bool(cfg.modalities) and all(m in SMC_MODALITIES for m in cfg.modalities)
    has_smc = any(m in SMC_MODALITIES for m in cfg.modalities)
    tp_method_lbl = "STRUCTURAL_SMC" if only_smc else ("MIXED_V12_4R_SMC" if has_smc else "FIXED_4R")
    try:
        orders_rows = db.query_all("SELECT * FROM orders ORDER BY rowid ASC")
        smc_zones_cnt = int((db.query_one("SELECT COUNT(*) AS n FROM smc_zones") or {}).get("n") or 0)
    except Exception:
        orders_rows = []
        smc_zones_cnt = 0
    limit_orders = [o for o in orders_rows if str(o.get("order_kind") or "") == "LIMIT"]
    orders_summary = {
        "limit_total": len(limit_orders),
        "limit_placed": sum(1 for o in limit_orders if o.get("state") == "PLACED"),
        "limit_filled": sum(1 for o in limit_orders if o.get("state") == "FILLED"),
        "limit_expired": sum(1 for o in limit_orders if o.get("state") == "EXPIRED"),
        "limit_cancelled": sum(1 for o in limit_orders if o.get("state") == "CANCELLED"),
        "smc_zones_count": smc_zones_cnt,
    }
    sim_mode_label = (
        "TICKS_BID_ASK_REALES"
        if cfg.use_ticks_if_available and len(vbroker._ticks) > 0
        else "OHLC_CONSERVADOR_M1"
    )

    summary = {
        "run_id": run_id,
        "engine_version": ENGINE_VERSION,
        "tp_method": tp_method_lbl,
        "simulation_fidelity": sim_mode_label,
        "orders_summary": orders_summary,
        "data_exposure_note": "Los períodos históricos consultados previamente (2024-2026) deben considerarse EXPUESTOS, no fuera de muestra virgen.",
        "initial_capital_usd": round(init_cap, 2),
        "final_capital_usd": final_cap,
        "net_usd": net_usd,
        "return_pct": ret_pct,
        "closed_count": base_metrics["closed_count"],
        "open_remaining_count": len(open_left),
        "wins": base_metrics["wins"],
        "losses": base_metrics["losses"],
        "flat": base_metrics["flat"],
        "win_rate_pct": base_metrics["win_rate_pct"],
        "profit_factor": base_metrics["profit_factor"],
        "expectancy_usd": base_metrics["expectancy_usd"],
        "effective_rr": base_metrics["effective_rr"],
        "rr_planned_avg": round(sum(planned_rr_vals) / len(planned_rr_vals), 3) if planned_rr_vals else None,
        "rr_planned_max": round(max(planned_rr_vals), 3) if planned_rr_vals else None,
        "cumulative_r": base_metrics["cumulative_r"],
        "gross_profit_usd": base_metrics["gross_profit_usd"],
        "gross_loss_usd": base_metrics["gross_loss_usd"],
        "costs_usd": base_metrics["costs_usd"],
        "max_drawdown_usd": round(max(max_dd_usd, float(base_metrics["max_drawdown_usd"])), 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "avg_duration_seconds": base_metrics["avg_duration_seconds"],
        "avg_win_usd": base_metrics["avg_win_usd"],
        "avg_loss_usd": base_metrics["avg_loss_usd"],
        "max_consecutive_wins": max_cons_wins,
        "max_consecutive_losses": max_cons_losses,
        "max_loss_streak_usd": round(max_loss_streak_usd, 2),
        "max_stagnation_days": round(max_stag_seconds / 86400.0, 2),
        "avg_trades_per_valid_day": avg_trades_day,
        "avg_daily_net_usd": avg_daily_net,
        "valid_operational_days": day_summary["valid_operational_days"],
        "excluded_insufficient_data_days": day_summary["excluded_insufficient_data_days"],
        "excluded_dates": day_summary["excluded_dates"],
        "day_classification_summary": day_summary,
        "positive_days": day_summary["positive_days"],
        "negative_days": day_summary["negative_days"],
        "zero_trade_days": day_summary["zero_trade_days"],
        "days_ge_100_usd": day_summary["days_ge_100_usd"],
        "tp_count": base_metrics["tp_count"],
        "sl_count": base_metrics["sl_count"],
        "weekly_close_count": base_metrics["weekly_close_count"],
        "corrective_count": base_metrics["corrective_count"],
        "verified_trades": verified_count,
        "unverifiable_trades": unverifiable_count,
        "discontinuity_count": len(vbroker.discontinuity_events),
        "calendar_covered": calendar_covered,
        "news_events_loaded": news_events_loaded,
        "signals_total": signals_total,
        "signals_accepted": signals_accepted,
        "signals_rejected_by_h1": signals_h1_rejected,
        "warmup_start_utc": warmup_start_utc,
        "start_utc": cfg.start_utc,
        "end_utc": cfg.end_utc,
        "start_arg": datetime.fromtimestamp(cfg.start_utc, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART"),
        "end_arg": datetime.fromtimestamp(cfg.end_utc, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART"),
        "elapsed_seconds": round(elapsed_seconds, 3),
        "processed_events": processed_events,
        "events_per_second": eps,
    }

    return {
        "engine_version": ENGINE_VERSION,
        "summary": summary,
        "config": asdict(cfg),
        "code_manifest": code_manifest,
        "excursion_audit": excursion_audit,
        "funnel": funnel,
        "extended_breakdowns": extended_breakdowns,
        "monthly_breakdown": monthly_breakdown,
        "daily_breakdown": daily_breakdown,
        "by_modality": by_modality,
        "by_symbol": by_symbol,
        "by_session": by_session,
        "equity_curve": cleaned_eq_curve,
        "drawdown_curve": dd_curve,
        "trades": enriched_trades,
        "open_positions": open_left,
        "discontinuities": vbroker.discontinuity_events[:200],
        "execution_notes": vbroker.execution_notes[:200],
    }


class BacktestRunner:
    """Ejecuta backtests usando exactamente NanoLiquidityEngine + VirtualBrokerGateway en DB aislada."""

    def __init__(
        self,
        base_cfg_path: str | Path,
        warehouse: HistoryWarehouse,
        store: BacktestStore,
        root_dir: str | Path | None = None,
    ) -> None:
        self.base_cfg_path = Path(base_cfg_path)
        self.warehouse = warehouse
        self.store = store
        self.root_dir = Path(root_dir) if root_dir else self.base_cfg_path.parent

    def load_historical_inputs(
        self,
        cfg: BacktestRunConfig,
    ) -> tuple[
        int,
        dict[str, SymbolSpec],
        dict[tuple[str, str], list[Bar]],
        dict[str, dict[str, np.ndarray]],
        list[dict[str, Any]],
        bool,
        dict[str, Any],
    ]:
        cfg.validate()
        base_cfg = load_config(self.base_cfg_path)
        cov: CoverageReport = self.warehouse.get_cached_coverage(recompute_if_empty=True)
        active_syms = cfg.active_symbols()

        # Mapear cobertura real desde cov.items
        cov_by_ak = {(it["asset"], it["kind"]): it for it in cov.items}

        # Determinar inicio de calentamiento real sin salir del historial disponible
        desired_warmup = int(cfg.start_utc) - int(cfg.warmup_days) * 86400
        avail_starts = [
            int(cov_by_ak[(sym, "M5")]["earliest_utc"])
            for sym in active_syms
            if (sym, "M5") in cov_by_ak and cov_by_ak[(sym, "M5")].get("earliest_utc")
        ]
        warmup_start = max([desired_warmup] + avail_starts) if avail_starts else desired_warmup
        warmup_start = min(warmup_start, int(cfg.start_utc))

        # Cargar especificaciones de instrumentos (desde specs persistidas, fallback determinista si solo test)
        specs: dict[str, SymbolSpec] = {}
        defaults = {
            "XAUUSD": (2, 0.01, 100.0),
            "NAS100": (2, 0.01, 1.0),
        }
        for sym in ("XAUUSD", "NAS100"):
            raw_wrap = cov.specs.get(sym) or {}
            raw_spec = raw_wrap.get("spec") if isinstance(raw_wrap, dict) else None
            if raw_spec:
                tv = float(raw_spec["trade_tick_value"])
                specs[sym] = SymbolSpec(
                    symbol=sym,
                    broker_symbol=str(raw_spec.get("broker_symbol") or sym),
                    digits=int(raw_spec["digits"]),
                    point=float(raw_spec["point"]),
                    trade_tick_size=float(raw_spec["trade_tick_size"]),
                    trade_tick_value=tv,
                    trade_tick_value_profit=float(raw_spec.get("trade_tick_value_profit") or tv),
                    trade_tick_value_loss=float(raw_spec.get("trade_tick_value_loss") or tv),
                    trade_contract_size=float(raw_spec["trade_contract_size"]),
                    volume_min=float(raw_spec["volume_min"]),
                    volume_max=float(raw_spec["volume_max"]),
                    volume_step=float(raw_spec["volume_step"]),
                    trade_stops_level=int(raw_spec.get("trade_stops_level") or 0),
                    trade_freeze_level=int(raw_spec.get("trade_freeze_level") or 0),
                    trade_mode=int(raw_spec.get("trade_mode") or 4),
                    filling_mode=int(raw_spec.get("filling_mode") or 2),
                    swap_long=float(raw_spec.get("swap_long") or 0.0),
                    swap_short=float(raw_spec.get("swap_short") or 0.0),
                    swap_mode=int(raw_spec.get("swap_mode") or 0),
                    currency_profit=str(raw_spec.get("currency_profit") or "USD"),
                )
            else:
                d, ts, cs = defaults[sym]
                specs[sym] = _default_spec(sym, d, ts, cs)

        # Cargar velas con buffer previo para pivots H1/M15
        bar_fetch_start = warmup_start - 30 * 86400
        bars_by_sym_tf: dict[tuple[str, str], list[Bar]] = {}
        for sym in active_syms:
            for tf in ("H1", "M15", "M5", "M1"):
                f_start = bar_fetch_start if tf in ("H1", "M15") else warmup_start - 3 * 86400
                df = self.warehouse.load_bars_df(sym, tf, f_start, cfg.end_utc)
                bars_by_sym_tf[(sym, tf)] = _df_to_bars(df, sym, tf)
            bars_by_sym_tf[(sym, "H4")] = build_causal_h4_bars(bars_by_sym_tf.get((sym, "H1"), []), cfg.end_utc)

        # Cargar ticks reales Bid/Ask si existen para certificación de alta fidelidad
        ticks_by_sym: dict[str, dict[str, np.ndarray]] = {}
        if cfg.use_ticks_if_available:
            for sym in active_syms:
                tdf = self.warehouse.load_ticks_df(sym, cfg.start_utc - 60, cfg.end_utc + 60, columns=["time_msc", "bid", "ask"])
                if len(tdf) > 0:
                    ticks_by_sym[sym] = {
                        "time_msc": tdf["time_msc"].to_numpy(dtype=np.int64),
                        "bid": tdf["bid"].to_numpy(dtype=np.float64),
                        "ask": tdf["ask"].to_numpy(dtype=np.float64),
                    }

        # Cargar calendario histórico registrado
        cal_events = []
        cal_covered = False
        if cfg.apply_news_filter:
            cal_events = self.warehouse.load_calendar_events(warmup_start - 86400, cfg.end_utc + 86400)
            cal_cov = cov_by_ak.get(("USD_CALENDAR", "CALENDAR")) or {}
            if cal_cov.get("earliest_utc") and cal_cov.get("latest_utc"):
                cal_covered = int(cal_cov["earliest_utc"]) <= cfg.start_utc and int(cal_cov["latest_utc"]) >= cfg.end_utc - 86400
            elif cal_events:
                cal_covered = True

        cov_snap = {
            "joint_high_fidelity_period": cov.joint_high_fidelity_period,
            "joint_m1_bar_period": cov.joint_m1_bar_period,
            "ticks_loaded_symbols": list(ticks_by_sym.keys()),
            "calendar_covered": cal_covered,
            "calendar_events_in_range": len(cal_events),
        }
        return warmup_start, specs, bars_by_sym_tf, ticks_by_sym, cal_events, cal_covered, cov_snap

    def _build_engine_cfg(self, cfg: BacktestRunConfig, run_db_path: Path, news_covered: bool) -> dict[str, Any]:
        c = json.loads(json.dumps(load_config(self.base_cfg_path)))
        c["operational_mode"] = OperationalMode.MONITOR_ONLY.value  # Durante warmup no opera; pasa a BACKTEST en start_utc
        c["db_path"] = str(run_db_path)
        c["reference_capital_usd"] = float(cfg.initial_capital_usd)
        c["risk"]["max_risk_per_trade_usd"] = float(cfg.risk_per_trade_usd)
        c["risk"]["daily_loss_budget_usd"] = float(cfg.daily_budget_usd)
        c["risk"]["daily_target_usd"] = float(cfg.daily_target_usd)
        c["risk"]["min_net_rr"] = max(4.0, float(cfg.min_rr))
        c["risk"]["max_simultaneous_exposure_usd"] = float(cfg.risk_per_trade_usd) * 3.0
        if "strategy_smc" in c and isinstance(c["strategy_smc"], dict):
            c["strategy_smc"]["min_net_rr"] = max(2.0, float(cfg.min_rr))
        for mod_id in list(c.get("modalities", {}).keys()):
            c["modalities"][mod_id]["enabled"] = mod_id in cfg.modalities
        if not cfg.apply_news_filter:
            c["news"]["block_when_calendar_unavailable"] = False
        elif not news_covered:
            c["news"]["block_when_calendar_unavailable"] = False
        validate_config(c)
        return c

    def _seed_historical_calendar(
        self,
        db: Database,
        cal_events: list[dict[str, Any]],
        warmup_start: int,
        end_utc: int,
        apply_news_filter: bool,
        cal_covered: bool,
        cfg: dict[str, Any],
    ) -> None:
        if not apply_news_filter:
            end_iso = datetime.fromtimestamp(end_utc + 60, tz=UTC).isoformat()
            with db.transaction(immediate=True) as conn:
                conn.execute("DELETE FROM news_events")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO news_health(
                        id, source, status, last_attempt_utc, last_success_utc,
                        coverage_start_utc, coverage_end_utc, event_count, detail
                    ) VALUES(1, 'FILTER_DISABLED', 'OK', ?, ?, ?, ?, 0, 'Filtro de noticias deshabilitado en corrida de backtest')
                    """,
                    (end_iso, end_iso, int(warmup_start) - 86400, int(end_utc) + 86400),
                )
            return
        before_s = int(cfg["news"]["block_before_minutes"]) * 60
        after_s = int(cfg["news"]["block_after_minutes"]) * 60
        end_iso = datetime.fromtimestamp(end_utc + 60, tz=UTC).isoformat()
        with db.transaction(immediate=True) as conn:
            conn.execute("DELETE FROM news_events")
            for ev in cal_events:
                ev_ts = int(ev["event_utc"])
                conn.execute(
                    """
                    INSERT OR REPLACE INTO news_events(
                        event_id, title, currency, impact, event_utc, block_start_utc, block_end_utc,
                        source, forecast, previous, fetched_utc
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(ev["event_id"]),
                        str(ev["title"]),
                        str(ev.get("currency") or "USD"),
                        str(ev.get("impact") or "Low"),
                        ev_ts,
                        int(ev.get("block_start_utc") or (ev_ts - before_s)),
                        int(ev.get("block_end_utc") or (ev_ts + after_s)),
                        str(ev.get("source") or "HIST_WAREHOUSE"),
                        str(ev.get("forecast") or ""),
                        str(ev.get("previous") or ""),
                        end_iso,
                    ),
                )
            if cal_covered or cal_events:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO news_health(
                        id, source, status, last_attempt_utc, last_success_utc,
                        coverage_start_utc, coverage_end_utc, event_count, detail
                    ) VALUES(1, 'HIST_WAREHOUSE', 'OK', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        end_iso,
                        end_iso,
                        warmup_start - 86400,
                        end_utc + 86400,
                        len(cal_events),
                        f"Calendario histórico verificado ({len(cal_events)} eventos)",
                    ),
                )

    @staticmethod
    def _collect_perf_breakdown(
        engine: NanoLiquidityEngine,
        vbroker: VirtualBrokerGateway,
        total_elapsed_s: float,
    ) -> dict[str, Any]:
        db_obj = engine.db
        smc_ns = int(engine.perf_stats.get("smc_engine_ns", 0))
        pend_ns = int(engine.perf_stats.get("pending_orders_ns", 0))
        persist_ns = int(engine.perf_stats.get("persist_smc_ns", 0))
        htf_ns = int(engine.smc_engine.perf_stats.get("htf_structures_ns", 0))
        zone_ns = int(engine.smc_engine.perf_stats.get("zone_updates_ns", 0))
        sql_ns = int(getattr(db_obj, "sql_time_ns", 0))
        tick_ns = int(vbroker.perf_stats.get("tick_processing_ns", 0))
        limit_step_ns = int(vbroker.perf_stats.get("limit_step_ns", 0))
        pw_ns = int(vbroker.perf_stats.get("price_watch_ns", 0))
        return {
            "total_elapsed_ms": round(total_elapsed_s * 1000.0, 2),
            "smc_engine_ms": round(smc_ns / 1e6, 2),
            "sqlite_queries_ms": round(sql_ns / 1e6, 2),
            "sqlite_query_count": int(getattr(db_obj, "sql_query_count", 0)),
            "sqlite_tx_count": int(getattr(db_obj, "sql_tx_count", 0)),
            "htf_structures_ms": round(htf_ns / 1e6, 2),
            "zone_updates_ms": round(zone_ns / 1e6, 2),
            "persist_smc_ms": round(persist_ns / 1e6, 2),
            "tick_processing_ms": round(tick_ns / 1e6, 2),
            "pending_orders_ms": round((pend_ns + limit_step_ns + pw_ns) / 1e6, 2),
            "limit_step_ms": round(limit_step_ns / 1e6, 2),
            "price_watch_ms": round(pw_ns / 1e6, 2),
        }

    def run(
        self,
        cfg: BacktestRunConfig,
        run_id: str | None = None,
        resume: bool = False,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Ejecuta o reanuda una corrida completa de backtest de forma determinista y aislada."""
        cfg.validate()
        code_manifest = compute_code_manifest(self.root_dir)
        warmup_start, specs, bars_by_sym_tf, ticks_by_sym, cal_events, cal_covered, cov_snap = self.load_historical_inputs(cfg)

        if run_id is None or self.store.get_run(run_id) is None:
            run_id = self.store.create_run(cfg, code_manifest, cov_snap, warmup_start, run_id=run_id)

        run_row = self.store.get_run(run_id)
        if run_row is None:
            raise ValueError(f"Corrida no encontrada: {run_id}")

        run_dir = self.store.root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        report_path, run_db_path = _resolve_run_files(self.store, run_row)
        ckpt_path = run_dir / "checkpoint.pkl"
        run_db_ckpt_path = run_dir / "run.sqlite3.ckpt"
        diag_path = run_dir / "error_diagnostic.json"

        # Construir planificador cronológico común (cierres M1/M5/M15/H1 + sesiones/ORB/rollover/SMC/noticias + llegadas diferidas)
        active_syms = cfg.active_symbols()
        m1_closes_set: set[int] = set()
        m5_bars_by_sym: dict[str, list[Bar]] = {}
        for sym in active_syms:
            m5_bars_by_sym[sym] = bars_by_sym_tf.get((sym, "M5"), [])
            for b in bars_by_sym_tf.get((sym, "M1"), []):
                if warmup_start <= b.close_time <= cfg.end_utc:
                    m1_closes_set.add(int(b.close_time))
        if cfg.start_utc > warmup_start:
            m1_closes_set.add(int(cfg.start_utc))
        m1_closes_set.add(int(cfg.end_utc))
        timeline = sorted(m1_closes_set)
        if len(timeline) < 2:
            self.store.update_run(
                run_id,
                status="FAILED",
                phase="ERROR_DATOS",
                error_message="No hay suficientes velas históricas M1 en el rango solicitado",
                finished_utc=datetime.now(tz=UTC).isoformat(),
            )
            raise RuntimeError("No hay suficientes velas históricas M1 en el rango solicitado")

        cal_hol_dates: set[date] = set()
        for ev in (cal_events or []):
            t_low = str(ev.get("title") or "").lower()
            if any(k in t_low for k in ("holiday", "early close", "thanksgiving", "labor day", "christmas", "good friday", "independence day", "memorial day", "juneteenth", "new year")):
                ts_ev = int(ev.get("event_utc") or 0)
                if ts_ev > 0:
                    cal_hol_dates.add(datetime.fromtimestamp(ts_ev, tz=UTC).astimezone(TZ_NY).date())

        base_cfg_full = load_config(self.base_cfg_path)
        base_orb_end = str(base_cfg_full.get("strategy_orb", {}).get("entry_end_ny", "16:00"))
        base_smc_end = str((base_cfg_full.get("strategy_smc") or {}).get("nas100_entry_end_ny", "16:00"))
        base_wc_cfg = dict(base_cfg_full.get("weekly_close") or {})

        planner = ChronologicalEventPlanner(float(timeline[0]), float(cfg.end_utc), [float(x) for x in timeline])
        planner.schedule_bar_closes(bars_by_sym_tf, warmup_start, cfg.end_utc)
        planner.schedule_session_and_rollover_boundaries(
            warmup_start,
            cfg.end_utc,
            orb_end_ny=base_orb_end,
            calendar_holidays=cal_hol_dates,
            smc_end_ny=base_smc_end,
            weekly_close_cfg=base_wc_cfg,
        )
        if cfg.apply_news_filter and cal_events:
            planner.schedule_news_boundaries(cal_events, warmup_start, cfg.end_utc)

        total_events = planner.remaining_approx

        # Auditoría estricta antes de reanudar checkpoint
        start_idx = 0
        resume_after_utc: float | None = None
        equity_curve: list[dict[str, Any]] = []
        elapsed_prior = float(run_row.get("elapsed_seconds") or 0.0)
        vbroker_state: dict[str, Any] | None = None
        engine_ckpt: dict[str, Any] | None = None
        if resume:
            rec_audit = audit_run_recovery(self.store, run_id)
            if not rec_audit.get("recoverable"):
                reasons = "; ".join(rec_audit.get("reasons") or ["Estado inconsistente con ejecución ininterrumpida"])
                raise RuntimeError(f"Recuperación segura rechazada para {run_id}: {reasons}. Requiere reinicio.")
            self.store.clear_pause(run_id)
            with ckpt_path.open("rb") as fh:
                ck = pickle.load(fh)
            start_idx = int(ck["next_idx"])
            resume_after_utc = float(ck.get("last_t_utc", timeline[min(start_idx, len(timeline) - 1)]))
            equity_curve = list(ck["equity_curve"])
            vbroker_state = ck["vbroker_state"]
            engine_ckpt = ck["engine_state"]
            if ck.get("planner_state"):
                planner.restore_state(ck["planner_state"])
            if run_db_ckpt_path.exists():
                for side_sfx in ("-wal", "-shm"):
                    sp = Path(str(run_db_path) + side_sfx)
                    if sp.exists():
                        sp.unlink()
                shutil.copy2(run_db_ckpt_path, run_db_path)
            initial_ts = float(resume_after_utc)
        else:
            initial_ts = float(timeline[0])

        self.store.update_run(
            run_id,
            status="RUNNING",
            phase="SIMULANDO_WARMUP" if cfg.start_utc > warmup_start else "SIMULANDO",
            started_utc=run_row.get("started_utc") or datetime.now(tz=UTC).isoformat(),
            total_events=total_events,
            error_message="",
            error_traceback="",
        )

        clock = VirtualClock(initial_ts)
        vb_cfg = VirtualBrokerConfig(
            initial_balance_usd=float(cfg.initial_capital_usd),
            latency_ms=int(cfg.latency_ms),
            extra_slippage_ticks=int(cfg.extra_slippage_ticks),
            commission_round_trip_per_lot=dict(cfg.commission_round_trip_per_lot),
            enforce_tick_verification=bool(cfg.use_ticks_if_available),
        )
        vbroker = VirtualBrokerGateway(clock, specs, bars_by_sym_tf, ticks_by_sym=ticks_by_sym, vb_cfg=vb_cfg)
        engine_cfg = self._build_engine_cfg(cfg, run_db_path, cal_covered)
        engine = NanoLiquidityEngine(
            self.base_cfg_path,
            gw=vbroker,
            demo_orders_authorized=False,
            clock=clock,
            persist_live_state=False,
            cfg_override=engine_cfg,
        )

        if vbroker_state is not None and engine_ckpt is not None:
            vbroker.restore_state(vbroker_state)
            engine.expected_account_key = "Pepperstone-VirtualBacktest:99999999"
            engine._load_persisted_levels()
            engine.calendar.invalidate_cache()
            engine.last_calendar_refresh_utc = int(resume_after_utc or timeline[0])
            engine.gold_engine.active_setups = engine_ckpt["gold_active_setups"]
            engine.gold_engine.consumed_level_ids = engine_ckpt["gold_consumed_level_ids"]
            engine.gold_engine.emitted_shared_keys = engine_ckpt["gold_emitted_shared_keys"]
            engine.gold_engine.last_m1_time = engine_ckpt.get("gold_last_m1_time", 0)
            engine.gold_engine.last_m5_time = engine_ckpt["gold_last_m5_time"]
            engine.orb_engine.ranges_by_date = engine_ckpt["orb_ranges_by_date"]
            engine.orb_engine.active_setups = engine_ckpt["orb_active_setups"]
            engine.orb_engine.consumed_breakout_bars = engine_ckpt["orb_consumed_breakout_bars"]
            engine.orb_engine.rearm_ready = engine_ckpt.get("orb_rearm_ready", {})
            engine.orb_engine.last_m5_time = engine_ckpt["orb_last_m5_time"]
            if "smc_active_setups" in engine_ckpt:
                engine.smc_engine.active_setups = engine_ckpt["smc_active_setups"]
                engine.smc_engine.consumed_level_ids = engine_ckpt["smc_consumed_level_ids"]
                engine.smc_engine.consumed_break_ids = engine_ckpt["smc_consumed_break_ids"]
                engine.smc_engine.emitted_shared_keys = engine_ckpt["smc_emitted_shared_keys"]
                engine.smc_engine.zones_by_sym = engine_ckpt["smc_zones_by_sym"]
                engine.smc_engine.last_m5_time = engine_ckpt["smc_last_m5_time"]
            engine._mixed_smc_levels = engine_ckpt.get("mixed_smc_levels", {"XAUUSD": {}, "NAS100": {}})
            engine._last_persisted_bar = engine_ckpt["last_persisted_bar"]
            engine._last_or_status_persisted = engine_ckpt["last_or_status_persisted"]
            engine._cycle_count = engine_ckpt["cycle_count"]
            engine._persisted_zone_sig = dict(engine_ckpt.get("persisted_zone_sig") or {})
            engine._persisted_setup_sig = dict(engine_ckpt.get("persisted_setup_sig") or {})
            engine._persisted_smc_events = set(engine_ckpt.get("persisted_smc_events") or ())
            engine._watches_cache_seq = -1
        else:
            self._seed_historical_calendar(
                engine.db,
                cal_events,
                warmup_start,
                cfg.end_utc,
                cfg.apply_news_filter,
                cal_covered,
                engine_cfg,
            )
            engine.startup(now_utc=timeline[0])
            equity_curve.append(
                {
                    "time_utc": int(cfg.start_utc),
                    "balance": round(vbroker.balance, 2),
                    "equity": round(vbroker.balance, 2),
                }
            )

        t0 = time.perf_counter()
        last_ui_report = t0
        last_closed_deals = len([d for d in vbroker.deals if d.entry == 1])
        ckpt_step = max(100, int(cfg.checkpoint_interval_events or 2000))
        cfg_hash = hashlib.sha256(json.dumps(asdict(cfg), sort_keys=True, default=str).encode("utf-8")).hexdigest()
        idx = start_idx
        cur_t = float(initial_ts)
        cur_ev_kinds: list[str] = []

        try:
            while planner.has_next():
                t, ev_kinds = planner.pop_next_timestamp()
                if resume_after_utc is not None and t <= resume_after_utc + 1e-9:
                    continue
                cur_t = float(t)
                cur_ev_kinds = list(ev_kinds)
                t_sec = int(cur_t)
                if cur_t >= cfg.start_utc and engine.cfg["operational_mode"] != OperationalMode.BACKTEST.value:
                    engine.cfg["operational_mode"] = OperationalMode.BACKTEST.value

                # En bordes efectivos (noticias/cierre semanal/fin ventana):
                # 1) Avanzar broker estrictamente antes de t (t - 0.001) sin fijar aún clock futuro ni correr run_once futuro.
                # 2) Mover clock hacia adelante a t y evaluar solo cancelaciones de borde efectivas en t.
                # 3) Sincronizar vbroker.advance_to(t) + clock=t y ejecutar engine.run_once(t_sec).
                boundary_cancel = any(k in ("NEWS_BLOCK_START", "WEEKLY_CLOSE", "ORB_CUTOFF", "SMC_WINDOW_END") for k in ev_kinds)
                if boundary_cancel and engine.get_active_limit_watches():
                    t_pre = cur_t - 0.001
                    if t_pre > vbroker._last_advance_utc + 1e-9:
                        vbroker.advance_to(t_pre)
                    if cur_t > clock.now_utc() + 1e-12:
                        clock.set_time(cur_t)
                    engine.process_boundary_limit_cancellations(t_sec)

                vbroker.advance_to(cur_t)
                engine.run_once(t_sec)

                # Si se encoló orden/cancelación diferida por latencia o existe vigilancia de orden LIMIT, despertar en instante exacto
                next_pend = vbroker.next_pending_arrival_utc()
                if next_pend is not None and next_pend > cur_t + 1e-6:
                    planner.push(next_pend, "PENDING_ARRIVAL")
                watches = engine.get_active_limit_watches()
                if watches:
                    nxt_t = planner.peek_next_timestamp()
                    horizon = float(nxt_t) if nxt_t is not None else float(cfg.end_utc)
                    watch_u = vbroker.next_price_watch_utc(watches, horizon)
                    if watch_u is not None and watch_u >= cur_t - 1e-9:
                        planner.push(watch_u, "PRICE_WATCH")

                # Registrar punto de equity ante cierres o muestreo horario en fase activa
                closed_deals_now = len([d for d in vbroker.deals if d.entry == 1])
                if cur_t >= cfg.start_utc and (closed_deals_now != last_closed_deals or idx % 60 == 0 or t_sec >= cfg.end_utc):
                    eq_now, _ = vbroker._compute_equity_and_margin()
                    equity_curve.append({"time_utc": t_sec, "balance": round(vbroker.balance, 2), "equity": round(eq_now, 2)})
                    last_closed_deals = closed_deals_now

                # Sondeo periódico de pausa/cancelación y guardado de checkpoints consistentes
                idx += 1
                should_check = (idx % 200 == 0) or (not planner.has_next())
                if should_check:
                    pause_req, cancel_req = self.store.get_flags(run_id)
                    elapsed_now = elapsed_prior + (time.perf_counter() - t0)
                    phase = "SIMULANDO" if cur_t >= cfg.start_utc else "SIMULANDO_WARMUP"

                    if cancel_req:
                        perf_now = self._collect_perf_breakdown(engine, vbroker, elapsed_now)
                        self.store.update_run(
                            run_id,
                            status="CANCELLED",
                            phase="CANCELADO",
                            processed_events=idx,
                            current_utc=t_sec,
                            closed_trades=closed_deals_now,
                            elapsed_seconds=round(elapsed_now, 3),
                            events_per_second=round((idx - start_idx) / max(0.001, time.perf_counter() - t0), 1),
                            perf_stats_json=json.dumps(perf_now, ensure_ascii=False),
                            finished_utc=datetime.now(tz=UTC).isoformat(),
                        )
                        return {"run_id": run_id, "status": "CANCELLED", "processed_events": idx, "total_events": max(total_events, idx)}

                    if pause_req or (idx > start_idx and (idx - start_idx) % ckpt_step == 0):
                        self._save_checkpoint(
                            ckpt_path,
                            idx,
                            cur_t,
                            equity_curve,
                            vbroker,
                            engine,
                            planner=planner,
                            db_ckpt_path=run_db_ckpt_path,
                            config_hash=cfg_hash,
                        )
                        perf_now = self._collect_perf_breakdown(engine, vbroker, elapsed_now)
                        self.store.update_run(
                            run_id,
                            checkpoint_utc=t_sec,
                            processed_events=idx,
                            current_utc=t_sec,
                            closed_trades=closed_deals_now,
                            elapsed_seconds=round(elapsed_now, 3),
                            events_per_second=round((idx - start_idx) / max(0.001, time.perf_counter() - t0), 1),
                            perf_stats_json=json.dumps(perf_now, ensure_ascii=False),
                        )
                        if pause_req:
                            self.store.update_run(run_id, status="PAUSED", phase="PAUSADO")
                            return {
                                "run_id": run_id,
                                "status": "PAUSED",
                                "processed_events": idx,
                                "total_events": max(total_events, idx),
                                "checkpoint_utc": t_sec,
                            }

                    if (time.perf_counter() - last_ui_report) >= 0.4:
                        last_ui_report = time.perf_counter()
                        self.store.update_run(
                            run_id,
                            phase=phase,
                            processed_events=idx,
                            current_utc=t_sec,
                            closed_trades=closed_deals_now,
                            elapsed_seconds=round(elapsed_now, 3),
                            events_per_second=round((idx - start_idx) / max(0.001, last_ui_report - t0), 1),
                        )
                        if progress_cb:
                            progress_cb(
                                {
                                    "run_id": run_id,
                                    "processed_events": idx,
                                    "total_events": max(total_events, idx),
                                    "current_utc": t_sec,
                                    "closed_trades": closed_deals_now,
                                }
                            )

            total_events = max(total_events, idx)
            elapsed_total = elapsed_prior + (time.perf_counter() - t0)
            perf_breakdown = self._collect_perf_breakdown(engine, vbroker, elapsed_total)
            report = compute_backtest_report(
                run_id=run_id,
                cfg=cfg,
                db=engine.db,
                vbroker=vbroker,
                equity_curve=equity_curve,
                m5_bars_by_sym=m5_bars_by_sym,
                warmup_start_utc=warmup_start,
                elapsed_seconds=elapsed_total,
                processed_events=total_events,
                code_manifest=code_manifest,
                news_events_loaded=len(cal_events),
                calendar_covered=cal_covered,
            )
            report["performance_breakdown"] = perf_breakdown
            tmp_rep = report_path.with_suffix(".tmp")
            tmp_rep.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            os.replace(tmp_rep, report_path)

            for p_clean in (ckpt_path, run_db_ckpt_path):
                if p_clean.exists():
                    try:
                        p_clean.unlink()
                    except OSError:
                        pass

            self.store.update_run(
                run_id,
                status="COMPLETED",
                phase="COMPLETADO",
                processed_events=total_events,
                current_utc=cfg.end_utc,
                closed_trades=int(report["summary"]["closed_count"]),
                elapsed_seconds=round(elapsed_total, 3),
                events_per_second=report["summary"]["events_per_second"],
                metrics_json=json.dumps(report["summary"], ensure_ascii=False),
                perf_stats_json=json.dumps(perf_breakdown, ensure_ascii=False),
                finished_utc=datetime.now(tz=UTC).isoformat(),
            )
            return {"run_id": run_id, "status": "COMPLETED", "report": report}
        except Exception as exc:
            now_fail_dt = datetime.now(tz=UTC)
            elapsed_fail = elapsed_prior + (time.perf_counter() - t0)
            tb_txt = traceback.format_exc()
            closed_fail = len([d for d in vbroker.deals if d.entry == 1])
            perf_fail = self._collect_perf_breakdown(engine, vbroker, elapsed_fail)
            try:
                db_open_pos = engine.db.query_all("SELECT position_id, modality, symbol, direction, volume, entry_price, sl_current, tp_current, open_time_utc, status FROM positions ORDER BY rowid DESC LIMIT 25")
                db_orders = engine.db.query_all("SELECT order_ticket, order_kind, modality, symbol, direction, requested_price, sl_price, tp_price, state, created_utc, updated_utc FROM orders ORDER BY rowid DESC LIMIT 25")
            except Exception:
                db_open_pos, db_orders = [], []
            diag_payload = {
                "run_id": run_id,
                "engine_version": ENGINE_VERSION,
                "error_message": str(exc),
                "traceback": tb_txt,
                "failed_at_utc": now_fail_dt.isoformat(),
                "failed_at_arg": now_fail_dt.astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART"),
                "processed_events": int(idx),
                "total_events": int(max(total_events, idx)),
                "last_event": {
                    "ts_utc": float(cur_t),
                    "ts_arg": datetime.fromtimestamp(float(cur_t), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " ART",
                    "kinds": list(cur_ev_kinds),
                },
                "pending_events": {
                    "remaining_approx": int(planner.remaining_approx),
                    "next_events": planner.peek_pending_events(12),
                },
                "clock_and_broker": {
                    "virtual_clock_utc": float(clock.now_utc()),
                    "vbroker_last_advance_utc": float(vbroker._last_advance_utc),
                    "vbroker_last_advance_msc": int(vbroker._last_advance_msc),
                    "vbroker_balance": float(vbroker.balance),
                    "tick_step_cap": {str(k): list(v) for k, v in vbroker._tick_step_cap.items()},
                },
                "positions_and_orders": {
                    "vbroker_open_positions": [vars(p).copy() for p in vbroker.positions],
                    "vbroker_limit_orders": [vars(o).copy() for o in vbroker.limit_orders],
                    "vbroker_pending_orders": [vars(o).copy() for o in vbroker.pending_orders],
                    "vbroker_pending_cancels": [vars(c).copy() for c in vbroker.pending_cancels],
                    "db_positions_recent": db_open_pos,
                    "db_orders_recent": db_orders,
                },
                "performance_breakdown": perf_fail,
            }
            try:
                tmp_diag = diag_path.with_suffix(".tmp")
                tmp_diag.write_text(json.dumps(diag_payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                os.replace(tmp_diag, diag_path)
            except Exception:
                pass
            self.store.update_run(
                run_id,
                status="FAILED",
                phase="ERROR",
                processed_events=int(idx),
                current_utc=int(cur_t),
                closed_trades=int(closed_fail),
                elapsed_seconds=round(elapsed_fail, 3),
                events_per_second=round((idx - start_idx) / max(0.001, elapsed_fail), 1),
                error_message=str(exc),
                error_traceback=tb_txt,
                error_diagnostics_json=json.dumps(diag_payload, ensure_ascii=False, default=str),
                perf_stats_json=json.dumps(perf_fail, ensure_ascii=False),
                finished_utc=now_fail_dt.isoformat(),
            )
            raise
        finally:
            engine.db.close()

    @staticmethod
    def _save_checkpoint(
        ckpt_path: Path,
        next_idx: int,
        last_t_utc: float,
        equity_curve: list[dict[str, Any]],
        vbroker: VirtualBrokerGateway,
        engine: NanoLiquidityEngine,
        *,
        planner: ChronologicalEventPlanner | None = None,
        db_ckpt_path: Path | None = None,
        config_hash: str = "",
    ) -> None:
        if db_ckpt_path is not None:
            engine.db.backup_to(db_ckpt_path)
        payload = {
            "checkpoint_format": 2,
            "engine_version": ENGINE_VERSION,
            "config_hash": config_hash,
            "has_db_backup": bool(db_ckpt_path is not None),
            "next_idx": int(next_idx),
            "last_t_utc": float(last_t_utc),
            "equity_curve": equity_curve,
            "planner_state": planner.export_state() if planner is not None else None,
            "vbroker_state": vbroker.export_state(),
            "engine_state": {
                "gold_active_setups": engine.gold_engine.active_setups,
                "gold_consumed_level_ids": engine.gold_engine.consumed_level_ids,
                "gold_emitted_shared_keys": engine.gold_engine.emitted_shared_keys,
                "gold_last_m1_time": engine.gold_engine.last_m1_time,
                "gold_last_m5_time": engine.gold_engine.last_m5_time,
                "orb_ranges_by_date": engine.orb_engine.ranges_by_date,
                "orb_active_setups": engine.orb_engine.active_setups,
                "orb_consumed_breakout_bars": engine.orb_engine.consumed_breakout_bars,
                "orb_rearm_ready": engine.orb_engine.rearm_ready,
                "orb_last_m5_time": engine.orb_engine.last_m5_time,
                "smc_active_setups": engine.smc_engine.active_setups,
                "smc_consumed_level_ids": engine.smc_engine.consumed_level_ids,
                "smc_consumed_break_ids": engine.smc_engine.consumed_break_ids,
                "smc_emitted_shared_keys": engine.smc_engine.emitted_shared_keys,
                "smc_zones_by_sym": engine.smc_engine.zones_by_sym,
                "smc_last_m5_time": engine.smc_engine.last_m5_time,
                "mixed_smc_levels": engine._mixed_smc_levels,
                "last_persisted_bar": engine._last_persisted_bar,
                "last_or_status_persisted": engine._last_or_status_persisted,
                "cycle_count": engine._cycle_count,
                "persisted_zone_sig": dict(getattr(engine, "_persisted_zone_sig", {})),
                "persisted_setup_sig": dict(getattr(engine, "_persisted_setup_sig", {})),
                "persisted_smc_events": set(getattr(engine, "_persisted_smc_events", ())),
            },
        }
        tmp = ckpt_path.with_suffix(".tmp")
        with tmp.open("wb") as fh:
            pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, ckpt_path)


def _resolve_run_files(store: BacktestStore, row: dict[str, Any]) -> tuple[Path, Path]:
    """Resuelve report.json y run.sqlite3 de manera independiente del directorio de trabajo actual."""
    rid = str(row["run_id"])
    rp = Path(row["report_path"])
    dp = Path(row["db_path"])
    cand_rp = store.root / rid / "report.json"
    cand_dp = store.root / rid / "run.sqlite3"
    if cand_rp.exists():
        rp = cand_rp
    elif not rp.is_absolute():
        rp = store.root.parent.parent / rp
    if cand_dp.exists():
        dp = cand_dp
    elif not dp.is_absolute():
        dp = store.root.parent.parent / dp
    return rp, dp


def audit_run_recovery(store: BacktestStore, run_id: str) -> dict[str, Any]:
    """Audita compatibilidad y coherencia entre checkpoint.pkl, run.sqlite3, motor, broker y configuración."""
    row = store.get_run(run_id)
    if row is None:
        return {"run_id": run_id, "recoverable": False, "requires_restart": True, "reasons": ["Corrida no encontrada en el índice"]}

    run_dir = store.root / run_id
    ckpt_path = run_dir / "checkpoint.pkl"
    db_ckpt_path = run_dir / "run.sqlite3.ckpt"
    _, dp = _resolve_run_files(store, row)
    reasons: list[str] = []

    status = str(row.get("status") or "")
    if status != "PAUSED":
        reasons.append(f"La corrida tiene estado {status} (solo es reanudable un PAUSED consistente)")
    if not ckpt_path.exists():
        reasons.append("No existe checkpoint.pkl")
        return {
            "run_id": run_id,
            "status": status,
            "recoverable": False,
            "requires_restart": True,
            "reasons": reasons,
            "checkpoint_meta": None,
            "db_audit": {},
        }

    with ckpt_path.open("rb") as fh:
        ck = pickle.load(fh)

    ck_fmt = int(ck.get("checkpoint_format") or 1)
    ck_ver = str(ck.get("engine_version") or row.get("engine_version") or "1.0.0")
    ck_idx = int(ck.get("next_idx") or 0)
    ck_ts = float(ck.get("last_t_utc") or 0.0)
    ck_cfg_hash = str(ck.get("config_hash") or "")
    vb_s = ck.get("vbroker_state") or {}
    eng_s = ck.get("engine_state") or {}
    has_planner = bool(ck.get("planner_state"))
    has_db_bkp = bool(ck.get("has_db_backup")) and db_ckpt_path.exists()

    if ck_fmt < 2:
        reasons.append(f"Checkpoint formato legado v{ck_fmt} sin respaldo atómico de run.sqlite3 ni cola dinámica del planificador")
    if not has_db_bkp:
        reasons.append("Falta copia consistente sincronizada run.sqlite3.ckpt del instante del checkpoint")
    if not has_planner:
        reasons.append("El checkpoint no preserva eventos dinámicos pendientes del planificador (PENDING_ARRIVAL / PRICE_WATCH)")
    if ck_ver != ENGINE_VERSION:
        reasons.append(f"Versión de motor distinta: checkpoint V{ck_ver} vs actual V{ENGINE_VERSION}")

    row_cfg = row.get("config") or {}
    if row_cfg and ck_cfg_hash:
        expected_hash = hashlib.sha256(json.dumps(row_cfg, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        if ck_cfg_hash != expected_hash:
            reasons.append("Hash de configuración de la corrida difiere del checkpoint")

    db_audit: dict[str, Any] = {"db_exists": dp.exists()}
    if dp.exists():
        ro_db = Database(dp, read_only=True)
        try:
            pos_cnt = int((ro_db.query_one("SELECT COUNT(*) AS n FROM positions") or {}).get("n") or 0)
            ord_cnt = int((ro_db.query_one("SELECT COUNT(*) AS n FROM orders") or {}).get("n") or 0)
            placed_cnt = int((ro_db.query_one("SELECT COUNT(*) AS n FROM orders WHERE order_kind='LIMIT' AND state='PLACED'") or {}).get("n") or 0)
            open_cnt = int((ro_db.query_one("SELECT COUNT(*) AS n FROM positions WHERE status='OPEN'") or {}).get("n") or 0)
            def _ts_any(val: Any) -> int:
                if val is None or val == "":
                    return 0
                try:
                    return int(float(val))
                except Exception:
                    try:
                        return int(datetime.fromisoformat(str(val)).timestamp())
                    except Exception:
                        return 0

            max_pos_open = int((ro_db.query_one("SELECT MAX(open_time_utc) AS m FROM positions") or {}).get("m") or 0)
            max_pos_close = int((ro_db.query_one("SELECT MAX(close_time_utc) AS m FROM positions") or {}).get("m") or 0)
            max_sig_ts = max((_ts_any(r.get("ts_utc")) for r in ro_db.query_all("SELECT ts_utc FROM signals")), default=0)
            post_pos = int((ro_db.query_one("SELECT COUNT(*) AS n FROM positions WHERE open_time_utc > ? OR close_time_utc > ?", (ck_ts, ck_ts)) or {}).get("n") or 0)
            post_sig = sum(1 for r in ro_db.query_all("SELECT ts_utc FROM signals") if _ts_any(r.get("ts_utc")) > ck_ts + 1e-6)
            ck_limit_cnt = len(vb_s.get("limit_orders") or [])
            ck_open_cnt = len(vb_s.get("positions") or [])
            db_audit = {
                "db_exists": True,
                "positions_count": pos_cnt,
                "orders_count": ord_cnt,
                "db_open_positions": open_cnt,
                "db_placed_limits": placed_cnt,
                "vbroker_open_positions": ck_open_cnt,
                "vbroker_placed_limits": ck_limit_cnt,
                "max_pos_open_utc": max_pos_open,
                "max_pos_close_utc": max_pos_close,
                "max_signal_ts_utc": max_sig_ts,
                "post_checkpoint_positions": post_pos,
                "post_checkpoint_signals": post_sig,
            }
            if post_pos > 0 or post_sig > 0:
                reasons.append(f"run.sqlite3 contiene registros posteriores al checkpoint (posiciones={post_pos}, señales={post_sig} > {int(ck_ts)})")
            if open_cnt != ck_open_cnt or placed_cnt != ck_limit_cnt:
                reasons.append(f"Desfase entre run.sqlite3 y checkpoint vbroker (pos DB={open_cnt} vs VB={ck_open_cnt}; limits DB={placed_cnt} vs VB={ck_limit_cnt})")
        finally:
            pass

    return {
        "run_id": run_id,
        "status": status,
        "recoverable": len(reasons) == 0,
        "requires_restart": len(reasons) > 0,
        "reasons": reasons,
        "checkpoint_meta": {
            "format": ck_fmt,
            "engine_version": ck_ver,
            "next_idx": ck_idx,
            "last_t_utc": ck_ts,
            "last_t_arg": datetime.fromtimestamp(ck_ts, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART") if ck_ts > 0 else "",
            "vbroker_balance": float(vb_s.get("balance") or 0.0),
            "vbroker_deals_count": len(vb_s.get("deals") or []),
            "smc_active_setups": len(eng_s.get("smc_active_setups") or {}),
            "has_db_backup": has_db_bkp,
            "has_planner_state": has_planner,
        },
        "db_audit": db_audit,
    }


def get_run_error_diagnostic(store: BacktestStore, run_id: str) -> dict[str, Any] | None:
    """Retorna el diagnóstico forense completo de una corrida (actual o histórica fallida)."""
    row = store.get_run(run_id)
    if row is None:
        return None
    run_dir = store.root / run_id
    diag_path = run_dir / "error_diagnostic.json"
    _, dp = _resolve_run_files(store, row)

    diag: dict[str, Any] = {}
    if diag_path.exists():
        try:
            diag = json.loads(diag_path.read_text(encoding="utf-8"))
        except Exception:
            diag = {}
    if not diag and isinstance(row.get("error_diagnostics"), dict) and row["error_diagnostics"]:
        diag = dict(row["error_diagnostics"])

    finished_utc = str(row.get("finished_utc") or row.get("updated_utc") or "")
    failed_arg = ""
    if finished_utc:
        try:
            failed_arg = datetime.fromisoformat(finished_utc).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")
        except Exception:
            failed_arg = ""

    rec_audit = audit_run_recovery(store, run_id)

    if not diag:
        # Construir diagnóstico retrospectivo de solo lectura para corridas históricas fallidas (ej. V1.3.1)
        db_pos: list[dict[str, Any]] = []
        db_ord: list[dict[str, Any]] = []
        if dp.exists():
            ro_db = Database(dp, read_only=True)
            db_pos = ro_db.query_all("SELECT position_id, modality, symbol, direction, volume, entry_price, sl_current, tp_current, open_time_utc, close_time_utc, net_pnl, status FROM positions ORDER BY rowid DESC LIMIT 25")
            db_ord = ro_db.query_all("SELECT order_ticket, order_kind, modality, symbol, direction, requested_price, sl_price, tp_price, state, created_utc, updated_utc FROM orders ORDER BY rowid DESC LIMIT 25")
        diag = {
            "run_id": run_id,
            "engine_version": row.get("engine_version") or "1.0.0",
            "error_message": str(row.get("error_message") or ""),
            "traceback": str(row.get("error_traceback") or "No registrado en versión previa a V1.3.2 (diagnóstico reconstruido desde run.sqlite3 y checkpoint.pkl)."),
            "failed_at_utc": finished_utc,
            "failed_at_arg": failed_arg,
            "processed_events": int(row.get("processed_events") or 0),
            "total_events": int(row.get("total_events") or 0),
            "last_event": {
                "ts_utc": float(row.get("current_utc") or 0),
                "ts_arg": str(row.get("current_arg") or ""),
                "kinds": [],
                "note": "Progreso registrado en último sondeo antes de V1.3.2",
            },
            "pending_events": {"remaining_approx": max(0, int(row.get("total_events") or 0) - int(row.get("processed_events") or 0)), "next_events": []},
            "clock_and_broker": {
                "virtual_clock_utc": float(row.get("current_utc") or 0),
                "checkpoint_meta": rec_audit.get("checkpoint_meta"),
            },
            "positions_and_orders": {
                "db_positions_recent": db_pos,
                "db_orders_recent": db_ord,
            },
            "performance_breakdown": row.get("perf_stats") or {},
        }

    diag.setdefault("run_id", run_id)
    diag.setdefault("error_message", str(row.get("error_message") or ""))
    diag["recovery_audit"] = rec_audit
    diag["run_meta"] = {
        "status": row.get("status"),
        "phase": row.get("phase"),
        "progress_pct": row.get("progress_pct"),
        "processed_events": row.get("processed_events"),
        "total_events": row.get("total_events"),
        "elapsed_seconds": row.get("elapsed_seconds"),
        "events_per_second": row.get("events_per_second"),
        "engine_version": row.get("engine_version"),
    }
    return diag


def load_backtest_report(store: BacktestStore, run_id: str) -> dict[str, Any]:
    row = store.get_run(run_id)
    if row is None:
        raise FileNotFoundError(f"Corrida de backtest no encontrada: {run_id}")
    rp, dp = _resolve_run_files(store, row)
    if rp.exists():
        rep = json.loads(rp.read_text(encoding="utf-8"))
        rep["run_meta"] = row
        ver = str(rep.get("engine_version") or (rep.get("summary") or {}).get("engine_version") or row.get("engine_version") or "1.0.0")
        rep["engine_version"] = ver
        if isinstance(rep.get("summary"), dict):
            rep["summary"].setdefault("engine_version", ver)
        if "excursion_audit" not in rep:
            rep["excursion_audit"] = AccountingService.compute_excursion_audit(rep.get("trades") or [])
        if "extended_breakdowns" not in rep:
            rep["extended_breakdowns"] = AccountingService.compute_extended_breakdowns(rep.get("trades") or [])
        if ("funnel" not in rep or "gold_funnel" not in (rep.get("funnel") or {})) and dp.exists():
            run_db_ro = Database(dp, read_only=True)
            s_utc = (rep.get("summary") or {}).get("start_utc") or (rep.get("config") or {}).get("start_utc")
            rep["funnel"] = AccountingService.compute_funnel_report(run_db_ro, engine_version=ver, active_start_utc=int(s_utc) if s_utc else None)
        return rep
    # Si la corrida aún corre o fue pausada, devolver resumen parcial desde run.sqlite3 (solo lectura)
    run_db = Database(dp, read_only=True)
    open_pos = run_db.query_all("SELECT * FROM positions WHERE status='OPEN' ORDER BY open_time_utc DESC")
    closed_pos = run_db.query_all("SELECT * FROM positions WHERE status='CLOSED' ORDER BY close_time_utc DESC")
    ver = str(row.get("engine_version") or "1.0.0")
    return {
        "engine_version": ver,
        "run_meta": row,
        "summary": row.get("metrics") or {"engine_version": ver},
        "excursion_audit": AccountingService.compute_excursion_audit(closed_pos),
        "funnel": AccountingService.compute_funnel_report(run_db, engine_version=ver),
        "trades": closed_pos,
        "open_positions": open_pos,
        "equity_curve": [],
        "drawdown_curve": [],
        "daily_breakdown": [],
        "monthly_breakdown": [],
    }


def get_backtest_trade_chart(
    warehouse: HistoryWarehouse,
    store: BacktestStore,
    run_id: str,
    position_id: int,
    timeframe: str = "M5",
) -> dict[str, Any]:
    """Reconstruye el gráfico histórico de una operación de backtest sin exposición futura."""
    if timeframe not in ("M1", "M5", "M15", "H1", "H4"):
        raise ValueError("Temporalidad no válida")
    row = store.get_run(run_id)
    if row is None:
        raise FileNotFoundError("Corrida no encontrada")
    _, dp = _resolve_run_files(store, row)
    run_db = Database(dp, read_only=True)
    trade = run_db.query_one("SELECT * FROM positions WHERE position_id=?", (int(position_id),))
    if trade is None:
        raise FileNotFoundError("Operación virtual no encontrada")

    # Navegación entre operaciones anteriores y siguientes del mismo backtest
    all_ids_rows = run_db.query_all("SELECT position_id FROM positions ORDER BY open_time_utc ASC, position_id ASC")
    all_ids = [int(r["position_id"]) for r in all_ids_rows]
    cur_idx = all_ids.index(int(position_id)) if int(position_id) in all_ids else 0
    prev_pid = all_ids[cur_idx - 1] if cur_idx > 0 else None
    next_pid = all_ids[cur_idx + 1] if cur_idx + 1 < len(all_ids) else None

    sym = str(trade["symbol"])
    open_utc = int(trade["open_time_utc"])
    close_utc = int(trade.get("close_time_utc") or open_utc)
    if timeframe in ("H4", "H1", "M15"):
        pre_s, post_s = (72 * 3600, 12 * 3600) if timeframe == "H4" else (24 * 3600, 3 * 3600)
    elif timeframe == "M5":
        pre_s, post_s = 12 * 3600, 2 * 3600
    else:
        pre_s, post_s = 2 * 3600, 3600

    if timeframe == "H4":
        h1_df = warehouse.load_bars_df(sym, "H1", open_utc - pre_s, close_utc + post_s)
        bars_list = build_causal_h4_bars(_df_to_bars(h1_df, sym, "H1"), close_utc + post_s)
    else:
        bars_df = warehouse.load_bars_df(sym, timeframe, open_utc - pre_s, close_utc + post_s)
        bars_list = _df_to_bars(bars_df, sym, timeframe)
    seen_t: set[int] = set()
    bars_payload: list[dict[str, Any]] = []
    for b in sorted(bars_list, key=lambda x: x.open_time):
        ot = int(b.open_time)
        if ot in seen_t:
            continue
        seen_t.add(ot)
        bars_payload.append({"time": ot, "open": b.open, "high": b.high, "low": b.low, "close": b.close})

    levels = run_db.query_all(
        "SELECT * FROM liquidity_levels WHERE symbol=? AND available_from_utc <= ? ORDER BY available_from_utc DESC LIMIT 40",
        (sym, open_utc),
    )
    sessions = run_db.query_all(
        "SELECT * FROM sessions WHERE symbol=? AND start_utc <= ? ORDER BY start_utc DESC LIMIT 12",
        (sym, open_utc),
    )
    pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe=? AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 40",
        (sym, timeframe, open_utc),
    )
    ors = run_db.query_all(
        "SELECT * FROM opening_ranges WHERE symbol=? AND start_utc <= ? ORDER BY start_utc DESC LIMIT 5",
        (sym, open_utc),
    )

    setup_id = str(trade.get("setup_id") or "")
    selected_setup = run_db.query_one("SELECT * FROM setups WHERE setup_id=?", (setup_id,)) if setup_id else None
    transitions = (
        run_db.query_all("SELECT * FROM setup_transitions WHERE setup_id=? ORDER BY id ASC", (setup_id,))
        if setup_id
        else []
    )

    # Extraer timestamp registrado de RETEST_DETECTED únicamente desde transiciones históricas reales
    derived_retest_ts: int | None = None
    for tr in transitions:
        if tr.get("to_state") == "RETEST_DETECTED" and tr.get("ts_utc"):
            try:
                derived_retest_ts = int(datetime.fromisoformat(str(tr["ts_utc"])).astimezone(UTC).timestamp())
            except Exception:
                pass
            break
    if selected_setup is not None:
        selected_setup = dict(selected_setup)
        if derived_retest_ts is not None:
            selected_setup["derived_retest_ts"] = derived_retest_ts

    setups = [selected_setup] if selected_setup is not None else []

    trade_enriched = dict(trade)
    trade_enriched["open_time_arg"] = datetime.fromtimestamp(open_utc, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")
    trade_enriched["close_time_arg"] = (
        datetime.fromtimestamp(close_utc, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")
        if trade.get("close_time_utc")
        else "Abierta"
    )
    risk_usd = float(trade.get("risk_usd") or 0.0)
    trade_enriched["planned_rr"] = float(trade.get("expected_rr") or trade.get("fill_rr") or 0.0)
    trade_enriched["effective_rr"] = round(float(trade.get("net_pnl") or 0.0) / risk_usd, 2) if risk_usd > 0 else 0.0
    trade_enriched["engine_version"] = str(trade.get("engine_version") or (selected_setup or {}).get("engine_version") or row.get("engine_version") or "1.0.0")
    try:
        trade_enriched["milestone_times"] = json.loads(trade.get("milestone_times_json") or "{}")
    except Exception:
        trade_enriched["milestone_times"] = {}
    try:
        trade_enriched["sl_audit"] = json.loads(trade.get("sl_audit_json") or "{}")
    except Exception:
        trade_enriched["sl_audit"] = {}
    m1_pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe='M1' AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 30",
        (sym, open_utc),
    )
    m15_pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe='M15' AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 30",
        (sym, open_utc),
    )
    h1_pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe='H1' AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 20",
        (sym, open_utc),
    )
    try:
        smc_zones = run_db.query_all(
            "SELECT * FROM smc_zones WHERE symbol=? AND available_from_utc <= ? ORDER BY available_from_utc DESC LIMIT 40",
            (sym, close_utc or open_utc),
        )
        smc_events = run_db.query_all(
            "SELECT * FROM smc_events WHERE symbol=? AND confirmed_at_utc <= ? ORDER BY confirmed_at_utc DESC LIMIT 40",
            (sym, close_utc or open_utc),
        )
        smc_orders = run_db.query_all(
            "SELECT * FROM orders WHERE symbol=? AND order_kind='LIMIT' ORDER BY rowid DESC LIMIT 20",
            (sym,),
        )
    except Exception:
        smc_zones, smc_events, smc_orders = [], [], []
    dealing_range_ctx = None
    try:
        sel_ctx = json.loads((selected_setup or {}).get("context_json") or "{}")
        dealing_range_ctx = sel_ctx.get("dealing_range")
    except Exception:
        dealing_range_ctx = None
    levels_enriched: list[dict[str, Any]] = []
    for lv in levels:
        d = dict(lv)
        lp = float(d.get("price") or 0.0)
        d["zone_low"] = float(d["zone_low"]) if d.get("zone_low") is not None else lp
        d["zone_high"] = float(d["zone_high"]) if d.get("zone_high") is not None else lp
        levels_enriched.append(d)

    # Transparencia de anotaciones: distinguir lo registrado vs No disponible sin fabricar nada
    is_orb = (selected_setup or {}).get("engine_type") == "MOTOR_B_ORB" or str(trade["modality"]) == ModalityId.NASDAQ_OPENING_RANGE.value
    stype = str((selected_setup or {}).get("setup_type") or "")
    wick_val = (selected_setup or {}).get("wick_ratio")
    wick_txt = f" ({round(float(wick_val) * 100.0)}% mecha)" if wick_val is not None else ""
    sl_piv_note = str((trade_enriched.get("sl_audit") or {}).get("rule") or "No disponible")
    annotation_audit = {
        "nivel_liquidez": (
            f"{selected_setup.get('source_level_type')} ({selected_setup.get('source_level_price')})"
            if selected_setup and selected_setup.get("source_level_price") is not None
            else "No disponible"
        ),
        "tipo_setup": ("ORB Ruptura" if is_orb else (f"{stype}{wick_txt}" if stype else "LIQUIDITY_SWEEP")),
        "barrido": (
            "No aplica (ORB)"
            if is_orb
            else (
                f"{selected_setup.get('sweep_extreme')} @ {datetime.fromtimestamp(int(selected_setup['sweep_bar_time']), tz=UTC).astimezone(TZ_ARG).strftime('%H:%M ART')}"
                if selected_setup and selected_setup.get("sweep_bar_time")
                else "No disponible"
            )
        ),
        "recuperacion": (
            "No aplica (ORB)"
            if is_orb
            else (
                datetime.fromtimestamp(int(selected_setup["reclaim_bar_time"]), tz=UTC).astimezone(TZ_ARG).strftime("%H:%M ART")
                if selected_setup and selected_setup.get("reclaim_bar_time")
                else "No disponible"
            )
        ),
        "mss_o_ruptura": (
            f"{selected_setup.get('mss_level')} @ {datetime.fromtimestamp(int(selected_setup['mss_bar_time']), tz=UTC).astimezone(TZ_ARG).strftime('%H:%M ART')}"
            if selected_setup and selected_setup.get("mss_bar_time")
            else "No disponible"
        ),
        "retesteo": (
            datetime.fromtimestamp(int(selected_setup.get("retest_bar_time") or derived_retest_ts), tz=UTC).astimezone(TZ_ARG).strftime("%H:%M ART")
            if selected_setup and (selected_setup.get("retest_bar_time") or derived_retest_ts)
            else "No disponible"
        ),
        "gatillo": (
            datetime.fromtimestamp(int(selected_setup["trigger_bar_time"]), tz=UTC).astimezone(TZ_ARG).strftime("%H:%M ART")
            if selected_setup and selected_setup.get("trigger_bar_time")
            else "No disponible"
        ),
        "regla_sl": sl_piv_note,
    }

    return {
        "run_id": run_id,
        "symbol": sym,
        "timeframe": timeframe,
        "modality": str(trade["modality"]),
        "mt5_error": "" if bars_payload else f"Sin velas {timeframe} en Parquet para el rango de la operación",
        "bars": bars_payload,
        "levels": levels_enriched,
        "sessions": sessions,
        "pivots": pivots,
        "m1_pivots": m1_pivots,
        "m15_pivots": m15_pivots,
        "h1_pivots": h1_pivots,
        "smc_zones": smc_zones,
        "smc_events": smc_events,
        "smc_orders": smc_orders,
        "dealing_range": dealing_range_ctx,
        "opening_ranges": ors,
        "engine_version": trade_enriched["engine_version"],
        "setups": setups,
        "selected_setup": selected_setup,
        "transitions": transitions,
        "annotation_audit": annotation_audit,
        "trades": [trade_enriched],
        "selected_trade": trade_enriched,
        "prev_position_id": prev_pid,
        "next_position_id": next_pid,
        "trade_index": cur_idx + 1,
        "trade_total": len(all_ids),
    }


def get_backtest_setup_chart(
    warehouse: HistoryWarehouse,
    store: BacktestStore,
    run_id: str,
    setup_id: str,
    timeframe: str = "M1",
) -> dict[str, Any]:
    """Reconstruye visualmente cualquier setup (ejecutado, invalidado o rechazado) sin lookahead."""
    if timeframe not in ("M1", "M5", "M15", "H1", "H4"):
        raise ValueError("Temporalidad no válida")
    row = store.get_run(run_id)
    if row is None:
        raise FileNotFoundError("Corrida no encontrada")
    _, dp = _resolve_run_files(store, row)
    run_db = Database(dp, read_only=True)
    setup = run_db.query_one("SELECT * FROM setups WHERE setup_id=?", (setup_id,))
    if setup is None:
        raise FileNotFoundError("Setup no encontrado")
    setup_d = dict(setup)
    transitions = run_db.query_all("SELECT * FROM setup_transitions WHERE setup_id=? ORDER BY id ASC", (setup_id,))
    signal = run_db.query_one("SELECT * FROM signals WHERE setup_id=? ORDER BY rowid DESC LIMIT 1", (setup_id,))
    trade = run_db.query_one("SELECT * FROM positions WHERE setup_id=? ORDER BY position_id DESC LIMIT 1", (setup_id,))

    sym = str(setup_d["symbol"])
    t_candidates = [
        int(setup_d[k])
        for k in ("sweep_bar_time", "reclaim_bar_time", "mss_bar_time", "retest_bar_time", "trigger_bar_time")
        if setup_d.get(k) is not None and int(setup_d[k]) > 0
    ]
    if t_candidates:
        t_start, t_end = min(t_candidates), max(t_candidates)
    else:
        t_start = t_end = int(datetime.fromisoformat(str(setup_d.get("created_utc") or utc_iso_now())).astimezone(UTC).timestamp())

    if timeframe in ("H4", "H1", "M15"):
        pre_s, post_s = (72 * 3600, 12 * 3600) if timeframe == "H4" else (24 * 3600, 3 * 3600)
    elif timeframe == "M5":
        pre_s, post_s = 8 * 3600, 2 * 3600
    else:
        pre_s, post_s = 5400, 2400

    if timeframe == "H4":
        h1_df = warehouse.load_bars_df(sym, "H1", t_start - pre_s, t_end + post_s)
        bars_list = build_causal_h4_bars(_df_to_bars(h1_df, sym, "H1"), t_end + post_s)
    else:
        bars_df = warehouse.load_bars_df(sym, timeframe, t_start - pre_s, t_end + post_s)
        bars_list = _df_to_bars(bars_df, sym, timeframe)
    seen_t: set[int] = set()
    bars_payload: list[dict[str, Any]] = []
    for b in sorted(bars_list, key=lambda x: x.open_time):
        ot = int(b.open_time)
        if ot in seen_t:
            continue
        seen_t.add(ot)
        bars_payload.append({"time": ot, "open": b.open, "high": b.high, "low": b.low, "close": b.close})

    cutoff_utc = t_end + 60
    levels_raw = run_db.query_all(
        "SELECT * FROM liquidity_levels WHERE symbol=? AND available_from_utc <= ? ORDER BY available_from_utc DESC LIMIT 40",
        (sym, cutoff_utc),
    )
    levels_enriched: list[dict[str, Any]] = []
    for lv in levels_raw:
        d = dict(lv)
        lp = float(d.get("price") or 0.0)
        d["zone_low"] = float(d["zone_low"]) if d.get("zone_low") is not None else lp
        d["zone_high"] = float(d["zone_high"]) if d.get("zone_high") is not None else lp
        levels_enriched.append(d)

    sessions = run_db.query_all(
        "SELECT * FROM sessions WHERE symbol=? AND start_utc <= ? ORDER BY start_utc DESC LIMIT 12",
        (sym, cutoff_utc),
    )
    pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe=? AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 40",
        (sym, timeframe, cutoff_utc),
    )
    m1_pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe='M1' AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 30",
        (sym, cutoff_utc),
    )
    m15_pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe='M15' AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 30",
        (sym, cutoff_utc),
    )
    h1_pivots = run_db.query_all(
        "SELECT * FROM pivots WHERE symbol=? AND timeframe='H1' AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 20",
        (sym, cutoff_utc),
    )
    try:
        smc_zones = run_db.query_all(
            "SELECT * FROM smc_zones WHERE symbol=? AND available_from_utc <= ? ORDER BY available_from_utc DESC LIMIT 40",
            (sym, cutoff_utc),
        )
        smc_events = run_db.query_all(
            "SELECT * FROM smc_events WHERE symbol=? AND confirmed_at_utc <= ? ORDER BY confirmed_at_utc DESC LIMIT 40",
            (sym, cutoff_utc),
        )
        smc_orders = run_db.query_all(
            "SELECT * FROM orders WHERE symbol=? AND order_kind='LIMIT' ORDER BY rowid DESC LIMIT 20",
            (sym,),
        )
    except Exception:
        smc_zones, smc_events, smc_orders = [], [], []
    try:
        dr_ctx = json.loads(setup_d.get("context_json") or "{}").get("dealing_range")
    except Exception:
        dr_ctx = None
    ors = run_db.query_all(
        "SELECT * FROM opening_ranges WHERE symbol=? AND start_utc <= ? ORDER BY start_utc DESC LIMIT 5",
        (sym, cutoff_utc),
    )
    from .models import ENGINE_VERSION

    return {
        "run_id": run_id,
        "setup_id": setup_id,
        "symbol": sym,
        "timeframe": timeframe,
        "modality": str(setup_d.get("modality") or ""),
        "mt5_error": "" if bars_payload else f"Sin velas {timeframe} en Parquet para el setup {setup_id}",
        "bars": bars_payload,
        "levels": levels_enriched,
        "sessions": sessions,
        "pivots": pivots,
        "m1_pivots": m1_pivots,
        "m15_pivots": m15_pivots,
        "h1_pivots": h1_pivots,
        "smc_zones": smc_zones,
        "smc_events": smc_events,
        "smc_orders": smc_orders,
        "dealing_range": dr_ctx,
        "opening_ranges": ors,
        "engine_version": str(setup_d.get("engine_version") or row.get("engine_version") or ENGINE_VERSION),
        "setups": [setup_d],
        "selected_setup": setup_d,
        "transitions": transitions,
        "signal": dict(signal) if signal else None,
        "trades": [dict(trade)] if trade else [],
        "selected_trade": dict(trade) if trade else None,
        "is_setup_reconstruction": True,
    }


def export_backtest_data(store: BacktestStore, run_id: str, kind: str) -> tuple[str, str, bytes]:
    """Exporta resultados reales del backtest en CSV o JSON."""
    rep = load_backtest_report(store, run_id)
    if kind == "json":
        content = json.dumps(rep, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        return f"backtest_{run_id}.json", "application/json; charset=utf-8", content

    buf = io.StringIO()
    if kind == "trades":
        rows = rep.get("trades") or []
        cols = [
            "position_id", "modality", "symbol", "direction", "volume",
            "requested_entry", "entry_price", "exit_price", "sl_initial", "tp_initial",
            "expected_rr", "risk_usd", "gross_pnl", "commission_total", "swap_total",
            "fee_total", "net_pnl", "mfe_usd", "mae_usd", "mfe_r", "mae_r",
            "close_reason", "session_name", "verification_status",
            "setup_type", "tp_method", "order_ticket", "limit_emitted_utc",
            "target_liquidity_id", "h4_bias", "h1_bias", "m15_bias",
            "open_time_utc", "open_time_arg", "close_time_utc", "close_time_arg", "duration_seconds",
        ]
    elif kind == "orders":
        row = store.get_run(run_id)
        _, dp = _resolve_run_files(store, row)
        run_db = Database(dp, read_only=True)
        rows = run_db.query_all("SELECT * FROM orders ORDER BY rowid ASC")
        cols = list(rows[0].keys()) if rows else ["order_ticket"]
    elif kind == "smc_zones":
        row = store.get_run(run_id)
        _, dp = _resolve_run_files(store, row)
        run_db = Database(dp, read_only=True)
        rows = run_db.query_all("SELECT * FROM smc_zones ORDER BY available_from_utc ASC")
        cols = list(rows[0].keys()) if rows else ["zone_id"]
    elif kind == "daily":
        rows = rep.get("daily_breakdown") or []
        cols = ["date", "weekday", "status", "trades", "wins", "losses", "net_usd", "costs_usd", "equity_end", "target_100_met"]
    elif kind == "monthly":
        rows = rep.get("monthly_breakdown") or []
        cols = ["month", "valid_days", "excluded_days", "days_ge_100_usd", "closed_count", "wins", "losses", "win_rate_pct", "profit_factor", "net_usd", "return_pct", "costs_usd", "max_drawdown_usd", "avg_daily_net_usd"]
    elif kind in ("transitions", "signals", "setups"):
        row = store.get_run(run_id)
        _, dp = _resolve_run_files(store, row)
        run_db = Database(dp, read_only=True)
        table = {"transitions": "setup_transitions", "signals": "signals", "setups": "setups"}[kind]
        order_col = "id" if kind == "transitions" else "rowid"
        rows = run_db.query_all(f"SELECT * FROM {table} ORDER BY {order_col} ASC")
        cols = list(rows[0].keys()) if rows else ["id"]
    elif kind == "funnel":
        row = store.get_run(run_id)
        _, dp = _resolve_run_files(store, row)
        run_db = Database(dp, read_only=True)
        ver = str((row or {}).get("engine_version") or "1.0.0")
        funnel_obj = AccountingService.compute_funnel_report(run_db, engine_version=ver)
        return f"backtest_{run_id}_funnel.json", "application/json; charset=utf-8", json.dumps(funnel_obj, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    else:
        raise ValueError(f"Tipo de exportación no soportado: {kind}")

    writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return f"backtest_{run_id}_{kind}.csv", "text/csv; charset=utf-8", buf.getvalue().encode("utf-8-sig")
