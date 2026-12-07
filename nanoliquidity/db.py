"""Capa de persistencia SQLite con modo WAL, migraciones versionadas y transacciones atómicas."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .clock import Clock, RealClock
from .models import ModalityId


MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS config_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT NOT NULL,
            version TEXT NOT NULL,
            actor TEXT NOT NULL,
            before_json TEXT NOT NULL,
            after_json TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            session_name TEXT NOT NULL,
            operational_date TEXT NOT NULL,
            start_utc INTEGER NOT NULL,
            end_utc INTEGER NOT NULL,
            high REAL,
            low REAL,
            status TEXT NOT NULL,
            bar_count INTEGER NOT NULL DEFAULT 0,
            expected_bars INTEGER NOT NULL DEFAULT 0,
            integrity_ok INTEGER NOT NULL DEFAULT 0,
            updated_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS opening_ranges (
            or_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            operational_date TEXT NOT NULL,
            start_utc INTEGER NOT NULL,
            end_utc INTEGER NOT NULL,
            or_high REAL,
            or_low REAL,
            amplitude REAL,
            status TEXT NOT NULL,
            integrity_ok INTEGER NOT NULL DEFAULT 0,
            bar_count INTEGER NOT NULL DEFAULT 0,
            missing_bars INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            updated_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS liquidity_levels (
            level_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            level_type TEXT NOT NULL,
            direction_side TEXT NOT NULL,
            price REAL NOT NULL,
            formed_at_utc INTEGER NOT NULL,
            available_from_utc INTEGER NOT NULL,
            origin_session TEXT NOT NULL,
            operational_date TEXT NOT NULL,
            status TEXT NOT NULL,
            reached_at_utc INTEGER,
            swept_at_utc INTEGER,
            invalidated_at_utc INTEGER,
            merged_labels_json TEXT NOT NULL,
            associated_setups_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_levels_sym_status ON liquidity_levels(symbol, status);

        CREATE TABLE IF NOT EXISTS pivots (
            pivot_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            kind TEXT NOT NULL,
            price REAL NOT NULL,
            bar_open_time INTEGER NOT NULL,
            bar_close_time INTEGER NOT NULL,
            confirmed_at_utc INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pivots_sym_tf ON pivots(symbol, timeframe, confirmed_at_utc);

        CREATE TABLE IF NOT EXISTS structure_context (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT NOT NULL,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            bias TEXT NOT NULL,
            sh_json TEXT NOT NULL,
            sl_json TEXT NOT NULL,
            reason TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS setups (
            setup_id TEXT PRIMARY KEY,
            modality TEXT NOT NULL,
            symbol TEXT NOT NULL,
            engine_type TEXT NOT NULL,
            direction TEXT,
            state TEXT NOT NULL,
            source_level_id TEXT,
            source_level_price REAL,
            source_level_type TEXT,
            sweep_bar_time INTEGER,
            sweep_extreme REAL,
            reclaim_bar_time INTEGER,
            mss_level REAL,
            mss_bar_time INTEGER,
            retest_bar_time INTEGER,
            trigger_bar_time INTEGER,
            entry_est REAL,
            sl_price REAL,
            tp_price REAL,
            expected_rr REAL,
            h1_bias TEXT,
            reason TEXT NOT NULL DEFAULT '',
            stage_deadline_utc INTEGER,
            shared_key TEXT NOT NULL DEFAULT '',
            context_json TEXT NOT NULL DEFAULT '{}',
            created_utc TEXT NOT NULL,
            updated_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_setups_mod_state ON setups(modality, state);

        CREATE TABLE IF NOT EXISTS setup_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT NOT NULL,
            symbol TEXT NOT NULL,
            modality TEXT NOT NULL,
            setup_id TEXT NOT NULL,
            from_state TEXT NOT NULL,
            to_state TEXT NOT NULL,
            reason TEXT NOT NULL,
            candles_json TEXT NOT NULL DEFAULT '[]',
            prices_json TEXT NOT NULL DEFAULT '{}',
            decision_data_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_transitions_setup ON setup_transitions(setup_id, id);

        CREATE TABLE IF NOT EXISTS signals (
            signal_id TEXT PRIMARY KEY,
            ts_utc TEXT NOT NULL,
            setup_id TEXT NOT NULL,
            modality TEXT NOT NULL,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            accepted INTEGER NOT NULL,
            decision_reason TEXT NOT NULL,
            rejected_only_by_h1 INTEGER NOT NULL DEFAULT 0,
            shared_key TEXT NOT NULL DEFAULT '',
            entry_est REAL,
            sl_price REAL,
            tp_price REAL,
            expected_rr REAL,
            risk_usd REAL,
            session_name TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_signals_mod_ts ON signals(modality, ts_utc);

        CREATE TABLE IF NOT EXISTS execution_attempts (
            attempt_id TEXT PRIMARY KEY,
            ts_utc TEXT NOT NULL,
            setup_id TEXT NOT NULL,
            modality TEXT NOT NULL,
            magic INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            volume REAL NOT NULL,
            requested_price REAL NOT NULL,
            sl_price REAL NOT NULL,
            tp_price REAL NOT NULL,
            expected_rr REAL NOT NULL,
            reserved_risk_usd REAL NOT NULL,
            state TEXT NOT NULL,
            retcode INTEGER,
            order_ticket INTEGER,
            deal_ticket INTEGER,
            position_id INTEGER,
            executed_price REAL,
            executed_volume REAL,
            error_message TEXT NOT NULL DEFAULT '',
            request_json TEXT NOT NULL DEFAULT '{}',
            response_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS orders (
            order_ticket INTEGER PRIMARY KEY,
            attempt_id TEXT NOT NULL,
            modality TEXT NOT NULL,
            magic INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            volume REAL NOT NULL,
            requested_price REAL NOT NULL,
            sl_price REAL NOT NULL,
            tp_price REAL NOT NULL,
            state TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            updated_utc TEXT NOT NULL,
            raw_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS deals (
            deal_ticket INTEGER PRIMARY KEY,
            order_ticket INTEGER NOT NULL,
            position_id INTEGER NOT NULL,
            modality TEXT NOT NULL,
            magic INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            entry_type INTEGER NOT NULL,
            deal_type INTEGER NOT NULL,
            volume REAL NOT NULL,
            price REAL NOT NULL,
            profit REAL NOT NULL,
            commission REAL NOT NULL,
            swap REAL NOT NULL,
            fee REAL NOT NULL,
            net_pnl REAL NOT NULL,
            deal_time_utc INTEGER NOT NULL,
            comment TEXT NOT NULL DEFAULT '',
            reason_code INTEGER NOT NULL DEFAULT 0,
            raw_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_deals_pos_time ON deals(position_id, deal_time_utc);

        CREATE TABLE IF NOT EXISTS positions (
            position_id INTEGER PRIMARY KEY,
            ticket INTEGER NOT NULL,
            modality TEXT NOT NULL,
            magic INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            volume REAL NOT NULL,
            open_time_utc INTEGER NOT NULL,
            close_time_utc INTEGER,
            requested_entry REAL NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL,
            sl_initial REAL NOT NULL,
            tp_initial REAL NOT NULL,
            sl_current REAL NOT NULL,
            tp_current REAL NOT NULL,
            expected_rr REAL NOT NULL,
            fill_rr REAL NOT NULL,
            risk_usd REAL NOT NULL,
            commission_total REAL NOT NULL DEFAULT 0.0,
            swap_total REAL NOT NULL DEFAULT 0.0,
            fee_total REAL NOT NULL DEFAULT 0.0,
            gross_pnl REAL NOT NULL DEFAULT 0.0,
            net_pnl REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL,
            close_reason TEXT NOT NULL DEFAULT '',
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            mfe_usd REAL NOT NULL DEFAULT 0.0,
            mae_usd REAL NOT NULL DEFAULT 0.0,
            mfe_r REAL NOT NULL DEFAULT 0.0,
            mae_r REAL NOT NULL DEFAULT 0.0,
            excursion_samples INTEGER NOT NULL DEFAULT 0,
            excursion_quality TEXT NOT NULL DEFAULT 'SIN_MUESTRAS',
            session_name TEXT NOT NULL DEFAULT '',
            entry_reason TEXT NOT NULL DEFAULT '',
            setup_id TEXT NOT NULL DEFAULT '',
            context_snapshot_json TEXT NOT NULL DEFAULT '{}',
            updated_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_positions_status_close ON positions(status, close_time_utc);

        CREATE TABLE IF NOT EXISTS risk_reservations (
            reservation_id TEXT PRIMARY KEY,
            modality TEXT NOT NULL,
            setup_id TEXT NOT NULL,
            position_id INTEGER,
            symbol TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            status TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            released_utc TEXT
        );

        CREATE TABLE IF NOT EXISTS news_events (
            event_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            currency TEXT NOT NULL,
            impact TEXT NOT NULL,
            event_utc INTEGER NOT NULL,
            block_start_utc INTEGER NOT NULL,
            block_end_utc INTEGER NOT NULL,
            source TEXT NOT NULL,
            forecast TEXT NOT NULL DEFAULT '',
            previous TEXT NOT NULL DEFAULT '',
            fetched_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_news_utc ON news_events(event_utc);

        CREATE TABLE IF NOT EXISTS news_health (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            source TEXT NOT NULL,
            status TEXT NOT NULL,
            last_attempt_utc TEXT NOT NULL,
            last_success_utc TEXT,
            coverage_start_utc INTEGER,
            coverage_end_utc INTEGER,
            event_count INTEGER NOT NULL DEFAULT 0,
            detail TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS engine_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            status TEXT NOT NULL,
            operational_mode TEXT NOT NULL,
            account_key TEXT NOT NULL DEFAULT '',
            account_mode TEXT NOT NULL DEFAULT '',
            margin_mode INTEGER NOT NULL DEFAULT 0,
            equity REAL NOT NULL DEFAULT 0.0,
            balance REAL NOT NULL DEFAULT 0.0,
            free_margin REAL NOT NULL DEFAULT 0.0,
            pause_new_entries INTEGER NOT NULL DEFAULT 0,
            lock_reason TEXT NOT NULL DEFAULT '',
            priority_next_gold TEXT NOT NULL DEFAULT 'GOLD_LIQUIDITY_TREND',
            feed_health_json TEXT NOT NULL DEFAULT '{}',
            modality_states_json TEXT NOT NULL DEFAULT '{}',
            heartbeat_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT NOT NULL,
            level TEXT NOT NULL,
            category TEXT NOT NULL,
            modality TEXT NOT NULL DEFAULT '',
            symbol TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_audit_ts_cat ON audit_events(ts_utc, category);

        CREATE TABLE IF NOT EXISTS auth_users (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            updated_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS auth_sessions (
            session_id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            csrf_token TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            expires_utc TEXT NOT NULL
        );
        """,
    )
]


class Database:
    """Administrador SQLite WAL seguro para acceso concurrente entre motor y dashboard."""

    def __init__(self, db_path: str | Path, clock: Clock | None = None, keep_open: bool | None = None, read_only: bool = False) -> None:
        self.path = Path(db_path)
        self.read_only = bool(read_only)
        if not self.read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock: Clock = clock or RealClock()
        self._lock = threading.RLock()
        self._dedupe_cache: dict[tuple[str, str, str, str], str] = {}
        self._keep_open = False if self.read_only else (bool(getattr(self.clock, "is_virtual", False)) if keep_open is None else bool(keep_open))
        self._shared_conn: sqlite3.Connection | None = None
        self.tx_seq: int = 0
        self.sql_time_ns: int = 0
        self.sql_query_count: int = 0
        self.sql_tx_count: int = 0
        if not self.read_only:
            self.migrate()

    def _raw_connect(self, read_only: bool = False) -> sqlite3.Connection:
        if read_only or self.read_only:
            conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0, check_same_thread=False)
        else:
            conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        return conn

    def connect(self, read_only: bool = False) -> sqlite3.Connection:
        return self._raw_connect(read_only=read_only)

    def _get_rw_conn(self) -> tuple[sqlite3.Connection, bool]:
        if self._keep_open:
            if self._shared_conn is None:
                c = self._raw_connect(read_only=False)
                c.execute("PRAGMA synchronous=NORMAL")
                self._shared_conn = c
            return self._shared_conn, False
        return self._raw_connect(read_only=False), True

    def close(self) -> None:
        with self._lock:
            if self._shared_conn is not None:
                try:
                    self._shared_conn.close()
                except Exception:
                    pass
                self._shared_conn = None

    def backup_to(self, dest_path: str | Path) -> None:
        """Realiza un respaldo consistente en caliente de la base SQLite mediante sqlite3.Connection.backup()."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        with self._lock:
            src_conn, should_close = self._get_rw_conn()
            dst_conn = sqlite3.connect(str(tmp), timeout=10.0)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()
                if should_close:
                    src_conn.close()
        os.replace(tmp, dest)

    @contextmanager
    def transaction(self, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        t_start = time.perf_counter_ns()
        with self._lock:
            conn, should_close = self._get_rw_conn()
            try:
                conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                yield conn
                conn.execute("COMMIT")
                self.tx_seq += 1
                self.sql_tx_count += 1
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if should_close:
                    conn.close()
                self.sql_time_ns += time.perf_counter_ns() - t_start

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        t_start = time.perf_counter_ns()
        with self._lock:
            try:
                self.sql_query_count += 1
                if self.read_only:
                    conn = self._raw_connect(read_only=True)
                    try:
                        rows = conn.execute(sql, params).fetchall()
                        return [dict(r) for r in rows]
                    finally:
                        conn.close()
                conn, should_close = self._get_rw_conn()
                try:
                    rows = conn.execute(sql, params).fetchall()
                    return [dict(r) for r in rows]
                finally:
                    if should_close:
                        conn.close()
            finally:
                self.sql_time_ns += time.perf_counter_ns() - t_start

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        t_start = time.perf_counter_ns()
        with self._lock:
            try:
                self.sql_query_count += 1
                if self.read_only:
                    conn = self._raw_connect(read_only=True)
                    try:
                        row = conn.execute(sql, params).fetchone()
                        return dict(row) if row is not None else None
                    finally:
                        conn.close()
                conn, should_close = self._get_rw_conn()
                try:
                    row = conn.execute(sql, params).fetchone()
                    return dict(row) if row is not None else None
                finally:
                    if should_close:
                        conn.close()
            finally:
                self.sql_time_ns += time.perf_counter_ns() - t_start

    def migrate(self) -> None:
        now_iso = self.clock.iso_now()

        with self._lock:
            conn = self._raw_connect(read_only=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_utc TEXT NOT NULL)"
                )
                applied = {
                    int(r["version"]) for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
                }
                for version, sql in MIGRATIONS:
                    if version in applied:
                        continue
                    conn.executescript(sql)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, applied_utc) VALUES(?, ?)",
                        (version, now_iso),
                    )

                self._apply_v2_columns(conn, applied, now_iso)
                self._apply_v3_columns(conn, applied, now_iso)

                row = conn.execute("SELECT id FROM engine_state WHERE id=1").fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO engine_state(
                            id, status, operational_mode, priority_next_gold, heartbeat_utc
                        ) VALUES(1, 'DETENIDO', 'MONITOR_ONLY', ?, ?)
                        """,
                        (ModalityId.GOLD_LIQUIDITY_TREND.value, now_iso),
                    )
            finally:
                conn.close()

    @staticmethod
    def _apply_v2_columns(conn: sqlite3.Connection, applied: set[int], now_iso: str) -> None:
        v2_specs: dict[str, list[tuple[str, str]]] = {
            "liquidity_levels": [
                ("consumed_at_utc", "INTEGER"),
                ("expired_at_utc", "INTEGER"),
                ("invalidation_reason", "TEXT NOT NULL DEFAULT ''"),
                ("category", "TEXT NOT NULL DEFAULT 'SESSION'"),
                ("zone_low", "REAL"),
                ("zone_high", "REAL"),
                ("confirmed_at_utc", "INTEGER"),
                ("expires_at_utc", "INTEGER"),
                ("constituent_pivots_json", "TEXT NOT NULL DEFAULT '[]'"),
            ],
            "setups": [
                ("rejection_code", "TEXT NOT NULL DEFAULT ''"),
                ("setup_family", "TEXT NOT NULL DEFAULT ''"),
                ("setup_type", "TEXT NOT NULL DEFAULT ''"),
                ("wick_ratio", "REAL"),
                ("retest_start_time", "INTEGER"),
                ("structural_pivot_price", "REAL"),
                ("sl_justification_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("engine_version", "TEXT NOT NULL DEFAULT '1.2.0'"),
            ],
            "setup_transitions": [
                ("rejection_code", "TEXT NOT NULL DEFAULT ''"),
            ],
            "signals": [
                ("rejection_code", "TEXT NOT NULL DEFAULT ''"),
                ("setup_type", "TEXT NOT NULL DEFAULT ''"),
                ("intermediate_refs_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("tp_method", "TEXT NOT NULL DEFAULT 'FIXED_4R'"),
                ("available_liquidity_rr", "REAL"),
                ("engine_version", "TEXT NOT NULL DEFAULT '1.2.0'"),
            ],
            "execution_attempts": [
                ("signal_time_msc", "INTEGER"),
                ("request_time_msc", "INTEGER"),
                ("broker_arrival_time_msc", "INTEGER"),
                ("fill_time_msc", "INTEGER"),
                ("rejection_code", "TEXT NOT NULL DEFAULT ''"),
            ],
            "positions": [
                ("signal_time_msc", "INTEGER"),
                ("request_time_msc", "INTEGER"),
                ("broker_arrival_time_msc", "INTEGER"),
                ("fill_time_msc", "INTEGER"),
                ("sl_tp_active_from_msc", "INTEGER"),
                ("close_time_msc", "INTEGER"),
                ("mfe_price", "REAL"),
                ("mae_price", "REAL"),
                ("mfe_ts_utc", "REAL"),
                ("mae_ts_utc", "REAL"),
                ("milestone_times_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("excursion_coverage", "TEXT NOT NULL DEFAULT 'SIN_MUESTRAS'"),
                ("time_to_tp_seconds", "REAL"),
                ("time_to_sl_seconds", "REAL"),
                ("closed_under_60s", "INTEGER NOT NULL DEFAULT 0"),
                ("sl_audit_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("post_fill_adjusted", "INTEGER NOT NULL DEFAULT 0"),
                ("setup_type", "TEXT NOT NULL DEFAULT ''"),
                ("intermediate_refs_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("engine_version", "TEXT NOT NULL DEFAULT '1.2.0'"),
            ],
        }
        for tbl, cols in v2_specs.items():
            existing_cols = {
                str(r[1]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
            }
            for col_name, col_def in cols:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_def}")
        if 2 not in applied:
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_utc) VALUES(2, ?)",
                (now_iso,),
            )

    @staticmethod
    def _apply_v3_columns(conn: sqlite3.Connection, applied: set[int], now_iso: str) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS smc_zones (
                zone_id TEXT PRIMARY KEY,
                zone_kind TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                direction TEXT NOT NULL,
                formed_at_utc INTEGER NOT NULL,
                available_from_utc INTEGER NOT NULL,
                expires_at_utc INTEGER NOT NULL,
                zone_low REAL NOT NULL,
                zone_high REAL NOT NULL,
                midpoint REAL NOT NULL,
                wick_low REAL,
                wick_high REAL,
                displacement_ratio REAL NOT NULL DEFAULT 0.0,
                associated_break_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                first_touch_utc INTEGER,
                mitigated_at_utc INTEGER,
                invalidated_at_utc INTEGER,
                expired_at_utc INTEGER,
                invalidation_reason TEXT NOT NULL DEFAULT '',
                updated_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_smc_zones_sym_status ON smc_zones(symbol, status, available_from_utc);

            CREATE TABLE IF NOT EXISTS smc_events (
                event_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                kind TEXT NOT NULL,
                direction TEXT NOT NULL,
                scope TEXT NOT NULL,
                broken_swing_price REAL NOT NULL,
                broken_swing_open_utc INTEGER NOT NULL,
                break_bar_open_utc INTEGER NOT NULL,
                confirmed_at_utc INTEGER NOT NULL,
                break_close_price REAL NOT NULL,
                displacement_ratio REAL NOT NULL DEFAULT 0.0,
                is_displacement INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_smc_events_sym_tf ON smc_events(symbol, timeframe, confirmed_at_utc);
            """
        )
        v3_specs: dict[str, list[tuple[str, str]]] = {
            "liquidity_levels": [
                ("liquidity_scope", "TEXT NOT NULL DEFAULT 'EXTERNAL'"),
            ],
            "orders": [
                ("order_kind", "TEXT NOT NULL DEFAULT 'MARKET'"),
                ("expiry_utc", "INTEGER"),
                ("reservation_id", "TEXT NOT NULL DEFAULT ''"),
                ("setup_id", "TEXT NOT NULL DEFAULT ''"),
                ("cancel_reason", "TEXT NOT NULL DEFAULT ''"),
                ("fill_price", "REAL"),
                ("fill_time_msc", "INTEGER"),
                ("session_name", "TEXT NOT NULL DEFAULT ''"),
                ("entry_reason", "TEXT NOT NULL DEFAULT ''"),
                ("context_snapshot_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("engine_version", "TEXT NOT NULL DEFAULT '1.3.0'"),
            ],
            "positions": [
                ("tp_method", "TEXT NOT NULL DEFAULT 'FIXED_4R'"),
                ("order_ticket", "INTEGER"),
                ("limit_emitted_utc", "INTEGER"),
                ("target_liquidity_id", "TEXT NOT NULL DEFAULT ''"),
                ("h4_bias", "TEXT NOT NULL DEFAULT ''"),
                ("h1_bias", "TEXT NOT NULL DEFAULT ''"),
                ("m15_bias", "TEXT NOT NULL DEFAULT ''"),
            ],
        }
        for tbl, cols in v3_specs.items():
            existing_cols = {
                str(r[1]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
            }
            for col_name, col_def in cols:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_def}")
        if 3 not in applied:
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_utc) VALUES(3, ?)",
                (now_iso,),
            )

    def log_audit(
        self,
        level: str,
        category: str,
        message: str,
        modality: str = "",
        symbol: str = "",
        detail: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> bool:
        """Registra evento de auditoría evitando saturar con mensajes idénticos repetidos."""
        if dedupe_key is not None:
            sig = (level, category, modality, symbol)
            if self._dedupe_cache.get(sig) == dedupe_key:
                return False
            self._dedupe_cache[sig] = dedupe_key

        with self.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO audit_events(ts_utc, level, category, modality, symbol, message, detail_json)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (self.clock.iso_now(), level, category, modality, symbol, message, json.dumps(detail or {}, ensure_ascii=False, default=str)),
            )
        return True
