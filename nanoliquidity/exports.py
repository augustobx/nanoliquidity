"""Exportaciones CSV, JSON, informe de auditoría y paquete ZIP de diagnóstico sin credenciales."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from datetime import datetime
from typing import Any

from .accounting import AccountingService, resolve_period_bounds
from .config import config_public_view
from .db import Database
from .time_utils import TZ_ARG, UTC


def _csv_safe(val: Any) -> Any:
    if isinstance(val, str) and val.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + val
    return val


def dicts_to_csv_bytes(rows: list[dict[str, Any]], columns: list[str]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        safe = {c: _csv_safe(r.get(c, "")) for c in columns}
        writer.writerow(safe)
    return buf.getvalue().encode("utf-8-sig")


class ExportService:
    """Genera exportaciones completas y reproducibles para auditoría externa."""

    def __init__(self, db: Database, cfg_getter: Any) -> None:
        self.db = db
        self.cfg_getter = cfg_getter
        self.accounting = AccountingService(db)

    def export_trades_csv(self, preset: str = "all", custom_from: str = "", custom_to: str = "") -> bytes:
        rep = self.accounting.get_history_report(preset, custom_from, custom_to)
        cols = [
            "position_id", "ticket", "modality", "magic", "symbol", "direction", "volume",
            "open_time_utc", "close_time_utc", "requested_entry", "entry_price", "exit_price",
            "sl_initial", "tp_initial", "expected_rr", "fill_rr", "risk_usd",
            "commission_total", "swap_total", "fee_total", "gross_pnl", "net_pnl",
            "close_reason", "duration_seconds", "mfe_usd", "mae_usd", "mfe_r", "mae_r",
            "excursion_samples", "excursion_quality", "session_name", "entry_reason", "setup_id",
            "setup_type", "tp_method", "order_ticket", "limit_emitted_utc", "target_liquidity_id",
            "h4_bias", "h1_bias", "m15_bias",
        ]
        return dicts_to_csv_bytes(rep["positions"], cols)

    def export_deals_csv(self, preset: str = "all", custom_from: str = "", custom_to: str = "") -> bytes:
        rep = self.accounting.get_history_report(preset, custom_from, custom_to)
        cols = [
            "deal_ticket", "order_ticket", "position_id", "modality", "magic", "symbol",
            "entry_type", "deal_type", "volume", "price", "profit", "commission",
            "swap", "fee", "net_pnl", "deal_time_utc", "comment", "reason_code",
        ]
        return dicts_to_csv_bytes(rep["deals"], cols)

    def export_signals_csv(self, preset: str = "all", custom_from: str = "", custom_to: str = "") -> bytes:
        start_utc, end_utc, _, _ = resolve_period_bounds(preset, custom_from, custom_to)
        start_iso = datetime.fromtimestamp(start_utc, tz=UTC).isoformat()
        end_iso = datetime.fromtimestamp(end_utc, tz=UTC).isoformat()
        rows = self.db.query_all(
            "SELECT * FROM signals WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc DESC",
            (start_iso, end_iso),
        )
        cols = [
            "signal_id", "ts_utc", "setup_id", "modality", "symbol", "direction",
            "accepted", "decision_reason", "rejected_only_by_h1", "shared_key",
            "entry_est", "sl_price", "tp_price", "expected_rr", "risk_usd", "session_name",
        ]
        return dicts_to_csv_bytes(rows, cols)

    def export_setups_json(self, preset: str = "all", custom_from: str = "", custom_to: str = "") -> bytes:
        start_utc, end_utc, date_from, date_to = resolve_period_bounds(preset, custom_from, custom_to)
        start_iso = datetime.fromtimestamp(start_utc, tz=UTC).isoformat()
        end_iso = datetime.fromtimestamp(end_utc, tz=UTC).isoformat()
        setups = self.db.query_all(
            "SELECT * FROM setups WHERE created_utc >= ? AND created_utc < ? ORDER BY created_utc DESC",
            (start_iso, end_iso),
        )
        transitions = self.db.query_all(
            "SELECT * FROM setup_transitions WHERE ts_utc >= ? AND ts_utc < ? ORDER BY id ASC",
            (start_iso, end_iso),
        )
        payload = {"date_from": date_from, "date_to": date_to, "setups": setups, "transitions": transitions}
        return json.dumps(payload, indent=2, ensure_ascii=False, default=str).encode("utf-8")

    def export_stats_json(self, preset: str = "all", custom_from: str = "", custom_to: str = "") -> bytes:
        hist = self.accounting.get_history_report(preset, custom_from, custom_to)
        comp = self.accounting.get_comparisons_report(preset, custom_from, custom_to)
        payload = {
            "generated_utc": datetime.now(tz=UTC).isoformat(),
            "period": {"preset": preset, "date_from": hist["date_from"], "date_to": hist["date_to"]},
            "summary": hist["summary"],
            "daily": hist["daily"],
            "comparisons": comp,
        }
        return json.dumps(payload, indent=2, ensure_ascii=False, default=str).encode("utf-8")

    def export_config_json(self) -> bytes:
        cfg = config_public_view(self.cfg_getter())
        versions = self.db.query_all("SELECT * FROM config_versions ORDER BY id DESC LIMIT 100")
        return json.dumps({"active_config": cfg, "history": versions}, indent=2, ensure_ascii=False, default=str).encode("utf-8")

    def export_audit_report(self, preset: str = "all", custom_from: str = "", custom_to: str = "") -> bytes:
        start_utc, end_utc, date_from, date_to = resolve_period_bounds(preset, custom_from, custom_to)
        start_iso = datetime.fromtimestamp(start_utc, tz=UTC).isoformat()
        end_iso = datetime.fromtimestamp(end_utc, tz=UTC).isoformat()
        events = self.db.query_all(
            "SELECT * FROM audit_events WHERE ts_utc >= ? AND ts_utc < ? ORDER BY id DESC",
            (start_iso, end_iso),
        )
        attempts = self.db.query_all(
            "SELECT * FROM execution_attempts WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc DESC",
            (start_iso, end_iso),
        )
        news_health = self.db.query_one("SELECT * FROM news_health WHERE id=1")
        engine_state = self.db.query_one("SELECT * FROM engine_state WHERE id=1")
        payload = {
            "report_type": "INFORME_AUDITORIA_NANOLIQUIDITY_V1",
            "generated_utc": datetime.now(tz=UTC).isoformat(),
            "generated_arg": datetime.now(tz=TZ_ARG).isoformat(),
            "period": {"from": date_from, "to": date_to},
            "engine_state": engine_state,
            "news_health": news_health,
            "execution_attempts": attempts,
            "audit_events": events,
        }
        return json.dumps(payload, indent=2, ensure_ascii=False, default=str).encode("utf-8")

    def export_diagnostic_zip(self, preset: str = "all", custom_from: str = "", custom_to: str = "") -> bytes:
        """Empaqueta toda la evidencia de auditoría en ZIP, excluyendo estrictamente credenciales/tokens."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("operaciones.csv", self.export_trades_csv(preset, custom_from, custom_to))
            zf.writestr("deals.csv", self.export_deals_csv(preset, custom_from, custom_to))
            zf.writestr("senales.csv", self.export_signals_csv(preset, custom_from, custom_to))
            zf.writestr("setups.json", self.export_setups_json(preset, custom_from, custom_to))
            zf.writestr("estadisticas.json", self.export_stats_json(preset, custom_from, custom_to))
            zf.writestr("configuracion.json", self.export_config_json())
            zf.writestr("informe_auditoria.json", self.export_audit_report(preset, custom_from, custom_to))
            levels = self.db.query_all("SELECT * FROM liquidity_levels ORDER BY available_from_utc DESC LIMIT 500")
            sessions = self.db.query_all("SELECT * FROM sessions ORDER BY start_utc DESC LIMIT 200")
            ors = self.db.query_all("SELECT * FROM opening_ranges ORDER BY start_utc DESC LIMIT 100")
            news = self.db.query_all("SELECT * FROM news_events ORDER BY event_utc DESC LIMIT 500")
            zf.writestr("niveles_liquidez.json", json.dumps(levels, indent=2, ensure_ascii=False, default=str))
            zf.writestr("sesiones.json", json.dumps(sessions, indent=2, ensure_ascii=False, default=str))
            zf.writestr("opening_ranges.json", json.dumps(ors, indent=2, ensure_ascii=False, default=str))
            zf.writestr("calendario_economico.json", json.dumps(news, indent=2, ensure_ascii=False, default=str))
            try:
                orders_rows = self.db.query_all("SELECT * FROM orders ORDER BY rowid DESC LIMIT 300")
                smc_z = self.db.query_all("SELECT * FROM smc_zones ORDER BY available_from_utc DESC LIMIT 300")
                zf.writestr("ordenes_limit.json", json.dumps(orders_rows, indent=2, ensure_ascii=False, default=str))
                zf.writestr("zonas_smc.json", json.dumps(smc_z, indent=2, ensure_ascii=False, default=str))
            except Exception:
                pass
        return buf.getvalue()
