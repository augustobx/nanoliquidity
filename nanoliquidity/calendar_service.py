"""Servicio real y verificable de calendario económico con política estricta de cobertura y vigencia."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx

from .clock import Clock, RealClock
from .db import Database
from .time_utils import TZ_ARG, TZ_NY, UTC


@dataclass
class CalendarHealth:
    status: str  # OK | STALE | COVERAGE_MISSING | UNAVAILABLE
    source: str
    last_attempt_utc: str
    last_success_utc: str | None
    coverage_start_utc: int | None
    coverage_end_utc: int | None
    event_count: int
    detail: str


@dataclass
class NewsBlockResult:
    blocked: bool
    reason: str
    blocking_event: dict[str, Any] | None
    upcoming_events: list[dict[str, Any]]
    health: CalendarHealth


def parse_calendar_events_faireconomy(raw_items: list[dict[str, Any]], block_before_min: int, block_after_min: int, source: str) -> list[dict[str, Any]]:
    """Normaliza eventos reales de Faireconomy/ForexFactory JSON preservando zona horaria exacta."""
    fetched = datetime.now(tz=UTC).isoformat()
    parsed: list[dict[str, Any]] = []
    for item in raw_items:
        date_str = str(item.get("date") or "").strip()
        title = str(item.get("title") or "").strip()
        currency = str(item.get("country") or "").strip().upper()
        impact = str(item.get("impact") or "").strip().title()
        if not date_str or not title or not currency:
            continue
        try:
            dt = datetime.fromisoformat(date_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            ev_utc = int(dt.astimezone(UTC).timestamp())
        except ValueError:
            continue
        eid = hashlib.sha256(f"{currency}|{impact}|{ev_utc}|{title}".encode("utf-8")).hexdigest()[:24]
        parsed.append(
            {
                "event_id": eid,
                "title": title,
                "currency": currency,
                "impact": impact,
                "event_utc": ev_utc,
                "block_start_utc": ev_utc - block_before_min * 60,
                "block_end_utc": ev_utc + block_after_min * 60,
                "source": source,
                "forecast": str(item.get("forecast") or ""),
                "previous": str(item.get("previous") or ""),
                "fetched_utc": fetched,
            }
        )
    return parsed


def infer_weekly_coverage_from_events(events: list[dict[str, Any]]) -> tuple[int | None, int | None]:
    """Determina la ventana semanal [domingo 00:00 NY, sábado 23:59:59 NY] cubierta por eventos semanales reales."""
    if not events:
        return None, None
    times = [int(e["event_utc"]) for e in events]
    min_dt = datetime.fromtimestamp(min(times), tz=UTC).astimezone(TZ_NY).date()
    max_dt = datetime.fromtimestamp(max(times), tz=UTC).astimezone(TZ_NY).date()
    # Domingo inicio de la semana de min_dt (weekday(): Lun=0 .. Dom=6)
    days_since_sun = (min_dt.weekday() + 1) % 7
    week_start = min_dt - timedelta(days=days_since_sun)
    # Sábado fin de la semana de max_dt
    days_until_sat = (5 - max_dt.weekday()) % 7
    week_end = max_dt + timedelta(days=days_until_sat)
    cov_start = int(datetime.combine(week_start, time(0, 0), tzinfo=TZ_NY).astimezone(UTC).timestamp())
    cov_end = int(datetime.combine(week_end, time(23, 59, 59), tzinfo=TZ_NY).astimezone(UTC).timestamp())
    return cov_start, cov_end


class EconomicCalendarService:
    """Gestiona sincronización, persistencia, cobertura y bloqueo por noticias USD de alto impacto."""

    def __init__(self, db: Database, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.db = db
        self.cfg = cfg
        self.clock: Clock = clock or db.clock
        self._events_cache: list[dict[str, Any]] | None = None
        self._health_cache: dict[str, Any] | None = None

    def invalidate_cache(self) -> None:
        self._events_cache = None
        self._health_cache = None

    def _detect_mql5_calendar_path(self) -> Path | None:
        configured = str(self.cfg["news"].get("mql5_calendar_file") or "").strip()
        if configured:
            p = Path(configured)
            return p if p.exists() else None
        # Búsqueda estándar en AppData de MetaQuotes Terminal
        base = Path.home() / "AppData" / "Roaming" / "MetaQuotes" / "Terminal"
        if not base.exists():
            return None
        for term_dir in base.iterdir():
            cand = term_dir / "MQL5" / "Files" / "nanoliquidity_calendar.json"
            if cand.exists():
                return cand
        return None

    def refresh(self, now_utc: int | None = None, http_client: httpx.Client | None = None) -> CalendarHealth:
        """Actualiza el calendario económico desde fuente real (o respeta datos precargados en reloj virtual)."""
        now_ts = int(now_utc if now_utc is not None else self.clock.now_utc())
        if self.clock.is_virtual:
            # En modo reloj virtual (backtest/replay) no se realizan llamadas HTTP externas
            return self.get_health(now_ts)
        now_iso = datetime.fromtimestamp(now_ts, tz=UTC).isoformat()
        news_cfg = self.cfg["news"]
        before_m = int(news_cfg["block_before_minutes"])
        after_m = int(news_cfg["block_after_minutes"])

        events: list[dict[str, Any]] = []
        source_used = "NINGUNA"
        cov_start: int | None = None
        cov_end: int | None = None
        errors: list[str] = []

        # 1) Intentar adaptador MQL5 local si existe y está fresco
        mql5_file = self._detect_mql5_calendar_path()
        if mql5_file is not None:
            try:
                payload = json.loads(mql5_file.read_text(encoding="utf-8-sig"))
                gen_ts = int(payload.get("generated_utc", 0))
                max_age = int(news_cfg["max_cache_age_minutes"]) * 60
                if gen_ts > 0 and (now_ts - gen_ts) <= max_age:
                    raw = payload.get("events") or []
                    events = parse_calendar_events_faireconomy(raw, before_m, after_m, "MT5_MQL5_CALENDAR")
                    cov_start = int(payload.get("coverage_start_utc") or 0) or None
                    cov_end = int(payload.get("coverage_end_utc") or 0) or None
                    source_used = "MT5_MQL5_CALENDAR"
            except Exception as exc:
                errors.append(f"MQL5 adapter error: {exc}")

        # 2) Fuente HTTP gratuita oficial Faireconomy (ForexFactory JSON)
        if not events:
            urls = [u for u in (news_cfg.get("primary_url"), news_cfg.get("secondary_url")) if u]
            client = http_client or httpx.Client(timeout=10.0, follow_redirects=True)
            close_client = http_client is None
            try:
                all_raw: list[dict[str, Any]] = []
                for idx, url in enumerate(urls):
                    try:
                        resp = client.get(url)
                        if resp.status_code == 200:
                            data = resp.json()
                            if isinstance(data, list):
                                all_raw.extend(data)
                        elif idx == 0:
                            errors.append(f"HTTP {resp.status_code} en fuente primaria")
                    except Exception as exc:
                        if idx == 0 or not all_raw:
                            errors.append(f"Error consultando {url}: {exc}")
                if all_raw:
                    events = parse_calendar_events_faireconomy(all_raw, before_m, after_m, "FAIRECONOMY_FF_JSON")
                    cov_start, cov_end = infer_weekly_coverage_from_events(events)
                    source_used = "FAIRECONOMY_FF_JSON"
            finally:
                if close_client:
                    client.close()

        self.invalidate_cache()
        if events and cov_start is not None and cov_end is not None:
            with self.db.transaction(immediate=True) as conn:
                for ev in events:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO news_events(
                            event_id, title, currency, impact, event_utc, block_start_utc, block_end_utc,
                            source, forecast, previous, fetched_utc
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev["event_id"],
                            ev["title"],
                            ev["currency"],
                            ev["impact"],
                            ev["event_utc"],
                            ev["block_start_utc"],
                            ev["block_end_utc"],
                            ev["source"],
                            ev["forecast"],
                            ev["previous"],
                            ev["fetched_utc"],
                        ),
                    )
                status = "OK" if (cov_start <= now_ts <= cov_end) else "COVERAGE_MISSING"
                detail = (
                    f"Calendario sincronizado ({len(events)} eventos). Cobertura verificada."
                    if status == "OK"
                    else f"Calendario actualizado pero la cobertura ({datetime.fromtimestamp(cov_start, tz=UTC).isoformat()} .. {datetime.fromtimestamp(cov_end, tz=UTC).isoformat()}) no cubre el período operativo actual."
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO news_health(
                        id, source, status, last_attempt_utc, last_success_utc,
                        coverage_start_utc, coverage_end_utc, event_count, detail
                    ) VALUES(1, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (source_used, status, now_iso, now_iso, cov_start, cov_end, len(events), detail),
                )
            return CalendarHealth(
                status=status,
                source=source_used,
                last_attempt_utc=now_iso,
                last_success_utc=now_iso,
                coverage_start_utc=cov_start,
                coverage_end_utc=cov_end,
                event_count=len(events),
                detail=detail,
            )

        # Falló la actualización: conservar último estado previo si existe, marcando salud degradada
        prev = self.db.query_one("SELECT * FROM news_health WHERE id=1")
        detail = "; ".join(errors) if errors else "Sin eventos recibidos del proveedor de calendario"
        last_success = prev["last_success_utc"] if prev else None
        prev_cs = prev["coverage_start_utc"] if prev else None
        prev_ce = prev["coverage_end_utc"] if prev else None
        prev_cnt = int(prev["event_count"]) if prev else 0
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO news_health(
                    id, source, status, last_attempt_utc, last_success_utc,
                    coverage_start_utc, coverage_end_utc, event_count, detail
                ) VALUES(1, ?, 'UNAVAILABLE', ?, ?, ?, ?, ?, ?)
                """,
                (prev["source"] if prev else "NINGUNA", now_iso, last_success, prev_cs, prev_ce, prev_cnt, detail),
            )
        return CalendarHealth(
            status="UNAVAILABLE",
            source=prev["source"] if prev else "NINGUNA",
            last_attempt_utc=now_iso,
            last_success_utc=last_success,
            coverage_start_utc=prev_cs,
            coverage_end_utc=prev_ce,
            event_count=prev_cnt,
            detail=detail,
        )

    def get_health(self, now_utc: int | None = None) -> CalendarHealth:
        now_ts = int(now_utc if now_utc is not None else self.clock.now_utc())
        row = self.db.query_one("SELECT * FROM news_health WHERE id=1")
        if row is None:
            return CalendarHealth(
                status="UNAVAILABLE",
                source="NINGUNA",
                last_attempt_utc="",
                last_success_utc=None,
                coverage_start_utc=None,
                coverage_end_utc=None,
                event_count=0,
                detail="Calendario económico aún no inicializado",
            )

        max_age_sec = int(self.cfg["news"]["max_cache_age_minutes"]) * 60
        last_ok = row.get("last_success_utc")
        status = str(row["status"])
        detail = str(row["detail"])
        cov_start = row.get("coverage_start_utc")
        cov_end = row.get("coverage_end_utc")

        if not last_ok:
            status = "UNAVAILABLE"
        else:
            ok_ts = int(datetime.fromisoformat(last_ok).astimezone(UTC).timestamp())
            if (now_ts - ok_ts) > max_age_sec:
                status = "STALE"
                detail = f"Caché de calendario vencida ({(now_ts - ok_ts) // 60} min > {max_age_sec // 60} min)"
            elif cov_start is None or cov_end is None or not (int(cov_start) <= now_ts <= int(cov_end)):
                status = "COVERAGE_MISSING"
                detail = "La cobertura verificada del calendario no incluye el momento operativo actual"

        return CalendarHealth(
            status=status,
            source=str(row["source"]),
            last_attempt_utc=str(row["last_attempt_utc"]),
            last_success_utc=last_ok,
            coverage_start_utc=cov_start,
            coverage_end_utc=cov_end,
            event_count=int(row["event_count"]),
            detail=detail,
        )

    def _load_relevant_events_cached(self) -> list[dict[str, Any]]:
        if not self._events_cache:
            currencies = {c.upper() for c in self.cfg["news"]["currencies"]}
            impacts = {i.title() for i in self.cfg["news"]["impacts"]}
            rows = self.db.query_all("SELECT * FROM news_events ORDER BY event_utc ASC")
            parsed = [
                self._format_event(r)
                for r in rows
                if str(r["currency"]).upper() in currencies and str(r["impact"]).title() in impacts
            ]
            if parsed:
                self._events_cache = parsed
            return parsed
        return self._events_cache

    def evaluate_block(self, now_utc: int) -> NewsBlockResult:
        """Evalúa si las nuevas entradas deben bloquearse por noticias USD de alto impacto o salud del calendario."""
        health = self.get_health(now_utc)
        all_rel = self._load_relevant_events_cached()
        relevant_upcoming = [ev for ev in all_rel if int(ev["block_end_utc"]) >= now_utc - 3600][:15]

        if health.status != "OK":
            return NewsBlockResult(
                blocked=True,
                reason=f"Calendario económico no verificable ({health.status}): {health.detail}",
                blocking_event=None,
                upcoming_events=relevant_upcoming[:15],
                health=health,
            )

        for ev in relevant_upcoming:
            if int(ev["block_start_utc"]) <= now_utc <= int(ev["block_end_utc"]):
                return NewsBlockResult(
                    blocked=True,
                    reason=(
                        f"Bloqueo por noticia USD de alto impacto: {ev['title']} "
                        f"({ev['time_arg']})"
                    ),
                    blocking_event=ev,
                    upcoming_events=relevant_upcoming[:15],
                    health=health,
                )

        return NewsBlockResult(
            blocked=False,
            reason="Sin noticias USD de alto impacto en ventana de bloqueo",
            blocking_event=None,
            upcoming_events=relevant_upcoming[:15],
            health=health,
        )

    def get_holidays_for_date(self, ny_date_iso: str) -> list[str]:
        """Devuelve títulos de eventos 'Holiday' USD registrados para la fecha NY indicada."""
        rows = self.db.query_all(
            "SELECT title, event_utc FROM news_events WHERE UPPER(currency)='USD' AND LOWER(impact)='holiday'"
        )
        titles: list[str] = []
        for r in rows:
            d_ny = datetime.fromtimestamp(int(r["event_utc"]), tz=UTC).astimezone(TZ_NY).date().isoformat()
            if d_ny == ny_date_iso:
                titles.append(str(r["title"]))
        return titles

    @staticmethod
    def _format_event(r: dict[str, Any]) -> dict[str, Any]:
        ev_utc = int(r["event_utc"])
        return {
            "event_id": r["event_id"],
            "title": r["title"],
            "currency": r["currency"],
            "impact": r["impact"],
            "event_utc": ev_utc,
            "time_utc": datetime.fromtimestamp(ev_utc, tz=UTC).isoformat(),
            "time_arg": datetime.fromtimestamp(ev_utc, tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M ART"),
            "block_start_utc": int(r["block_start_utc"]),
            "block_end_utc": int(r["block_end_utc"]),
            "source": r["source"],
            "forecast": r.get("forecast", ""),
            "previous": r.get("previous", ""),
        }
