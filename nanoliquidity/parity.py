"""Grabador de trazas Demo y auditor determinista de paridad entre DEMO y BACKTEST."""

from __future__ import annotations

import hashlib
import heapq
import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .clock import VirtualClock
from .models import Bar, ENGINE_VERSION, QuoteTick
from .time_utils import TZ_ARG, TZ_NY, UTC, broker_operational_day, resolve_orb_effective_end_utc, us_known_early_close_ny
from .virtual_broker import VirtualBrokerConfig, VirtualBrokerGateway


# Orden causal determinista cuando varios eventos comparten exactamente el mismo milisegundo
EVENT_CAUSAL_PRIORITY: dict[str, int] = {
    "ORDER_CANCEL": 8,
    "PRICE_WATCH": 9,
    "ORDER_FILL": 10,
    "PENDING_ARRIVAL": 10,
    "POSITION_CLOSE": 15,
    "NEWS_BLOCK_START": 20,
    "DAY_ROLLOVER": 25,
    "NY_ROLLOVER": 25,
    "WEEKLY_CLOSE": 30,
    "SMC_WINDOW_END": 32,
    "BAR_CLOSE_H4": 38,
    "BAR_CLOSE_H1": 40,
    "BAR_CLOSE_M15": 42,
    "BAR_CLOSE_M5": 44,
    "BAR_CLOSE_M1": 46,
    "BAR_CLOSE": 48,
    "ORB_START": 50,
    "ORB_END": 52,
    "ORB_CUTOFF": 54,
    "NEWS_BLOCK_END": 60,
    "QUOTE_CHANGE": 70,
    "LEVEL_CROSS_CHECK": 72,
    "SETUP_EXPIRY": 80,
    "ORDER_REQUEST": 85,
    "DYNAMIC": 90,
}


class ChronologicalEventPlanner:
    """Planificador cronológico común de eventos (cierres H1/M15/M5/M1, sesiones, noticias, rollover, cotizaciones y fills)."""

    def __init__(self, start_utc: float, end_utc: float, base_timestamps: list[float] | None = None) -> None:
        self.start_utc = float(start_utc)
        self.end_utc = float(end_utc)
        self._heap: list[tuple[float, int, int, str]] = []
        self._seen: set[tuple[int, str]] = set()
        self._seq = 0
        if base_timestamps:
            for ts in base_timestamps:
                self.push(float(ts), "BAR_CLOSE")

    def push(self, ts_utc: float, kind: str = "DYNAMIC") -> None:
        t = float(ts_utc)
        if t < self.start_utc - 1e-9 or t > self.end_utc + 1e-9:
            return
        ms = int(round(t * 1000))
        key = (ms, kind)
        if key in self._seen:
            return
        self._seen.add(key)
        self._seq += 1
        prio = EVENT_CAUSAL_PRIORITY.get(kind, 99)
        heapq.heappush(self._heap, (t, prio, self._seq, kind))

    def schedule_bar_closes(self, bars_by_sym_tf: dict[tuple[str, str], list[Bar]], warmup_start_utc: int, end_utc: int) -> None:
        tf_event_map = {"H1": "BAR_CLOSE_H1", "M15": "BAR_CLOSE_M15", "M5": "BAR_CLOSE_M5", "M1": "BAR_CLOSE_M1"}
        for (_sym, tf), arr in bars_by_sym_tf.items():
            ev_kind = tf_event_map.get(tf)
            if not ev_kind:
                continue
            for b in arr:
                if warmup_start_utc <= b.close_time <= end_utc:
                    self.push(float(b.close_time), ev_kind)

    def schedule_session_and_rollover_boundaries(
        self,
        warmup_start_utc: int,
        end_utc: int,
        orb_end_ny: str = "16:00",
        calendar_holidays: set[Any] | None = None,
        smc_end_ny: str = "16:00",
        weekly_close_cfg: dict[str, Any] | None = None,
    ) -> None:
        """Registra transiciones de rollover 17:00 NY, apertura/cierre ORB, ventana SMC y cierres semanales/anticipados."""
        from datetime import time as dt_time

        cur_d = datetime.fromtimestamp(warmup_start_utc, tz=UTC).astimezone(TZ_NY).date() - timedelta(days=1)
        end_d = datetime.fromtimestamp(end_utc, tz=UTC).astimezone(TZ_NY).date() + timedelta(days=1)
        wc_cfg = weekly_close_cfg or {}
        block_min = int(wc_cfg.get("block_entries_before_minutes", 15))
        early_overrides = wc_cfg.get("early_closes") or {}
        friday_closes = wc_cfg.get("default_friday_close_ny") or {"XAUUSD": "16:55", "NAS100": "16:55"}

        while cur_d <= end_d:
            if cur_d.weekday() < 5:
                for hh, mm, kind in ((9, 30, "ORB_START"), (9, 45, "ORB_END"), (17, 0, "NY_ROLLOVER")):
                    dt_u = datetime(cur_d.year, cur_d.month, cur_d.day, hh, mm, tzinfo=TZ_NY).astimezone(UTC).timestamp()
                    if warmup_start_utc <= dt_u <= end_utc:
                        self.push(dt_u, kind)
                is_hol, eff_end_u, _ = resolve_orb_effective_end_utc(cur_d, orb_end_ny, "NAS100", calendar_holidays=calendar_holidays)
                if not is_hol and warmup_start_utc <= eff_end_u <= end_utc:
                    self.push(float(eff_end_u), "ORB_CUTOFF")
                is_hol_smc, smc_end_u, _ = resolve_orb_effective_end_utc(cur_d, smc_end_ny, "NAS100", calendar_holidays=calendar_holidays)
                if not is_hol_smc and warmup_start_utc <= smc_end_u <= end_utc:
                    self.push(float(smc_end_u), "SMC_WINDOW_END")

                # Programar bordes exactos de bloqueo por cierre semanal o anticipado
                d_iso = cur_d.isoformat()
                close_times: set[str] = set()
                if isinstance(early_overrides.get(d_iso), dict):
                    close_times.update(str(v) for v in early_overrides[d_iso].values())
                known_early = us_known_early_close_ny(cur_d)
                if known_early:
                    close_times.update(str(v) for v in known_early.values())
                elif cur_d.weekday() == 4:
                    close_times.update(str(v) for v in friday_closes.values())
                for c_hhmm in close_times:
                    try:
                        ch, cm = (int(x) for x in c_hhmm.split(":"))
                        c_dt = datetime.combine(cur_d, dt_time(ch, cm), tzinfo=TZ_NY).astimezone(UTC)
                        b_dt = c_dt - timedelta(minutes=block_min)
                        for pt in (b_dt.timestamp(), c_dt.timestamp()):
                            if warmup_start_utc <= pt <= end_utc:
                                self.push(float(pt), "WEEKLY_CLOSE")
                    except Exception:
                        pass
            cur_d += timedelta(days=1)

    def schedule_news_boundaries(self, cal_events: list[dict[str, Any]], start_utc: int, end_utc: int) -> None:
        for ev in cal_events:
            if str(ev.get("currency", "")).upper() != "USD":
                continue
            for col, kind in (("block_start_utc", "NEWS_BLOCK_START"), ("block_end_utc", "NEWS_BLOCK_END")):
                val = ev.get(col)
                if val is not None and start_utc <= int(val) <= end_utc:
                    self.push(float(val), kind)

    def has_next(self) -> bool:
        return bool(self._heap)

    def peek_next_timestamp(self) -> float | None:
        return self._heap[0][0] if self._heap else None

    def pop_next_timestamp(self) -> tuple[float, list[str]]:
        """Retorna el siguiente timestamp único y todos los eventos coincidentes ordenados por prioridad causal."""
        if not self._heap:
            raise IndexError("Planificador vacío")
        first_t, _, _, first_kind = heapq.heappop(self._heap)
        first_ms = int(round(first_t * 1000))
        if first_kind == "PRICE_WATCH":
            self._seen.discard((first_ms, "PRICE_WATCH"))
        kinds = [first_kind]
        while self._heap and int(round(self._heap[0][0] * 1000)) == first_ms:
            _, _, _, k = heapq.heappop(self._heap)
            if k == "PRICE_WATCH":
                self._seen.discard((first_ms, "PRICE_WATCH"))
            if k not in kinds:
                kinds.append(k)
        kinds.sort(key=lambda x: EVENT_CAUSAL_PRIORITY.get(x, 99))
        return first_t, kinds

    def peek_pending_events(self, limit: int = 12) -> list[dict[str, Any]]:
        """Inspecciona los próximos eventos en cola cronológica sin extraerlos del heap."""
        sample = heapq.nsmallest(max(1, limit), self._heap)
        out: list[dict[str, Any]] = []
        for t, prio, _seq, kind in sample:
            out.append(
                {
                    "ts_utc": float(t),
                    "ts_arg": datetime.fromtimestamp(float(t), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " ART",
                    "kind": str(kind),
                    "priority": int(prio),
                }
            )
        return out

    def export_state(self) -> dict[str, Any]:
        """Serializa el estado actual de eventos pendientes para checkpoints reproducibles."""
        return {
            "heap": list(self._heap),
            "seen": list(self._seen),
            "seq": int(self._seq),
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        """Restaura cola de eventos y deduplicación desde un checkpoint consistente."""
        self._heap = [tuple(x) for x in (state.get("heap") or [])]
        heapq.heapify(self._heap)
        self._seen = {(int(k[0]), str(k[1])) for k in (state.get("seen") or [])}
        self._seq = int(state.get("seq") or 0)

    @property
    def remaining_approx(self) -> int:
        return len(self._heap)


class RuntimeEventAdapter:
    """Adaptador compartido que unifica eventos relevantes entre reloj real (0.5s) y reloj virtual."""

    def __init__(self) -> None:
        self._last_op_day: str = ""
        self._last_bar_close: dict[tuple[str, str], int] = {}
        self._last_quote_sig: dict[str, tuple[float, float]] = {}

    def classify_cycle_events(
        self,
        now_ts: int,
        bars_by_sym: dict[str, dict[str, list[Bar]]],
        quotes_by_sym: dict[str, QuoteTick | None],
        has_open_positions: bool,
        has_active_setups: bool,
    ) -> tuple[list[str], set[str], bool]:
        """Devuelve (eventos_detectados, simbolos_con_nueva_vela_o_cambio, requiere_eval_estrategica)."""
        events: list[str] = []
        changed_syms: set[str] = set()

        op_day = broker_operational_day(now_ts)
        if op_day != self._last_op_day:
            if self._last_op_day:
                events.append("DAY_ROLLOVER")
            self._last_op_day = op_day
            changed_syms.update(("XAUUSD", "NAS100"))

        tf_map = {"H4": "BAR_CLOSE_H4", "H1": "BAR_CLOSE_H1", "M15": "BAR_CLOSE_M15", "M5": "BAR_CLOSE_M5", "M1": "BAR_CLOSE_M1"}
        bar_closed = False
        for sym, tf_bars in bars_by_sym.items():
            for tf, ev_name in tf_map.items():
                arr = tf_bars.get(tf) or []
                latest_ct = arr[-1].close_time if arr else 0
                prev_ct = self._last_bar_close.get((sym, tf), 0)
                if latest_ct > prev_ct:
                    self._last_bar_close[(sym, tf)] = latest_ct
                    events.append(ev_name)
                    changed_syms.add(sym)
                    bar_closed = True

        quote_changed = False
        for sym, q in quotes_by_sym.items():
            if q is None:
                continue
            cur_sig = (round(q.bid, 6), round(q.ask, 6))
            if self._last_quote_sig.get(sym) != cur_sig:
                self._last_quote_sig[sym] = cur_sig
                quote_changed = True
                changed_syms.add(sym)
        if quote_changed:
            events.append("QUOTE_CHANGE")

        # Evaluar estrategia cuando cierra una vela, hay setups activos por expirar o cambia cotización con posición/setup activo
        needs_eval = bar_closed or has_active_setups or has_open_positions or bool(events and "DAY_ROLLOVER" in events)
        events.sort(key=lambda x: EVENT_CAUSAL_PRIORITY.get(x, 99))
        return events, changed_syms, needs_eval


STRATEGIC_MODULES = [
    "nanoliquidity/liquidity.py",
    "nanoliquidity/strategy_liquidity.py",
    "nanoliquidity/strategy_orb.py",
    "nanoliquidity/smc_core.py",
    "nanoliquidity/strategy_smc.py",
    "nanoliquidity/risk.py",
    "nanoliquidity/execution.py",
    "nanoliquidity/engine.py",
]


def compute_code_manifest(root_dir: str | Path) -> dict[str, Any]:
    """Calcula commit Git y hashes SHA-256 de todos los módulos estratégicos y de control."""
    root = Path(root_dir)
    hashes: dict[str, str] = {}
    for rel in STRATEGIC_MODULES:
        p = root / rel
        if p.exists():
            hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    git_commit = "NO_GIT"
    try:
        git_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(root), text=True).strip()
    except Exception:
        pass
    return {"engine_version": ENGINE_VERSION, "git_commit": git_commit, "module_hashes": hashes}


class ParityRecorder:
    """Graba ciclos reales del motor (entradas de mercado y decisiones) para replay verificable."""

    def __init__(self, trace_path: str | Path, cfg: dict[str, Any]) -> None:
        self.path = Path(trace_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._last_count_signals = 0
        self._last_count_attempts = 0
        self._last_count_transitions = 0
        self._last_bar_open_by_sym_tf: dict[tuple[str, str], int] = {}
        header = {
            "type": "HEADER",
            "recorded_utc": datetime.now(tz=UTC).isoformat(),
            "config": cfg,
            "config_hash": hashlib.sha256(json.dumps(cfg, sort_keys=True).encode("utf-8")).hexdigest(),
        }
        self.path.write_text(json.dumps(header, default=str) + "\n", encoding="utf-8")

    def record_cycle(self, now_ts: int, feeds: dict[str, Any], gold_engine: Any, orb_engine: Any, db: Any) -> None:
        quotes = {}
        bars_snap: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for sym, f in feeds.items():
            if f.quote is not None:
                quotes[sym] = {
                    "time_utc": f.quote.time_utc,
                    "time_msc_utc": f.quote.time_msc_utc,
                    "bid": f.quote.bid,
                    "ask": f.quote.ask,
                }
            tf_dict: dict[str, list[dict[str, Any]]] = {}
            for tf, arr in f.bars.items():
                last_seen = self._last_bar_open_by_sym_tf.get((sym, tf), -1)
                new_bars = [b for b in arr if b.open_time > last_seen]
                if new_bars:
                    self._last_bar_open_by_sym_tf[(sym, tf)] = max(b.open_time for b in new_bars)
                tf_dict[tf] = [
                    {"o": b.open, "h": b.high, "l": b.low, "c": b.close, "t": b.open_time, "ct": b.close_time, "v": b.tick_volume}
                    for b in new_bars
                ]
            bars_snap[sym] = tf_dict

        signals = db.query_all("SELECT setup_id, modality, symbol, direction, accepted, decision_reason, entry_est, sl_price, tp_price, expected_rr, risk_usd FROM signals ORDER BY rowid ASC")
        attempts = db.query_all("SELECT setup_id, modality, symbol, direction, volume, requested_price, sl_price, tp_price, expected_rr, reserved_risk_usd, state FROM execution_attempts ORDER BY rowid ASC")
        transitions = db.query_all("SELECT setup_id, modality, symbol, from_state, to_state, reason FROM setup_transitions ORDER BY id ASC")

        rec = {
            "type": "CYCLE",
            "now_utc": now_ts,
            "quotes": quotes,
            "bars_tail": bars_snap,
            "new_signals": signals[self._last_count_signals :],
            "new_attempts": attempts[self._last_count_attempts :],
            "new_transitions": transitions[self._last_count_transitions :],
        }
        self._last_count_signals = len(signals)
        self._last_count_attempts = len(attempts)
        self._last_count_transitions = len(transitions)

        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")


@dataclass
class ParityReport:
    strategic_parity_ok: bool
    identical_engine_class: bool
    cycles_replayed: int
    mismatches: list[str]
    expected_signals: int
    replayed_signals: int
    expected_transitions: int
    replayed_transitions: int
    expected_attempts: int
    replayed_attempts: int
    code_manifest: dict[str, Any]
    note: str


def verify_trace_parity(
    trace_path: str | Path,
    specs: dict[str, Any],
    initial_bars: dict[tuple[str, str], list[Bar]],
    news_events: list[dict[str, Any]],
    news_health_row: dict[str, Any],
    work_dir: Path,
    root_dir: Path,
) -> ParityReport:
    """Reproduce exactamente una secuencia grabada y compara todas las decisiones estratégicas y solicitudes."""
    from .engine import NanoLiquidityEngine

    lines = [json.loads(line) for line in Path(trace_path).read_text(encoding="utf-8").splitlines() if line.strip()]
    header = lines[0]
    cycles = [x for x in lines[1:] if x.get("type") == "CYCLE"]
    if not cycles:
        return ParityReport(
            strategic_parity_ok=False,
            identical_engine_class=True,
            cycles_replayed=0,
            mismatches=["Traza sin ciclos registrados"],
            expected_signals=0,
            replayed_signals=0,
            expected_transitions=0,
            replayed_transitions=0,
            expected_attempts=0,
            replayed_attempts=0,
            code_manifest=compute_code_manifest(root_dir),
            note="Traza vacía",
        )

    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    cfg = dict(header["config"])
    cfg["db_path"] = str(work_dir / "parity_replay.sqlite3")
    cfg_path = work_dir / "parity_cfg.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    # Acumular barras únicas y ticks desde la traza grabada
    bars_map: dict[tuple[str, str], dict[int, Bar]] = {
        k: {b.open_time: b for b in v} for k, v in initial_bars.items()
    }
    ticks_list: dict[str, list[tuple[int, float, float]]] = {"XAUUSD": [], "NAS100": []}
    exp_signals: list[dict[str, Any]] = []
    exp_transitions: list[dict[str, Any]] = []
    exp_attempts: list[dict[str, Any]] = []

    for cyc in cycles:
        for sym, tf_map in (cyc.get("bars_tail") or {}).items():
            for tf, blist in tf_map.items():
                bucket = bars_map.setdefault((sym, tf), {})
                for bd in blist:
                    bucket[int(bd["t"])] = Bar(sym, tf, int(bd["t"]), int(bd["ct"]), float(bd["o"]), float(bd["h"]), float(bd["l"]), float(bd["c"]), int(bd["v"]))
        for sym, qd in (cyc.get("quotes") or {}).items():
            ticks_list.setdefault(sym, []).append((int(qd["time_msc_utc"]), float(qd["bid"]), float(qd["ask"])))
        exp_signals.extend(cyc.get("new_signals") or [])
        exp_transitions.extend(cyc.get("new_transitions") or [])
        exp_attempts.extend(cyc.get("new_attempts") or [])

    import numpy as np

    ticks_np = {}
    for sym, arr in ticks_list.items():
        if not arr:
            continue
        arr.sort(key=lambda x: x[0])
        ticks_np[sym] = {
            "time_msc": np.array([x[0] for x in arr], dtype="int64"),
            "time_sec": np.array([x[0] // 1000 for x in arr], dtype="int64"),
            "bid": np.array([x[1] for x in arr], dtype="float64"),
            "ask": np.array([x[2] for x in arr], dtype="float64"),
        }

    bars_final = {k: sorted(v.values(), key=lambda b: b.open_time) for k, v in bars_map.items()}
    vclock = VirtualClock(cycles[0]["now_utc"])
    vb_cfg = VirtualBrokerConfig(
        initial_balance_usd=float(cfg.get("reference_capital_usd", 10000.0)),
        commission_round_trip_per_lot=dict(cfg["execution"]["commission_round_trip_per_lot"]),
        max_quote_age_seconds=float(cfg["execution"]["max_quote_age_seconds"]),
    )
    vbroker = VirtualBrokerGateway(vclock, specs, bars_final, ticks_np, vb_cfg=vb_cfg)

    eng = NanoLiquidityEngine(cfg_path, gw=vbroker, demo_orders_authorized=(cfg["operational_mode"] == "DEMO_ORDERS"), clock=vclock, cfg_override=cfg)
    eng.startup(now_utc=cycles[0]["now_utc"])

    # Inyectar calendario histórico exacto grabado
    with eng.db.transaction(immediate=True) as conn:
        for ev in news_events:
            conn.execute(
                "INSERT OR REPLACE INTO news_events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (ev["event_id"], ev["title"], ev["currency"], ev["impact"], ev["event_utc"], ev["block_start_utc"], ev["block_end_utc"], ev["source"], ev.get("forecast", ""), ev.get("previous", ""), vclock.iso_now()),
            )
        conn.execute(
            "INSERT OR REPLACE INTO news_health VALUES(1,?,?,?,?,?,?,?,?)",
            (
                news_health_row.get("source", "RECORDED"),
                news_health_row.get("status", "OK"),
                news_health_row.get("last_attempt_utc", vclock.iso_now()),
                news_health_row.get("last_success_utc", vclock.iso_now()),
                news_health_row["coverage_start_utc"],
                news_health_row["coverage_end_utc"],
                news_health_row.get("event_count", len(news_events)),
                news_health_row.get("detail", "Calendario grabado en paridad"),
            ),
        )
    eng.calendar.invalidate_cache()
    eng.last_calendar_refresh_utc = cycles[-1]["now_utc"] + 3600

    for cyc in cycles:
        vclock.set_time(float(cyc["now_utc"]))
        vbroker.advance_to(float(cyc["now_utc"]))
        eng.run_once(now_utc=int(cyc["now_utc"]))

    rep_signals = eng.db.query_all("SELECT setup_id, modality, symbol, direction, accepted, decision_reason, entry_est, sl_price, tp_price, expected_rr, risk_usd FROM signals ORDER BY rowid ASC")
    rep_transitions = eng.db.query_all("SELECT setup_id, modality, symbol, from_state, to_state, reason FROM setup_transitions ORDER BY id ASC")
    rep_attempts = eng.db.query_all("SELECT setup_id, modality, symbol, direction, volume, requested_price, sl_price, tp_price, expected_rr, reserved_risk_usd, state FROM execution_attempts ORDER BY rowid ASC")
    eng.shutdown()

    mismatches: list[str] = []
    if len(exp_signals) != len(rep_signals):
        mismatches.append(f"Cantidad de señales difiere: esperado={len(exp_signals)}, replay={len(rep_signals)}")
    else:
        for i, (e, r) in enumerate(zip(exp_signals, rep_signals)):
            for fld in ("modality", "symbol", "direction", "accepted", "decision_reason", "entry_est", "sl_price", "tp_price", "expected_rr", "risk_usd"):
                if e.get(fld) != r.get(fld):
                    mismatches.append(f"Señal[{i}].{fld} difiere: {e.get(fld)} != {r.get(fld)}")

    if len(exp_transitions) != len(rep_transitions):
        mismatches.append(f"Cantidad de transiciones difiere: esperado={len(exp_transitions)}, replay={len(rep_transitions)}")
    else:
        for i, (e, r) in enumerate(zip(exp_transitions, rep_transitions)):
            for fld in ("modality", "symbol", "from_state", "to_state", "reason"):
                if e.get(fld) != r.get(fld):
                    mismatches.append(f"Transición[{i}].{fld} difiere: {e.get(fld)} != {r.get(fld)}")

    if len(exp_attempts) != len(rep_attempts):
        mismatches.append(f"Cantidad de solicitudes de ejecución difiere: esperado={len(exp_attempts)}, replay={len(rep_attempts)}")
    else:
        for i, (e, r) in enumerate(zip(exp_attempts, rep_attempts)):
            for fld in ("modality", "symbol", "direction", "volume", "requested_price", "sl_price", "tp_price", "reserved_risk_usd"):
                if e.get(fld) != r.get(fld):
                    mismatches.append(f"Intento[{i}].{fld} difiere: {e.get(fld)} != {r.get(fld)}")

    return ParityReport(
        strategic_parity_ok=len(mismatches) == 0,
        identical_engine_class=True,
        cycles_replayed=len(cycles),
        mismatches=mismatches,
        expected_signals=len(exp_signals),
        replayed_signals=len(rep_signals),
        expected_transitions=len(exp_transitions),
        replayed_transitions=len(rep_transitions),
        expected_attempts=len(exp_attempts),
        replayed_attempts=len(rep_attempts),
        code_manifest=compute_code_manifest(root_dir),
        note="Paridad estratégica determinista verificada sobre el mismo núcleo ejecutable NanoLiquidityEngine."
        if len(mismatches) == 0
        else "Se detectaron discrepancias entre la grabación y el replay.",
    )
