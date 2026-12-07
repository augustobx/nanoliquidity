"""Descargador incremental del máximo historial MT5 (velas, ticks, specs) y calendario económico en Parquet."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import httpx
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .calendar_service import parse_calendar_events_faireconomy
from .models import SymbolSpec
from .mt5_gateway import MT5Gateway, RealMT5Gateway
from .time_utils import (
    TIMEFRAME_SECONDS,
    TZ_LONDON,
    TZ_NY,
    TZ_TOKYO,
    UTC,
    mt5_server_msc_to_utc_msc,
    mt5_server_ts_to_utc,
    session_window_utc,
    us_known_early_close_ny,
    us_observed_holiday,
    utc_to_mt5_server_dt,
)


BAR_CHUNK_DAYS: dict[str, int] = {
    "H1": 180,
    "M15": 60,
    "M5": 14,
    "M1": 5,
}

EARLIEST_SEARCH_UTC = int(datetime(2014, 1, 1, tzinfo=UTC).timestamp())


@dataclass
class CoverageReport:
    generated_utc: str
    items: list[dict[str, Any]]
    gaps: list[dict[str, Any]]
    specs: dict[str, Any]
    joint_high_fidelity_period: dict[str, Any]
    joint_m1_bar_period: dict[str, Any]
    integrity_summary: dict[str, Any] | None = None


class HistoryWarehouse:
    """Almacén histórico persistente en Parquet + manifiesto SQLite WAL."""

    def __init__(self, history_dir: str | Path) -> None:
        self.root = Path(history_dir)
        self.bars_dir = self.root / "bars"
        self.ticks_dir = self.root / "ticks"
        self.cal_dir = self.root / "calendar"
        self.specs_dir = self.root / "specs"
        for d in (self.root, self.bars_dir, self.ticks_dir, self.cal_dir, self.specs_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.root / "manifest.sqlite3"
        self._init_manifest()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.manifest_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_manifest(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS download_chunks (
                    chunk_id TEXT PRIMARY KEY,
                    asset TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    chunk_start_utc INTEGER NOT NULL,
                    chunk_end_utc INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    row_count INTEGER NOT NULL DEFAULT 0,
                    min_ts INTEGER,
                    max_ts INTEGER,
                    gap_count INTEGER NOT NULL DEFAULT 0,
                    file_path TEXT NOT NULL DEFAULT '',
                    error_msg TEXT NOT NULL DEFAULT '',
                    updated_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_asset_kind ON download_chunks(asset, kind, chunk_start_utc);

                CREATE TABLE IF NOT EXISTS coverage_summary (
                    asset TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    earliest_utc INTEGER,
                    latest_utc INTEGER,
                    total_rows INTEGER NOT NULL DEFAULT 0,
                    total_chunks INTEGER NOT NULL DEFAULT 0,
                    gap_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    updated_utc TEXT NOT NULL,
                    PRIMARY KEY (asset, kind)
                );

                CREATE TABLE IF NOT EXISTS integrity_gaps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    asset TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    gap_start_utc INTEGER NOT NULL,
                    gap_end_utc INTEGER NOT NULL,
                    duration_sec INTEGER NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_gaps_ak ON integrity_gaps(asset, kind);

                CREATE TABLE IF NOT EXISTS spec_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    captured_utc TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    costs_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS manifest_meta (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                );
                """
            )

    def get_chunk(self, chunk_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM download_chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
            return dict(row) if row else None

    def upsert_chunk(
        self,
        chunk_id: str,
        asset: str,
        kind: str,
        start_utc: int,
        end_utc: int,
        status: str,
        row_count: int,
        min_ts: int | None,
        max_ts: int | None,
        gap_count: int,
        file_path: str,
        error_msg: str = "",
    ) -> None:
        now_iso = datetime.now(tz=UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO download_chunks(
                    chunk_id, asset, kind, chunk_start_utc, chunk_end_utc, status,
                    row_count, min_ts, max_ts, gap_count, file_path, error_msg, updated_utc
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (chunk_id, asset, kind, start_utc, end_utc, status, row_count, min_ts, max_ts, gap_count, file_path, error_msg, now_iso),
            )

    def save_spec_snapshot(self, symbol: str, spec: SymbolSpec, costs: dict[str, Any]) -> None:
        now_iso = datetime.now(tz=UTC).isoformat()
        spec_dict = {
            "symbol": spec.symbol,
            "broker_symbol": spec.broker_symbol,
            "digits": spec.digits,
            "point": spec.point,
            "trade_tick_size": spec.trade_tick_size,
            "trade_tick_value": spec.trade_tick_value,
            "trade_tick_value_profit": spec.trade_tick_value_profit,
            "trade_tick_value_loss": spec.trade_tick_value_loss,
            "trade_contract_size": spec.trade_contract_size,
            "volume_min": spec.volume_min,
            "volume_max": spec.volume_max,
            "volume_step": spec.volume_step,
            "trade_stops_level": spec.trade_stops_level,
            "trade_freeze_level": spec.trade_freeze_level,
            "trade_mode": spec.trade_mode,
            "filling_mode": spec.filling_mode,
            "swap_long": spec.swap_long,
            "swap_short": spec.swap_short,
            "swap_mode": spec.swap_mode,
            "currency_profit": spec.currency_profit,
        }
        (self.specs_dir / f"{symbol}.json").write_text(
            json.dumps({"captured_utc": now_iso, "spec": spec_dict, "costs": costs, "historical_note": "Especificaciones actuales del broker usadas como aproximación para períodos históricos previos sin archivo histórico de contratos del broker."}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO spec_snapshots(symbol, captured_utc, spec_json, costs_json) VALUES(?, ?, ?, ?)",
                (symbol, now_iso, json.dumps(spec_dict), json.dumps(costs)),
            )

    def rebuild_coverage_and_integrity(self) -> CoverageReport:
        """Recalcula el manifiesto de cobertura e integridad real sobre velas, ticks Bid/Ask y calendario."""
        now_iso = datetime.now(tz=UTC).isoformat()
        items: list[dict[str, Any]] = []
        all_gaps: list[dict[str, Any]] = []

        # Cargar feriados verificables desde calendario descargado antes de auditar velas/ticks
        cal_holidays: set[Any] = set()
        cfiles = sorted(self.cal_dir.glob("*.parquet"))
        cal_df = pd.DataFrame()
        if cfiles:
            cdfs = [pd.read_parquet(f) for f in cfiles]
            cal_df = pd.concat(cdfs, ignore_index=True).drop_duplicates(subset=["event_id"]).sort_values("event_utc")
            cal_holidays = _extract_calendar_holidays_from_df(cal_df)

        verified_periods: list[dict[str, Any]] = []
        partial_periods: list[dict[str, Any]] = []
        unverifiable_periods: list[dict[str, Any]] = []
        tick_audit_by_sym: dict[str, dict[str, Any]] = {}
        confirmed_gaps_count = 0
        unknown_gaps_count = 0

        with self._connect() as conn:
            conn.execute("DELETE FROM integrity_gaps")
            conn.execute("DELETE FROM coverage_summary")

            # 1) Velas y ticks por símbolo
            for sym in ("XAUUSD", "NAS100"):
                m1_df_for_sym = pd.DataFrame(columns=["open_time", "close_time"])
                for tf in ("H1", "M15", "M5", "M1"):
                    folder = self.bars_dir / sym / tf
                    files = sorted(folder.glob("*.parquet"))
                    if not files:
                        row = {
                            "asset": sym,
                            "kind": tf,
                            "earliest_utc": None,
                            "latest_utc": None,
                            "total_rows": 0,
                            "total_chunks": 0,
                            "gap_count": 0,
                            "status": "NO_DATA",
                            "notes": "Sin archivos Parquet descargados",
                        }
                        items.append(row)
                        unverifiable_periods.append({"asset": sym, "kind": tf, "reason": "NO_DATA"})
                        conn.execute(
                            "INSERT INTO coverage_summary VALUES(?, ?, NULL, NULL, 0, 0, 0, 'NO_DATA', ?, ?)",
                            (sym, tf, row["notes"], now_iso),
                        )
                        continue

                    dfs = [pd.read_parquet(f, columns=["open_time", "close_time"]) for f in files]
                    df = pd.concat(dfs, ignore_index=True).drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
                    if tf == "M1":
                        m1_df_for_sym = df
                    earliest = int(df["open_time"].iloc[0])
                    latest = int(df["close_time"].iloc[-1])
                    total_rows = int(len(df))
                    gaps = _detect_df_bar_gaps(df["open_time"].to_numpy(), TIMEFRAME_SECONDS[tf], calendar_holidays=cal_holidays, symbol=sym)
                    unk_tf = 0
                    conf_tf = 0
                    for g0, g1, dur, rsn in gaps:
                        is_unk = "UNVERIFIABLE" in rsn or "DESCONOCID" in rsn
                        if is_unk:
                            unk_tf += 1
                            unknown_gaps_count += 1
                        else:
                            conf_tf += 1
                            confirmed_gaps_count += 1
                        all_gaps.append({"asset": sym, "kind": tf, "gap_start_utc": g0, "gap_end_utc": g1, "duration_sec": dur, "reason": rsn})
                        conn.execute(
                            "INSERT INTO integrity_gaps(asset, kind, gap_start_utc, gap_end_utc, duration_sec, reason) VALUES(?, ?, ?, ?, ?, ?)",
                            (sym, tf, g0, g1, dur, rsn),
                        )

                    if conf_tf > 0:
                        status = "CON_HUECOS"
                        partial_periods.append({"asset": sym, "kind": tf, "start_utc": earliest, "end_utc": latest, "gaps": conf_tf})
                    elif unk_tf > 0:
                        status = "NO_VERIFICABLE"
                        unverifiable_periods.append({"asset": sym, "kind": tf, "start_utc": earliest, "end_utc": latest, "unknown_gaps": unk_tf})
                    else:
                        status = "OK"
                        verified_periods.append({"asset": sym, "kind": tf, "start_utc": earliest, "end_utc": latest, "rows": total_rows})

                    notes = (
                        f"{len(files)} archivos Parquet; {conf_tf} hueco(s) confirmado(s), {unk_tf} cierre(s) de causa desconocida"
                    )
                    row = {
                        "asset": sym,
                        "kind": tf,
                        "earliest_utc": earliest,
                        "latest_utc": latest,
                        "total_rows": total_rows,
                        "total_chunks": len(files),
                        "gap_count": len(gaps),
                        "confirmed_gaps": conf_tf,
                        "unknown_gaps": unk_tf,
                        "status": status,
                        "notes": notes,
                    }
                    items.append(row)
                    conn.execute(
                        "INSERT INTO coverage_summary VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (sym, tf, earliest, latest, total_rows, len(files), len(gaps), status, notes, now_iso),
                    )

                # 2) Auditoría real de ticks Bid/Ask (orden, duplicados, bid/ask, spread, huecos vs velas M1 y sesiones)
                tfolder = self.ticks_dir / sym
                tfiles = sorted(tfolder.glob("*.parquet"))
                if not tfiles:
                    row = {
                        "asset": sym,
                        "kind": "TICKS",
                        "earliest_utc": None,
                        "latest_utc": None,
                        "total_rows": 0,
                        "total_chunks": 0,
                        "gap_count": 0,
                        "status": "NO_DATA",
                        "notes": "Sin ticks históricos descargados",
                    }
                    items.append(row)
                    tick_audit_by_sym[sym] = {"status": "NO_DATA", "total_ticks": 0}
                    unverifiable_periods.append({"asset": sym, "kind": "TICKS", "reason": "NO_DATA"})
                    conn.execute(
                        "INSERT INTO coverage_summary VALUES(?, 'TICKS', NULL, NULL, 0, 0, 0, 'NO_DATA', ?, ?)",
                        (sym, row["notes"], now_iso),
                    )
                else:
                    t_audit, t_gaps = _audit_symbol_ticks(sym, tfiles, m1_df_for_sym, cal_holidays)
                    tick_audit_by_sym[sym] = t_audit
                    for g0, g1, dur, rsn in t_gaps:
                        is_unk = "UNVERIFIABLE" in rsn or "DESCONOCID" in rsn
                        if is_unk:
                            unknown_gaps_count += 1
                        else:
                            confirmed_gaps_count += 1
                        all_gaps.append({"asset": sym, "kind": "TICKS", "gap_start_utc": g0, "gap_end_utc": g1, "duration_sec": dur, "reason": rsn})
                        conn.execute(
                            "INSERT INTO integrity_gaps(asset, kind, gap_start_utc, gap_end_utc, duration_sec, reason) VALUES(?, 'TICKS', ?, ?, ?, ?)",
                            (sym, g0, g1, dur, rsn),
                        )

                    t_status = str(t_audit["status"])
                    if t_status == "OK":
                        verified_periods.append({"asset": sym, "kind": "TICKS", "start_utc": t_audit["earliest_utc"], "end_utc": t_audit["latest_utc"], "rows": t_audit["total_ticks"]})
                    elif t_status in ("CON_HUECOS", "CON_ADVERTENCIAS"):
                        partial_periods.append({"asset": sym, "kind": "TICKS", "start_utc": t_audit["earliest_utc"], "end_utc": t_audit["latest_utc"], "gaps": len(t_gaps)})
                    else:
                        unverifiable_periods.append({"asset": sym, "kind": "TICKS", "start_utc": t_audit["earliest_utc"], "end_utc": t_audit["latest_utc"], "reason": t_audit.get("notes", "")})

                    notes = (
                        f"{t_audit['chunks']} archivos Parquet; cobertura M1={t_audit['m1_bars_covered_pct']}%; "
                        f"dups={t_audit['exact_duplicates']}, mismo_ms={t_audit['same_ms_distinct']}, "
                        f"inválidos={t_audit['invalid_quotes']}, no_mono={t_audit['non_monotonic']}, "
                        f"huecos={len(t_gaps)}"
                    )
                    row = {
                        "asset": sym,
                        "kind": "TICKS",
                        "earliest_utc": t_audit["earliest_utc"],
                        "latest_utc": t_audit["latest_utc"],
                        "total_rows": t_audit["total_ticks"],
                        "total_chunks": t_audit["chunks"],
                        "gap_count": len(t_gaps),
                        "confirmed_gaps": t_audit["confirmed_gaps"],
                        "unknown_gaps": t_audit["unverifiable_gaps"],
                        "status": t_status,
                        "notes": notes,
                        "audit": t_audit,
                    }
                    items.append(row)
                    conn.execute(
                        "INSERT INTO coverage_summary VALUES(?, 'TICKS', ?, ?, ?, ?, ?, ?, ?, ?)",
                        (sym, t_audit["earliest_utc"], t_audit["latest_utc"], t_audit["total_ticks"], t_audit["chunks"], len(t_gaps), t_status, notes, now_iso),
                    )

            # 3) Calendario económico histórico
            if not cal_df.empty:
                c_earliest = int(cal_df["event_utc"].min())
                c_latest = int(cal_df["event_utc"].max())
                c_start_month = _month_start_utc(c_earliest)
                c_end_month = _month_end_utc(c_latest)
                c_rows = int(len(cal_df))
                c_item = {
                    "asset": "USD_CALENDAR",
                    "kind": "CALENDAR",
                    "earliest_utc": c_start_month,
                    "latest_utc": c_end_month,
                    "total_rows": c_rows,
                    "total_chunks": len(cfiles),
                    "gap_count": 0,
                    "status": "OK",
                    "notes": f"{c_rows} eventos reales en {len(cfiles)} archivos mensuales",
                }
                items.append(c_item)
                verified_periods.append({"asset": "USD_CALENDAR", "kind": "CALENDAR", "start_utc": c_start_month, "end_utc": c_end_month, "rows": c_rows})
                conn.execute(
                    "INSERT INTO coverage_summary VALUES('USD_CALENDAR', 'CALENDAR', ?, ?, ?, ?, 0, 'OK', ?, ?)",
                    (c_start_month, c_end_month, c_rows, len(cfiles), c_item["notes"], now_iso),
                )
            else:
                c_item = {
                    "asset": "USD_CALENDAR",
                    "kind": "CALENDAR",
                    "earliest_utc": None,
                    "latest_utc": None,
                    "total_rows": 0,
                    "total_chunks": 0,
                    "gap_count": 0,
                    "status": "NO_DATA",
                    "notes": "Sin eventos históricos de calendario descargados",
                }
                items.append(c_item)
                unverifiable_periods.append({"asset": "USD_CALENDAR", "kind": "CALENDAR", "reason": "NO_DATA"})
                conn.execute(
                    "INSERT INTO coverage_summary VALUES('USD_CALENDAR', 'CALENDAR', NULL, NULL, 0, 0, 0, 'NO_DATA', ?, ?)",
                    (c_item["notes"], now_iso),
                )

            integrity_summary = {
                "version": "1.2.0",
                "verified_periods": verified_periods,
                "partial_periods": partial_periods,
                "unverifiable_periods": unverifiable_periods,
                "confirmed_gaps_count": confirmed_gaps_count,
                "unknown_gaps_count": unknown_gaps_count,
                "tick_audit": tick_audit_by_sym,
                "note": "Auditoría integral de velas, ticks Bid/Ask, calendario US verificable y cierres anticipados explícitos.",
            }
            conn.execute(
                "INSERT OR REPLACE INTO manifest_meta(key, value_json, updated_utc) VALUES('integrity_summary', ?, ?)",
                (json.dumps(integrity_summary, ensure_ascii=False), now_iso),
            )

        specs: dict[str, Any] = {}
        for sym in ("XAUUSD", "NAS100"):
            sp = self.specs_dir / f"{sym}.json"
            if sp.exists():
                specs[sym] = json.loads(sp.read_text(encoding="utf-8"))

        # Priorizar huecos de velas OHLC antes que micro-huecos de ticks para que nunca queden truncados
        bar_first_gaps = sorted(all_gaps, key=lambda g: (1 if g.get("kind") == "TICKS" else 0, int(g.get("gap_start_utc") or 0)))

        joint_hf = _compute_joint_window(items, require_ticks=True, gaps=bar_first_gaps, integrity_summary=integrity_summary)
        joint_m1 = _compute_joint_window(items, require_ticks=False, gaps=bar_first_gaps, integrity_summary=integrity_summary)

        return CoverageReport(
            generated_utc=now_iso,
            items=items,
            gaps=bar_first_gaps[:500],
            specs=specs,
            joint_high_fidelity_period=joint_hf,
            joint_m1_bar_period=joint_m1,
            integrity_summary=integrity_summary,
        )

    def get_cached_coverage(self, recompute_if_empty: bool = True) -> CoverageReport:
        """Lee cobertura e integridad ya calculadas desde manifest.sqlite3 (<5ms) evitando re-escanear Parquets."""
        integrity_summary: dict[str, Any] | None = None
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM coverage_summary").fetchall()
            meta_row = conn.execute("SELECT value_json FROM manifest_meta WHERE key='integrity_summary'").fetchone()
            if meta_row:
                try:
                    integrity_summary = json.loads(str(meta_row["value_json"]))
                except Exception:
                    integrity_summary = None
            if not rows:
                if recompute_if_empty:
                    return self.rebuild_coverage_and_integrity()
                items = []
                gaps = []
                gen_utc = datetime.now(tz=UTC).isoformat()
            else:
                items = [dict(r) for r in rows]
                gen_utc = str(items[0].get("updated_utc") or datetime.now(tz=UTC).isoformat())
                gaps = [dict(r) for r in conn.execute("SELECT asset, kind, gap_start_utc, gap_end_utc, duration_sec, reason FROM integrity_gaps ORDER BY CASE WHEN kind='TICKS' THEN 1 ELSE 0 END, gap_start_utc ASC LIMIT 500").fetchall()]

        specs: dict[str, Any] = {}
        for sym in ("XAUUSD", "NAS100"):
            sp = self.specs_dir / f"{sym}.json"
            if sp.exists():
                specs[sym] = json.loads(sp.read_text(encoding="utf-8"))

        return CoverageReport(
            generated_utc=gen_utc,
            items=items,
            gaps=gaps,
            specs=specs,
            joint_high_fidelity_period=_compute_joint_window(items, require_ticks=True, gaps=gaps, integrity_summary=integrity_summary),
            joint_m1_bar_period=_compute_joint_window(items, require_ticks=False, gaps=gaps, integrity_summary=integrity_summary),
            integrity_summary=integrity_summary,
        )

    def load_bars_df(self, symbol: str, timeframe: str, start_utc: int | None = None, end_utc: int | None = None) -> pd.DataFrame:
        folder = self.bars_dir / symbol / timeframe
        files = sorted(folder.glob("*.parquet"))
        if not files:
            return pd.DataFrame(columns=["open_time", "close_time", "open", "high", "low", "close", "tick_volume", "spread"])
        selected = _filter_monthly_files(files, start_utc, end_utc)
        if not selected:
            return pd.DataFrame(columns=["open_time", "close_time", "open", "high", "low", "close", "tick_volume", "spread"])
        df = pd.concat([pd.read_parquet(f) for f in selected], ignore_index=True)
        df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time")
        if start_utc is not None:
            df = df[df["open_time"] >= start_utc]
        if end_utc is not None:
            df = df[df["open_time"] <= end_utc]
        return df.reset_index(drop=True)

    def load_ticks_df(self, symbol: str, start_utc: int, end_utc: int, columns: list[str] | None = None) -> pd.DataFrame:
        folder = self.ticks_dir / symbol
        files = sorted(folder.glob("*.parquet"))
        cols = columns or ["time_msc", "time_sec", "bid", "ask", "flags"]
        if not files:
            return pd.DataFrame(columns=cols)
        selected = _filter_monthly_files(files, start_utc, end_utc)
        if not selected:
            return pd.DataFrame(columns=cols)
        df = pd.concat([pd.read_parquet(f, columns=cols) for f in selected], ignore_index=True)
        s_ms = int(start_utc) * 1000
        e_ms = int(end_utc) * 1000
        df = df[(df["time_msc"] >= s_ms) & (df["time_msc"] <= e_ms)]
        if not df["time_msc"].is_monotonic_increasing:
            df = df.sort_values("time_msc")
        return df.reset_index(drop=True)

    def load_calendar_events(self, start_utc: int | None = None, end_utc: int | None = None) -> list[dict[str, Any]]:
        files = sorted(self.cal_dir.glob("*.parquet"))
        if not files:
            return []
        selected = _filter_monthly_files(files, start_utc, end_utc)
        if not selected:
            return []
        df = pd.concat([pd.read_parquet(f) for f in selected], ignore_index=True)
        df = df.drop_duplicates(subset=["event_id"]).sort_values("event_utc")
        if start_utc is not None:
            df = df[df["event_utc"] >= start_utc - 86400]
        if end_utc is not None:
            df = df[df["event_utc"] <= end_utc + 86400]
        return df.to_dict(orient="records")


def _month_start_utc(ts_utc: int) -> int:
    dt = datetime.fromtimestamp(ts_utc, tz=UTC)
    return int(datetime(dt.year, dt.month, 1, tzinfo=UTC).timestamp())


def _month_end_utc(ts_utc: int) -> int:
    dt = datetime.fromtimestamp(ts_utc, tz=UTC)
    if dt.month == 12:
        nxt = datetime(dt.year + 1, 1, 1, tzinfo=UTC)
    else:
        nxt = datetime(dt.year, dt.month + 1, 1, tzinfo=UTC)
    return int(nxt.timestamp()) - 1


def _filter_monthly_files(files: list[Path], start_utc: int | None, end_utc: int | None) -> list[Path]:
    if start_utc is None and end_utc is None:
        return files
    s_ym = datetime.fromtimestamp(start_utc, tz=UTC).strftime("%Y-%m") if start_utc is not None else "0000-00"
    e_ym = datetime.fromtimestamp(end_utc, tz=UTC).strftime("%Y-%m") if end_utc is not None else "9999-99"
    return [f for f in files if s_ym <= f.stem <= e_ym]


def _extract_calendar_holidays_from_df(cal_df: pd.DataFrame) -> set[Any]:
    """Extrae fechas NY con eventos verificables de feriado bancario/bursátil desde el calendario económico."""
    out: set[Any] = set()
    if cal_df.empty:
        return out
    kw = ("holiday", "early close", "thanksgiving", "labor day", "christmas", "good friday", "independence day", "memorial day", "juneteenth", "new year")
    for row in cal_df.itertuples(index=False):
        title = str(getattr(row, "title", "") or "").lower()
        if any(k in title for k in kw):
            ev_ts = int(getattr(row, "event_utc", 0) or 0)
            if ev_ts > 0:
                out.add(datetime.fromtimestamp(ev_ts, tz=UTC).astimezone(TZ_NY).date())
    return out


def _classify_discontinuity_reason(
    prev_end_utc: int,
    curr_start_utc: int,
    symbol: str = "",
    calendar_holidays: set[Any] | None = None,
) -> tuple[bool, str, str]:
    """Clasifica si una discontinuidad corresponde a cierre legítimo verificable, hueco confirmado o causa desconocida.

    Retorna: (is_legitimate_closure, category, reason_text).
    """
    diff = int(curr_start_utc - prev_end_utc)
    prev_ny = datetime.fromtimestamp(prev_end_utc, tz=UTC).astimezone(TZ_NY)
    curr_ny = datetime.fromtimestamp(curr_start_utc, tz=UTC).astimezone(TZ_NY)

    is_weekend = (prev_ny.weekday() == 4 and curr_ny.weekday() in (6, 0) and prev_ny.hour >= 15) or (
        prev_ny.weekday() in (4, 5, 6) and diff >= 36 * 3600
    )
    if is_weekend:
        return True, "MARKET_CLOSED", "Cierre de fin de semana"

    is_daily_break = 16 <= prev_ny.hour <= 17 and 17 <= curr_ny.hour <= 18 and diff <= 95 * 60
    if is_daily_break:
        return True, "MAINTENANCE", "Mantenimiento diario rollover 17:00 NY"

    # Cierre anticipado SOLO si coincide con horario real conocido del símbolo
    ec_map = us_known_early_close_ny(prev_ny.date())
    if ec_map:
        close_hhmm = ec_map.get(symbol) if symbol in ec_map else ec_map.get("NAS100")
        if close_hhmm:
            ch, cm = (int(x) for x in close_hhmm.split(":"))
            exp_close_mins = ch * 60 + cm
            prev_mins = prev_ny.hour * 60 + prev_ny.minute
            if prev_mins >= (exp_close_mins - 20) and diff >= 3600:
                return True, "EARLY_CLOSE", f"Cierre anticipado programado ({close_hhmm} NY)"

    # Feriado SOLO si existe respaldo verificable en calendario o feriado US observado (nunca por duración)
    hol_prev = us_observed_holiday(prev_ny.date())
    hol_curr = us_observed_holiday(curr_ny.date())
    is_hol = (
        (hol_prev is not None and hol_prev != "FIN_DE_SEMANA")
        or (hol_curr is not None and hol_curr != "FIN_DE_SEMANA")
        or bool(calendar_holidays and (prev_ny.date() in calendar_holidays or curr_ny.date() in calendar_holidays))
    )
    if is_hol and diff >= 3600:
        return True, "HOLIDAY", "Cierre por feriado verificable"

    # Multi-hora en día hábil sin calendario verificable -> no inventar feriado, marcar cobertura desconocida
    if diff >= 3 * 3600:
        return False, "UNVERIFIABLE_CLOSURE", f"Cierre/pausa extensa {diff}s sin respaldo de calendario (UNVERIFIABLE_DESCONOCIDA)"
    return False, "DATA_MISSING_GAP", f"Hueco intradía confirmado {diff}s (DATA_MISSING_GAP)"


def _detect_df_bar_gaps(
    open_times: Any,
    tf_sec: int,
    calendar_holidays: set[Any] | None = None,
    symbol: str = "",
) -> list[tuple[int, int, int, str]]:
    """Detecta huecos intradía reales e incidentes no verificables excluyendo solo cierres legítimos respaldados."""
    if len(open_times) < 2:
        return []
    gaps: list[tuple[int, int, int, str]] = []
    diffs = open_times[1:] - open_times[:-1]
    bad_idx = (diffs > tf_sec).nonzero()[0]
    for idx in bad_idx:
        prev_t = int(open_times[idx])
        curr_t = int(open_times[idx + 1])
        diff = curr_t - prev_t
        legit, _cat, rsn = _classify_discontinuity_reason(prev_t + tf_sec, curr_t, symbol=symbol, calendar_holidays=calendar_holidays)
        if not legit:
            gaps.append((prev_t + tf_sec, curr_t, diff, rsn))
    return gaps


def _audit_symbol_ticks(
    symbol: str,
    tfiles: list[Path],
    m1_df: pd.DataFrame,
    calendar_holidays: set[Any] | None = None,
) -> tuple[dict[str, Any], list[tuple[int, int, int, str]]]:
    """Audita integridad completa de ticks Bid/Ask reales ya descargados sin re-descargar datos."""
    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000) + 60_000
    min_valid_ms = EARLIEST_SEARCH_UTC * 1000

    total_ticks = 0
    non_monotonic = 0
    exact_duplicates = 0
    same_ms_distinct = 0
    invalid_quotes = 0
    negative_spreads = 0
    incoherent_timestamps = 0
    earliest_ms: int | None = None
    latest_ms: int | None = None
    prev_tail_row: tuple[int, float, float, int] | None = None

    m1_opens = m1_df["open_time"].to_numpy(dtype="int64") if not m1_df.empty else np.empty(0, dtype="int64")
    m1_closes = m1_df["close_time"].to_numpy(dtype="int64") if not m1_df.empty else np.empty(0, dtype="int64")
    m1_covered_bars = 0
    m1_total_window_bars = 0

    all_gaps: list[tuple[int, int, int, str]] = []
    confirmed_gaps = 0
    unverifiable_gaps = 0
    quiet_intervals = 0
    spread_medians: list[float] = []
    max_spread = 0.0

    for tfp in tfiles:
        tdf = pd.read_parquet(tfp, columns=["time_msc", "bid", "ask", "flags"])
        if len(tdf) == 0:
            continue
        tms = tdf["time_msc"].to_numpy(dtype="int64")
        bids = tdf["bid"].to_numpy(dtype="float64")
        asks = tdf["ask"].to_numpy(dtype="float64")
        flags = tdf["flags"].to_numpy(dtype="int64")
        n = int(len(tms))
        total_ticks += n

        f_min = int(tms.min())
        f_max = int(tms.max())
        earliest_ms = f_min if earliest_ms is None else min(earliest_ms, f_min)
        latest_ms = f_max if latest_ms is None else max(latest_ms, f_max)

        # Validaciones de cotización y timestamps
        bad_q = (~np.isfinite(bids)) | (~np.isfinite(asks)) | (bids <= 0.0) | (asks <= 0.0) | (asks < bids)
        invalid_quotes += int(np.count_nonzero(bad_q))
        negative_spreads += int(np.count_nonzero(asks < bids))
        incoherent_timestamps += int(np.count_nonzero((tms < min_valid_ms) | (tms > now_ms)))

        valid_sp = asks[~bad_q] - bids[~bad_q]
        if len(valid_sp) > 0:
            spread_medians.append(float(np.median(valid_sp)))
            max_spread = max(max_spread, float(np.max(valid_sp)))

        # Chequear frontera con archivo mensual anterior
        if prev_tail_row is not None:
            pt, pb, pa_, pf = prev_tail_row
            if tms[0] < pt:
                non_monotonic += 1
            elif tms[0] == pt:
                if bids[0] == pb and asks[0] == pa_ and flags[0] == pf:
                    exact_duplicates += 1
                else:
                    same_ms_distinct += 1
            elif tms[0] - pt >= 120_000:
                g0, g1 = int(pt // 1000), int(tms[0] // 1000)
                # Contar solo barras M1 ÍNTEGRAMENTE contenidas en (g0, g1) para no confundir borde de apertura/cierre
                m1_in = int(np.searchsorted(m1_closes, g1 - 1, side="right") - np.searchsorted(m1_opens, g0 + 60, side="left")) if len(m1_opens) else 0
                if m1_in > 0:
                    confirmed_gaps += 1
                    all_gaps.append((g0, g1, g1 - g0, f"TICK_MISSING_DATA: {m1_in} velas M1 sin ticks Bid/Ask ({g1 - g0}s)"))
                else:
                    legit, cat, rsn = _classify_discontinuity_reason(g0, g1, symbol=symbol, calendar_holidays=calendar_holidays)
                    if not legit:
                        if g1 - g0 < 300:
                            quiet_intervals += 1
                        else:
                            unverifiable_gaps += 1
                            all_gaps.append((g0, g1, g1 - g0, f"UNVERIFIABLE_TICKS: {rsn}"))

        if n >= 2:
            diffs = tms[1:] - tms[:-1]
            non_monotonic += int(np.count_nonzero(diffs < 0))
            same_ms_idx = (diffs == 0).nonzero()[0]
            if len(same_ms_idx) > 0:
                is_ex = (bids[same_ms_idx] == bids[same_ms_idx + 1]) & (asks[same_ms_idx] == asks[same_ms_idx + 1]) & (flags[same_ms_idx] == flags[same_ms_idx + 1])
                dup_cnt = int(np.count_nonzero(is_ex))
                exact_duplicates += dup_cnt
                same_ms_distinct += int(len(same_ms_idx) - dup_cnt)

            gap_idx = (diffs >= 120_000).nonzero()[0]
            for gi in gap_idx:
                g0 = int(tms[gi] // 1000)
                g1 = int(tms[gi + 1] // 1000)
                dur = g1 - g0
                m1_in = int(np.searchsorted(m1_closes, g1 - 1, side="right") - np.searchsorted(m1_opens, g0 + 60, side="left")) if len(m1_opens) else 0
                if m1_in > 0:
                    confirmed_gaps += 1
                    all_gaps.append((g0, g1, dur, f"TICK_MISSING_DATA: {m1_in} velas M1 sin ticks Bid/Ask ({dur}s)"))
                else:
                    legit, _cat, rsn = _classify_discontinuity_reason(g0, g1, symbol=symbol, calendar_holidays=calendar_holidays)
                    if not legit:
                        if dur < 300:
                            quiet_intervals += 1
                        else:
                            unverifiable_gaps += 1
                            all_gaps.append((g0, g1, dur, f"UNVERIFIABLE_TICKS: {rsn}"))

        # Correspondencia vectorizada contra barras M1 dentro de este rango temporal
        if len(m1_opens) > 0:
            s_sec = f_min // 1000
            e_sec = f_max // 1000
            b0 = int(np.searchsorted(m1_opens, s_sec, side="left"))
            b1 = int(np.searchsorted(m1_opens, e_sec, side="right"))
            if b1 > b0:
                sub_o = m1_opens[b0:b1] * 1000
                sub_c = (m1_closes[b0:b1] * 1000) - 1
                idx_l = np.searchsorted(tms, sub_o, side="left")
                idx_r = np.searchsorted(tms, sub_c, side="right")
                m1_total_window_bars += int(b1 - b0)
                m1_covered_bars += int(np.count_nonzero(idx_r > idx_l))

        prev_tail_row = (int(tms[-1]), float(bids[-1]), float(asks[-1]), int(flags[-1]))

    cov_pct = round(100.0 * m1_covered_bars / m1_total_window_bars, 2) if m1_total_window_bars > 0 else 0.0
    earliest_utc = earliest_ms // 1000 if earliest_ms is not None else None
    latest_utc = latest_ms // 1000 if latest_ms is not None else None

    if total_ticks == 0:
        status = "NO_DATA"
    elif confirmed_gaps > 0 or invalid_quotes > 0 or non_monotonic > 0 or incoherent_timestamps > 0:
        status = "CON_HUECOS"
    elif unverifiable_gaps > 0:
        status = "NO_VERIFICABLE"
    elif cov_pct < 95.0 or exact_duplicates > 0:
        status = "CON_ADVERTENCIAS"
    else:
        status = "OK"

    audit = {
        "symbol": symbol,
        "chunks": len(tfiles),
        "total_ticks": total_ticks,
        "earliest_utc": earliest_utc,
        "latest_utc": latest_utc,
        "non_monotonic": non_monotonic,
        "exact_duplicates": exact_duplicates,
        "same_ms_distinct": same_ms_distinct,
        "invalid_quotes": invalid_quotes,
        "negative_spreads": negative_spreads,
        "incoherent_timestamps": incoherent_timestamps,
        "quiet_intervals_under_5m": quiet_intervals,
        "confirmed_gaps": confirmed_gaps,
        "unverifiable_gaps": unverifiable_gaps,
        "m1_bars_in_window": m1_total_window_bars,
        "m1_bars_covered": m1_covered_bars,
        "m1_bars_covered_pct": cov_pct,
        "median_spread_approx": round(float(np.median(spread_medians)), 5) if spread_medians else None,
        "max_spread": round(max_spread, 5),
        "status": status,
        "notes": f"Cobertura M1 {cov_pct}%, huecos={confirmed_gaps}, no_verif={unverifiable_gaps}",
    }
    return audit, all_gaps


def _compute_joint_window(
    items: list[dict[str, Any]],
    require_ticks: bool,
    gaps: list[dict[str, Any]] | None = None,
    integrity_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    req_pairs = [("XAUUSD", "H1"), ("XAUUSD", "M15"), ("XAUUSD", "M5"), ("XAUUSD", "M1"), ("NAS100", "H1"), ("NAS100", "M15"), ("NAS100", "M5"), ("NAS100", "M1")]
    if require_ticks:
        req_pairs.extend([("USD_CALENDAR", "CALENDAR"), ("XAUUSD", "TICKS"), ("NAS100", "TICKS")])

    req_set = set(req_pairs)
    lookup = {(it["asset"], it["kind"]): it for it in items}
    starts = []
    ends = []
    missing = []
    non_ok_assets: list[str] = []
    item_gap_sum = 0
    for a, k in req_pairs:
        it = lookup.get((a, k))
        if not it or it["earliest_utc"] is None or it["latest_utc"] is None:
            missing.append(f"{a}:{k}")
        else:
            starts.append(int(it["earliest_utc"]))
            ends.append(int(it["latest_utc"]))
            st = str(it.get("status") or "OK")
            gc = int(it.get("gap_count") or 0)
            if st != "OK" or gc > 0:
                non_ok_assets.append(f"{a}:{k}({st},huecos={gc})")
            item_gap_sum += gc

    if missing or not starts or max(starts) >= min(ends):
        return {
            "available": False,
            "effectively_verifiable": False,
            "verifiable_status": "NO_VERIFICABLE",
            "start_utc": None,
            "end_utc": None,
            "nominal_start_utc": None,
            "nominal_end_utc": None,
            "internal_discontinuities_count": 0,
            "internal_discontinuity_seconds": 0,
            "largest_continuous_verifiable_segment": None,
            "missing": missing,
            "reason": f"Falta cobertura en {', '.join(missing)}" if missing else "Sin intersección temporal común",
        }

    j_start = max(starts)
    j_end = min(ends)
    nom_days = round((j_end - j_start) / 86400.0, 2)

    # Inspeccionar discontinuidades internas dentro de la ventana nominal [j_start, j_end]
    internal_gaps: list[tuple[int, int]] = []
    for g in (gaps or []):
        ak = (str(g.get("asset") or ""), str(g.get("kind") or ""))
        if ak not in req_set:
            continue
        gs = int(g.get("gap_start_utc") or 0)
        ge = int(g.get("gap_end_utc") or 0)
        if ge > j_start and gs < j_end and ge > gs:
            internal_gaps.append((max(j_start, gs), min(j_end, ge)))

    # Fusionar intervalos de huecos internos y calcular tramo continuo más largo sin huecos
    merged_gaps: list[tuple[int, int]] = []
    for gs, ge in sorted(internal_gaps):
        if not merged_gaps or gs > merged_gaps[-1][1]:
            merged_gaps.append((gs, ge))
        else:
            merged_gaps[-1] = (merged_gaps[-1][0], max(merged_gaps[-1][1], ge))

    gap_total_sec = sum(ge - gs for gs, ge in merged_gaps)
    cursor = j_start
    best_seg = (j_start, j_start)
    for gs, ge in merged_gaps:
        if gs > cursor and (gs - cursor) > (best_seg[1] - best_seg[0]):
            best_seg = (cursor, gs)
        cursor = max(cursor, ge)
    if j_end > cursor and (j_end - cursor) > (best_seg[1] - best_seg[0]):
        best_seg = (cursor, j_end)

    tick_bad = False
    if require_ticks and integrity_summary:
        ta = integrity_summary.get("tick_audit") or {}
        for sym_k in ("XAUUSD", "NAS100"):
            ts_info = ta.get(sym_k) or {}
            if int(ts_info.get("invalid_quotes") or 0) > 0 or int(ts_info.get("unverifiable_gaps") or 0) > 0:
                tick_bad = True

    internal_count = max(len(internal_gaps), item_gap_sum if non_ok_assets and not internal_gaps else 0)
    effectively_verifiable = (internal_count == 0) and (not non_ok_assets) and (not tick_bad)
    v_status = "VERIFICADA_CONTINUA" if effectively_verifiable else "NOMINAL_CON_DISCONTINUIDADES"
    seg_days = round((best_seg[1] - best_seg[0]) / 86400.0, 2)
    largest_seg = {
        "start_utc": best_seg[0],
        "end_utc": best_seg[1],
        "start_iso": datetime.fromtimestamp(best_seg[0], tz=UTC).isoformat(),
        "end_iso": datetime.fromtimestamp(best_seg[1], tz=UTC).isoformat(),
        "days": seg_days,
    }
    if effectively_verifiable:
        reason = "Cobertura conjunta continua verificada (0 discontinuidades internas)"
    else:
        reason = (
            f"Cobertura temporal nominal con {internal_count} discontinuidad(es) interna(s) "
            f"({', '.join(non_ok_assets) if non_ok_assets else 'huecos internos'}); "
            f"tramo continuo verificable máx.: {seg_days} días"
        )

    return {
        "available": True,
        "effectively_verifiable": effectively_verifiable,
        "verifiable_status": v_status,
        "start_utc": j_start,
        "end_utc": j_end,
        "start_iso": datetime.fromtimestamp(j_start, tz=UTC).isoformat(),
        "end_iso": datetime.fromtimestamp(j_end, tz=UTC).isoformat(),
        "days": nom_days,
        "nominal_start_utc": j_start,
        "nominal_end_utc": j_end,
        "nominal_days": nom_days,
        "internal_discontinuities_count": internal_count,
        "internal_discontinuity_seconds": gap_total_sec,
        "largest_continuous_verifiable_segment": largest_seg,
        "affected_series": non_ok_assets,
        "missing": [],
        "reason": reason,
    }


def _merge_write_monthly_parquet(folder: Path, df: pd.DataFrame, ts_col: str, dedupe_subset: list[str] | None, chunk_start_ms_or_sec: int, chunk_end_ms_or_sec: int) -> list[Path]:
    """Escribe datos por mes calendario UTC preservando filas previas fuera de la ventana del chunk."""
    if df.empty:
        return []
    dt_series = pd.to_datetime(df[ts_col], unit="ms" if ts_col == "time_msc" else "s", utc=True)
    df = df.copy()
    df["_ym"] = dt_series.dt.strftime("%Y-%m")
    written: list[Path] = []
    for ym, grp in df.groupby("_ym"):
        out_path = folder / f"{ym}.parquet"
        clean_grp = grp.drop(columns=["_ym"])
        if out_path.exists():
            old_df = pd.read_parquet(out_path)
            # Reemplazar únicamente el rango exacto del chunk para ser idempotente y conservar ticks idénticos en ms
            keep_old = old_df[(old_df[ts_col] < chunk_start_ms_or_sec) | (old_df[ts_col] >= chunk_end_ms_or_sec)]
            merged = pd.concat([keep_old, clean_grp], ignore_index=True)
        else:
            merged = clean_grp
        if dedupe_subset:
            merged = merged.drop_duplicates(subset=dedupe_subset)
        merged = merged.sort_values(ts_col).reset_index(drop=True)
        pq.write_table(pa.Table.from_pandas(merged, preserve_index=False), out_path, compression="snappy")
        written.append(out_path)
    return written


class HistoricalDownloader:
    """Descarga incremental y reanudable del máximo historial disponible en MT5 y calendario económico."""

    def __init__(
        self,
        warehouse: HistoryWarehouse,
        cfg: dict[str, Any],
        gw: MT5Gateway | None = None,
    ) -> None:
        self.wh = warehouse
        self.cfg = cfg
        self.gw = gw or RealMT5Gateway()

    def download_all(
        self,
        include_ticks: bool = True,
        include_calendar: bool = True,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> CoverageReport:
        """Descubre y descarga automáticamente el máximo historial accesible para XAUUSD y NAS100."""
        if not self.gw.initialize():
            raise RuntimeError(f"No se pudo conectar a MetaTrader 5 para descarga histórica: {self.gw.last_error()}")

        try:
            acct = self.gw.validate_account(str(self.cfg["broker"]), True, True, True, False)
            if not acct.ok:
                raise RuntimeError(f"Cuenta MT5 inválida para descarga: {acct.reason}")

            now_utc = int(datetime.now(tz=UTC).timestamp())
            # 1) Especificaciones reales y costos
            for sym in ("XAUUSD", "NAS100"):
                bsym = self.cfg["symbols"][sym]["broker_symbol"]
                spec = self.gw.ensure_symbol(bsym)
                if spec is None:
                    raise RuntimeError(f"Símbolo {bsym} no disponible en MT5")
                costs = {
                    "commission_round_trip_per_lot": self.cfg["execution"]["commission_round_trip_per_lot"][sym],
                    "slippage_buffer_ticks": self.cfg["execution"]["slippage_buffer_ticks"][sym],
                }
                self.wh.save_spec_snapshot(sym, spec, costs)

            # 2) Velas históricas (retrocediendo por bloques hasta detectar inicio real)
            for sym in ("XAUUSD", "NAS100"):
                bsym = self.cfg["symbols"][sym]["broker_symbol"]
                for tf in ("H1", "M15", "M5", "M1"):
                    if cancel_check and cancel_check():
                        return self.wh.rebuild_coverage_and_integrity()
                    self._download_bars_backward(sym, bsym, tf, now_utc, progress_cb, cancel_check)

            # 3) Ticks históricos Bid/Ask
            if include_ticks:
                for sym in ("XAUUSD", "NAS100"):
                    bsym = self.cfg["symbols"][sym]["broker_symbol"]
                    if cancel_check and cancel_check():
                        return self.wh.rebuild_coverage_and_integrity()
                    self._download_ticks_backward(sym, bsym, now_utc, progress_cb, cancel_check)

            # 4) Calendario económico histórico verificable
            if include_calendar:
                cov_pre = self.wh.rebuild_coverage_and_integrity()
                earliest_bar = min(
                    (it["earliest_utc"] for it in cov_pre.items if it["earliest_utc"] is not None),
                    default=now_utc - 90 * 86400,
                )
                self._download_calendar_backward(earliest_bar, now_utc, progress_cb, cancel_check)

            return self.wh.rebuild_coverage_and_integrity()
        finally:
            self.gw.shutdown()

    def _download_bars_backward(
        self,
        symbol: str,
        broker_symbol: str,
        tf: str,
        now_utc: int,
        progress_cb: Callable[[dict[str, Any]], None] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> None:
        chunk_sec = BAR_CHUNK_DAYS[tf] * 86400
        # Alinear fin al borde actual + 1h para incluir últimas velas cerradas
        cursor_end = ((now_utc // chunk_sec) + 1) * chunk_sec
        empty_streak = 0
        folder = self.wh.bars_dir / symbol / tf
        folder.mkdir(parents=True, exist_ok=True)
        tf_sec = TIMEFRAME_SECONDS[tf]

        while cursor_end > EARLIEST_SEARCH_UTC:
            if cancel_check and cancel_check():
                break
            cursor_start = max(EARLIEST_SEARCH_UTC, cursor_end - chunk_sec)
            chunk_id = f"BARS:{symbol}:{tf}:{cursor_start}:{cursor_end}"
            existing = self.wh.get_chunk(chunk_id)
            is_open_tail = cursor_end > now_utc - 3600

            if existing and existing["status"] == "COMPLETE" and not is_open_tail:
                empty_streak = 0
                cursor_end = cursor_start
                continue
            if existing and existing["status"] == "EMPTY" and not is_open_tail:
                empty_streak += 1
                if empty_streak >= 4:
                    break
                cursor_end = cursor_start
                continue

            bars = None
            last_err = ""
            for attempt in range(3):
                bars = self.gw.get_bars_range(
                    symbol,
                    broker_symbol,
                    tf,
                    datetime.fromtimestamp(cursor_start, tz=UTC),
                    datetime.fromtimestamp(min(cursor_end, now_utc), tz=UTC),
                )
                if bars is not None:
                    break
                last_err = str(self.gw.last_error())
                time.sleep(0.35 * (attempt + 1))

            if bars is None:
                self.wh.upsert_chunk(chunk_id, symbol, tf, cursor_start, cursor_end, "ERROR", 0, None, None, 0, "", last_err)
                cursor_end = cursor_start
                continue

            valid_bars = [b for b in bars if cursor_start <= b.open_time < cursor_end]
            if not valid_bars:
                empty_streak += 1
                self.wh.upsert_chunk(chunk_id, symbol, tf, cursor_start, cursor_end, "EMPTY", 0, None, None, 0, "")
                if progress_cb:
                    progress_cb({"stage": "BARS", "symbol": symbol, "kind": tf, "chunk_start": cursor_start, "rows": 0, "status": "EMPTY"})
                if empty_streak >= 4:
                    break
                cursor_end = cursor_start
                continue

            empty_streak = 0
            df = pd.DataFrame(
                [
                    {
                        "open_time": b.open_time,
                        "close_time": b.close_time,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "tick_volume": b.tick_volume,
                        "spread": b.spread,
                    }
                    for b in valid_bars
                ]
            )
            written = _merge_write_monthly_parquet(folder, df, "open_time", ["open_time"], cursor_start, cursor_end)
            gaps = _detect_df_bar_gaps(df["open_time"].sort_values().to_numpy(), tf_sec)
            self.wh.upsert_chunk(
                chunk_id,
                symbol,
                tf,
                cursor_start,
                cursor_end,
                "COMPLETE",
                len(df),
                int(df["open_time"].min()),
                int(df["close_time"].max()),
                len(gaps),
                str(written[-1]) if written else "",
            )
            if progress_cb:
                progress_cb({"stage": "BARS", "symbol": symbol, "kind": tf, "chunk_start": cursor_start, "chunk_end": cursor_end, "rows": len(df), "status": "COMPLETE"})
            cursor_end = cursor_start

    def _download_ticks_backward(
        self,
        symbol: str,
        broker_symbol: str,
        now_utc: int,
        progress_cb: Callable[[dict[str, Any]], None] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> None:
        import MetaTrader5 as mt5

        chunk_sec = 86400  # 1 día por bloque para respetar memoria y límites MT5
        cursor_end = ((now_utc // chunk_sec) + 1) * chunk_sec
        empty_weekdays = 0
        folder = self.wh.ticks_dir / symbol
        folder.mkdir(parents=True, exist_ok=True)
        # No buscar más allá del primer bar M1 disponible si existe
        m1_cov = self.wh.load_bars_df(symbol, "M1")
        min_limit = int(m1_cov["open_time"].min()) if not m1_cov.empty else now_utc - 365 * 86400

        while cursor_end > max(EARLIEST_SEARCH_UTC, min_limit - 86400):
            if cancel_check and cancel_check():
                break
            cursor_start = max(EARLIEST_SEARCH_UTC, cursor_end - chunk_sec)
            chunk_id = f"TICKS:{symbol}:{cursor_start}:{cursor_end}"
            existing = self.wh.get_chunk(chunk_id)
            is_open_tail = cursor_end > now_utc - 3600

            if existing and existing["status"] == "COMPLETE" and not is_open_tail:
                empty_weekdays = 0
                cursor_end = cursor_start
                continue
            if existing and existing["status"] == "EMPTY" and not is_open_tail:
                if datetime.fromtimestamp(cursor_start, tz=UTC).weekday() < 5:
                    empty_weekdays += 1
                    if empty_weekdays >= 10:
                        break
                cursor_end = cursor_start
                continue

            raw = None
            last_err = ""
            # Usar copy_ticks_range directamente si es RealMT5Gateway o mock compatible
            for attempt in range(3):
                s_dt = utc_to_mt5_server_dt(datetime.fromtimestamp(cursor_start, tz=UTC))
                e_dt = utc_to_mt5_server_dt(datetime.fromtimestamp(min(cursor_end, now_utc), tz=UTC))
                if hasattr(self.gw, "copy_ticks_range"):
                    raw = self.gw.copy_ticks_range(broker_symbol, s_dt, e_dt)
                elif hasattr(self.gw, "mt5"):
                    raw = self.gw.mt5.copy_ticks_range(broker_symbol, s_dt, e_dt, mt5.COPY_TICKS_INFO)
                else:
                    raw = []
                if raw is not None:
                    break
                last_err = str(self.gw.last_error())
                time.sleep(0.35 * (attempt + 1))

            if raw is None:
                self.wh.upsert_chunk(chunk_id, symbol, "TICKS", cursor_start, cursor_end, "ERROR", 0, None, None, 0, "", last_err)
                cursor_end = cursor_start
                continue

            if len(raw) == 0:
                if datetime.fromtimestamp(cursor_start, tz=UTC).weekday() < 5:
                    empty_weekdays += 1
                self.wh.upsert_chunk(chunk_id, symbol, "TICKS", cursor_start, cursor_end, "EMPTY", 0, None, None, 0, "")
                if progress_cb:
                    progress_cb({"stage": "TICKS", "symbol": symbol, "kind": "TICKS", "chunk_start": cursor_start, "rows": 0, "status": "EMPTY"})
                if empty_weekdays >= 10:
                    break
                cursor_end = cursor_start
                continue

            empty_weekdays = 0
            # Vectorizar conversión server_msc -> UTC_msc con el offset de la ventana diaria
            arr_t_msc = raw["time_msc"]
            arr_bid = raw["bid"]
            arr_ask = raw["ask"]
            arr_flags = raw["flags"]
            # Calcular offset por los extremos del día (solo cambia 1h en 2 domingos al año; si cambia dentro del día usar función exacta)
            off_s = mt5_server_msc_to_utc_msc(int(arr_t_msc[0])) - int(arr_t_msc[0])
            off_e = mt5_server_msc_to_utc_msc(int(arr_t_msc[-1])) - int(arr_t_msc[-1])
            if off_s == off_e:
                utc_msc = arr_t_msc.astype("int64") + off_s
            else:
                utc_msc = pd.Series([mt5_server_msc_to_utc_msc(int(x)) for x in arr_t_msc], dtype="int64").to_numpy()

            s_ms = cursor_start * 1000
            e_ms = cursor_end * 1000
            mask = (utc_msc >= s_ms) & (utc_msc < e_ms) & (arr_bid > 0) & (arr_ask > arr_bid)
            df = pd.DataFrame(
                {
                    "time_msc": utc_msc[mask],
                    "time_sec": (utc_msc[mask] // 1000).astype("int64"),
                    "bid": arr_bid[mask].astype("float64"),
                    "ask": arr_ask[mask].astype("float64"),
                    "flags": arr_flags[mask].astype("int32"),
                }
            )
            if df.empty:
                if datetime.fromtimestamp(cursor_start, tz=UTC).weekday() < 5:
                    empty_weekdays += 1
                self.wh.upsert_chunk(chunk_id, symbol, "TICKS", cursor_start, cursor_end, "EMPTY", 0, None, None, 0, "")
                if empty_weekdays >= 10:
                    break
                cursor_end = cursor_start
                continue

            written = _merge_write_monthly_parquet(folder, df, "time_msc", None, s_ms, e_ms)
            self.wh.upsert_chunk(
                chunk_id,
                symbol,
                "TICKS",
                cursor_start,
                cursor_end,
                "COMPLETE",
                len(df),
                int(df["time_sec"].min()),
                int(df["time_sec"].max()),
                0,
                str(written[-1]) if written else "",
            )
            if progress_cb:
                progress_cb({"stage": "TICKS", "symbol": symbol, "kind": "TICKS", "chunk_start": cursor_start, "chunk_end": cursor_end, "rows": len(df), "status": "COMPLETE"})
            cursor_end = cursor_start

    def _download_calendar_backward(
        self,
        earliest_target_utc: int,
        now_utc: int,
        progress_cb: Callable[[dict[str, Any]], None] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> None:
        """Descarga eventos económicos históricos reales mes a mes desde TradingView + Faireconomy."""
        before_m = int(self.cfg["news"]["block_before_minutes"])
        after_m = int(self.cfg["news"]["block_after_minutes"])

        now_dt = datetime.fromtimestamp(now_utc, tz=UTC)
        cur_y, cur_m = now_dt.year, now_dt.month
        min_dt = datetime.fromtimestamp(earliest_target_utc, tz=UTC)
        min_ym = (min_dt.year, min_dt.month)

        headers = {
            "User-Agent": "Mozilla/5.0",
            "Origin": "https://www.tradingview.com",
            "Referer": "https://www.tradingview.com/",
        }
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            while (cur_y, cur_m) >= min_ym:
                if cancel_check and cancel_check():
                    break
                m_start = datetime(cur_y, cur_m, 1, tzinfo=UTC)
                if cur_m == 12:
                    m_end = datetime(cur_y + 1, 1, 1, tzinfo=UTC) - timedelta(seconds=1)
                else:
                    m_end = datetime(cur_y, cur_m + 1, 1, tzinfo=UTC) - timedelta(seconds=1)

                s_u = int(m_start.timestamp())
                e_u = int(m_end.timestamp())
                ym = f"{cur_y:04d}-{cur_m:02d}"
                chunk_id = f"CAL:USD:{ym}"
                existing = self.wh.get_chunk(chunk_id)
                is_current_month = (cur_y, cur_m) == (now_dt.year, now_dt.month)

                if existing and existing["status"] == "COMPLETE" and not is_current_month:
                    cur_y, cur_m = (cur_y - 1, 12) if cur_m == 1 else (cur_y, cur_m - 1)
                    continue

                events: list[dict[str, Any]] = []
                err_msg = ""
                url = (
                    "https://economic-calendar.tradingview.com/events"
                    f"?from={m_start.strftime('%Y-%m-%dT00:00:00.000Z')}"
                    f"&to={m_end.strftime('%Y-%m-%dT23:59:59.000Z')}&countries=US"
                )
                for attempt in range(3):
                    try:
                        resp = client.get(url, headers=headers)
                        if resp.status_code == 200:
                            raw_list = resp.json().get("result") or []
                            for item in raw_list:
                                imp_num = item.get("importance", 0)
                                imp_str = "High" if imp_num >= 1 else ("Medium" if imp_num == 0 else "Low")
                                date_s = str(item.get("date") or "")
                                title = str(item.get("title") or "").strip()
                                curr = str(item.get("currency") or "USD").upper()
                                if not date_s or not title:
                                    continue
                                ev_utc = int(datetime.fromisoformat(date_s.replace("Z", "+00:00")).astimezone(UTC).timestamp())
                                eid = hashlib.sha256(f"{curr}|{imp_str}|{ev_utc}|{title}".encode("utf-8")).hexdigest()[:24]
                                events.append(
                                    {
                                        "event_id": eid,
                                        "title": title,
                                        "currency": curr,
                                        "impact": imp_str,
                                        "event_utc": ev_utc,
                                        "block_start_utc": ev_utc - before_m * 60,
                                        "block_end_utc": ev_utc + after_m * 60,
                                        "source": "TRADINGVIEW_CALENDAR_API",
                                        "forecast": str(item.get("forecast") if item.get("forecast") is not None else ""),
                                        "previous": str(item.get("previous") if item.get("previous") is not None else ""),
                                    }
                                )
                            break
                        err_msg = f"HTTP {resp.status_code}"
                    except Exception as exc:
                        err_msg = str(exc)
                    time.sleep(0.4 * (attempt + 1))

                # Fusionar con Faireconomy para el mes actual (captura también eventos Holiday / etiquetas FF)
                if is_current_month:
                    try:
                        r_ff = client.get(str(self.cfg["news"]["primary_url"]))
                        if r_ff.status_code == 200 and isinstance(r_ff.json(), list):
                            ff_evs = parse_calendar_events_faireconomy(r_ff.json(), before_m, after_m, "FAIRECONOMY_FF_JSON")
                            for fe in ff_evs:
                                if s_u <= fe["event_utc"] <= e_u:
                                    events.append({k: fe[k] for k in ("event_id", "title", "currency", "impact", "event_utc", "block_start_utc", "block_end_utc", "source", "forecast", "previous")})
                    except Exception:
                        pass

                if events:
                    df = pd.DataFrame(events).drop_duplicates(subset=["event_id"]).sort_values("event_utc").reset_index(drop=True)
                    out_p = self.wh.cal_dir / f"{ym}.parquet"
                    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), out_p, compression="snappy")
                    self.wh.upsert_chunk(chunk_id, "USD_CALENDAR", "CALENDAR", s_u, e_u, "COMPLETE", len(df), int(df["event_utc"].min()), int(df["event_utc"].max()), 0, str(out_p))
                    if progress_cb:
                        progress_cb({"stage": "CALENDAR", "symbol": "USD", "kind": ym, "rows": len(df), "status": "COMPLETE"})
                else:
                    self.wh.upsert_chunk(chunk_id, "USD_CALENDAR", "CALENDAR", s_u, e_u, "ERROR" if err_msg else "EMPTY", 0, None, None, 0, "", err_msg)

                cur_y, cur_m = (cur_y - 1, 12) if cur_m == 1 else (cur_y, cur_m - 1)
