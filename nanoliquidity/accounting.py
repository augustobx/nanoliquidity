"""Contabilidad exclusiva de NanoLiquidity, MFE/MAE, historial y comparativas auditables."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from .db import Database
from .models import CloseReason, ModalityId, QuoteTick
from .time_utils import TZ_ARG, TZ_NY, UTC, arg_date_bounds, arg_day_bounds


def resolve_period_bounds(
    preset: str,
    custom_from: str = "",
    custom_to: str = "",
    now_utc: int | None = None,
) -> tuple[int, int, str, str]:
    """Resuelve [inicio_utc, fin_utc) en horario contable de Argentina (00:00 ART)."""
    now_ts = int(now_utc if now_utc is not None else datetime.now(tz=UTC).timestamp())
    now_dt = datetime.fromtimestamp(now_ts, tz=UTC)
    today_arg = now_dt.astimezone(TZ_ARG).date()

    if preset == "today":
        a = b = today_arg
    elif preset == "yesterday":
        a = b = today_arg - timedelta(days=1)
    elif preset in ("7d", "7"):
        a = today_arg - timedelta(days=6)
        b = today_arg
    elif preset in ("30d", "30"):
        a = today_arg - timedelta(days=29)
        b = today_arg
    elif preset == "month":
        a = today_arg.replace(day=1)
        b = today_arg
    elif preset == "all":
        return 0, now_ts + 1, "2020-01-01", today_arg.isoformat()
    elif preset == "custom":
        a = date.fromisoformat(custom_from)
        b = date.fromisoformat(custom_to)
    else:
        raise ValueError(f"Período inválido: {preset}")

    if a > b or b > today_arg:
        raise ValueError("Rango de fechas inválido (no se permiten fechas futuras ni inicio posterior al fin)")

    start_utc, _ = arg_date_bounds(a)
    _, end_utc = arg_date_bounds(b)
    return start_utc, min(end_utc, now_ts + 1), a.isoformat(), b.isoformat()


class AccountingService:
    """Calcula MFE/MAE, métricas matemáticas exactas y comparativas de señales y operaciones."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def update_open_excursions(self, quotes_by_symbol: dict[str, QuoteTick], gw: Any) -> None:
        """Actualiza MFE, MAE y hitos R para posiciones abiertas (tick-level en broker virtual o cotización viva en DEMO)."""
        import json

        open_rows = self.db.query_all("SELECT * FROM positions WHERE status='OPEN'")
        if not open_rows:
            return
        has_vb_exc = hasattr(gw, "get_position_excursion")
        with self.db.transaction(immediate=True) as conn:
            for row in open_rows:
                pid = int(row["position_id"])
                sym = str(row["symbol"])
                if has_vb_exc:
                    exc = gw.get_position_excursion(pid)
                    if exc is not None:
                        samples = int(exc.get("samples") or 0)
                        cov = str(exc.get("coverage") or "VERIFICADA_TICK")
                        qual = "COMPLETA" if cov == "VERIFICADA_TICK" else ("PARCIAL" if samples > 0 else "SIN_MUESTRAS")
                        conn.execute(
                            """
                            UPDATE positions
                            SET mfe_usd=?, mae_usd=?, mfe_r=?, mae_r=?,
                                mfe_price=?, mae_price=?, mfe_ts_utc=?, mae_ts_utc=?,
                                milestone_times_json=?, excursion_samples=?,
                                excursion_quality=?, excursion_coverage=?, updated_utc=?
                            WHERE position_id=?
                            """,
                            (
                                round(float(exc.get("mfe_usd") or 0.0), 4),
                                round(float(exc.get("mae_usd") or 0.0), 4),
                                round(float(exc.get("mfe_r") or 0.0), 3),
                                round(float(exc.get("mae_r") or 0.0), 3),
                                exc.get("mfe_price"),
                                exc.get("mae_price"),
                                exc.get("mfe_ts_utc"),
                                exc.get("mae_ts_utc"),
                                json.dumps(exc.get("milestones") or {}, ensure_ascii=False),
                                samples,
                                qual,
                                cov,
                                self.db.clock.iso_now(),
                                pid,
                            ),
                        )
                        continue

                q = quotes_by_symbol.get(sym)
                if q is None or q.bid <= 0 or q.ask <= q.bid:
                    continue
                is_buy = str(row["direction"]) == "BUY"
                exit_mark = q.bid if is_buy else q.ask
                order_type = 0 if is_buy else 1
                pnl_mark = gw.calc_profit(order_type, sym, float(row["volume"]), float(row["entry_price"]), exit_mark)
                if pnl_mark is None:
                    continue
                risk_usd = float(row["risk_usd"]) or 1.0
                prev_mfe = float(row["mfe_usd"] or 0.0)
                prev_mae = float(row["mae_usd"] or 0.0)
                mfe_usd = max(prev_mfe, max(0.0, pnl_mark))
                mae_usd = min(prev_mae, min(0.0, pnl_mark))
                mfe_r = round(mfe_usd / risk_usd, 3) if risk_usd > 0 else 0.0
                mae_r = round(mae_usd / risk_usd, 3) if risk_usd > 0 else 0.0
                mfe_price = exit_mark if mfe_usd > prev_mfe or row.get("mfe_price") is None else row.get("mfe_price")
                mae_price = exit_mark if mae_usd < prev_mae or row.get("mae_price") is None else row.get("mae_price")
                mfe_ts = q.time_utc if mfe_usd > prev_mfe or row.get("mfe_ts_utc") is None else row.get("mfe_ts_utc")
                mae_ts = q.time_utc if mae_usd < prev_mae or row.get("mae_ts_utc") is None else row.get("mae_ts_utc")
                try:
                    milestones = json.loads(row.get("milestone_times_json") or "{}")
                except Exception:
                    milestones = {}
                comm_tot = abs(float(row.get("commission_total") or 0.0))
                swap_tot = float(row.get("swap_total") or 0.0)
                net_r_now = (pnl_mark - comm_tot + swap_tot) / risk_usd if risk_usd > 0 else 0.0
                for lvl_r in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0):
                    km = f"{lvl_r:.1f}R"
                    if km not in milestones and net_r_now >= lvl_r - 1e-9:
                        milestones[km] = {"ts_utc": q.time_utc, "r": lvl_r, "price": exit_mark}

                samples = int(row["excursion_samples"]) + 1
                quality = "COMPLETA" if samples >= 5 else "PARCIAL"
                conn.execute(
                    """
                    UPDATE positions
                    SET mfe_usd=?, mae_usd=?, mfe_r=?, mae_r=?,
                        mfe_price=?, mae_price=?, mfe_ts_utc=?, mae_ts_utc=?,
                        milestone_times_json=?, excursion_samples=?, excursion_quality=?, excursion_coverage=?, updated_utc=?
                    WHERE position_id=?
                    """,
                    (
                        round(mfe_usd, 4),
                        round(mae_usd, 4),
                        mfe_r,
                        mae_r,
                        mfe_price,
                        mae_price,
                        mfe_ts,
                        mae_ts,
                        json.dumps(milestones, ensure_ascii=False),
                        samples,
                        quality,
                        "ESTIMADA_INCOMPLETA",
                        self.db.clock.iso_now(),
                        pid,
                    ),
                )

    @staticmethod
    def compute_metrics(positions: list[dict[str, Any]]) -> dict[str, Any]:
        """Calcula métricas reales sobre posiciones cerradas sin fabricar ratios sin muestra."""
        n = len(positions)
        if n == 0:
            return {
                "closed_count": 0,
                "wins": 0,
                "losses": 0,
                "flat": 0,
                "net_positions_usd": 0.0,
                "gross_profit_usd": 0.0,
                "gross_loss_usd": 0.0,
                "costs_usd": 0.0,
                "tp_count": 0,
                "sl_count": 0,
                "corrective_count": 0,
                "weekly_close_count": 0,
                "manual_close_count": 0,
                "win_rate_pct": None,
                "profit_factor": None,
                "expectancy_usd": None,
                "effective_rr": None,
                "cumulative_r": 0.0,
                "max_drawdown_usd": 0.0,
                "avg_duration_seconds": None,
                "avg_win_usd": None,
                "avg_loss_usd": None,
            }

        nets = [float(p["net_pnl"]) for p in positions]
        wins_list = [x for x in nets if x > 1e-6]
        losses_list = [x for x in nets if x < -1e-6]
        flat_count = n - len(wins_list) - len(losses_list)

        gross_profit = sum(wins_list)
        gross_loss = abs(sum(losses_list))
        net_total = sum(nets)
        costs = sum(
            abs(float(p.get("commission_total") or 0.0))
            + abs(float(p.get("fee_total") or 0.0))
            - float(p.get("swap_total") or 0.0)
            for p in positions
        )

        r_values = [
            float(p["net_pnl"]) / float(p["risk_usd"])
            for p in positions
            if float(p.get("risk_usd") or 0.0) > 0
        ]
        cum_r = round(sum(r_values), 3)
        avg_r = round(cum_r / len(r_values), 3) if r_values else None

        # Drawdown máximo sobre la curva de posiciones cerradas ordenadas cronológicamente
        ordered = sorted(positions, key=lambda p: (int(p.get("close_time_utc") or 0), int(p["position_id"])))
        eq = 0.0
        peak = 0.0
        max_dd = 0.0
        for p in ordered:
            eq += float(p["net_pnl"])
            if eq > peak:
                peak = eq
            dd = peak - eq
            if dd > max_dd:
                max_dd = dd

        tp_count = sum(1 for p in positions if p.get("close_reason") == CloseReason.TP.value)
        sl_count = sum(1 for p in positions if p.get("close_reason") == CloseReason.SL.value)
        weekly_count = sum(1 for p in positions if p.get("close_reason") == CloseReason.WEEKLY_CLOSE.value)
        manual_count = sum(1 for p in positions if p.get("close_reason") == CloseReason.MANUAL_CLOSE.value)
        corr_count = sum(1 for p in positions if str(p.get("close_reason") or "").startswith("CORRECTIVO_"))

        avg_dur = round(sum(int(p.get("duration_seconds") or 0) for p in positions) / n, 1)

        return {
            "closed_count": n,
            "wins": len(wins_list),
            "losses": len(losses_list),
            "flat": flat_count,
            "net_positions_usd": round(net_total, 2),
            "gross_profit_usd": round(gross_profit, 2),
            "gross_loss_usd": round(gross_loss, 2),
            "costs_usd": round(costs, 2),
            "tp_count": tp_count,
            "sl_count": sl_count,
            "corrective_count": corr_count,
            "weekly_close_count": weekly_count,
            "manual_close_count": manual_count,
            "win_rate_pct": round(100.0 * len(wins_list) / n, 2),
            "profit_factor": round(gross_profit / gross_loss, 3) if gross_loss > 0 else None,
            "expectancy_usd": round(net_total / n, 2),
            "effective_rr": avg_r,
            "cumulative_r": cum_r,
            "max_drawdown_usd": round(max_dd, 2),
            "avg_duration_seconds": avg_dur,
            "avg_win_usd": round(sum(wins_list) / len(wins_list), 2) if wins_list else None,
            "avg_loss_usd": round(sum(losses_list) / len(losses_list), 2) if losses_list else None,
        }

    def get_history_report(
        self,
        preset: str = "today",
        custom_from: str = "",
        custom_to: str = "",
        symbol: str = "",
        modality: str = "",
        direction: str = "",
        session_name: str = "",
        result_filter: str = "",
        now_utc: int | None = None,
    ) -> dict[str, Any]:
        """Genera el reporte histórico distinguiendo movimientos de caja del período y posiciones cerradas."""
        start_utc, end_utc, date_from, date_to = resolve_period_bounds(preset, custom_from, custom_to, now_utc)

        where = ["status='CLOSED'", "close_time_utc >= ?", "close_time_utc < ?"]
        params: list[Any] = [start_utc, end_utc]
        if symbol:
            where.append("symbol = ?")
            params.append(symbol)
        if modality:
            where.append("modality = ?")
            params.append(modality)
        if direction:
            where.append("direction = ?")
            params.append(direction)
        if session_name:
            where.append("session_name = ?")
            params.append(session_name)

        rows = self.db.query_all(
            f"SELECT * FROM positions WHERE {' AND '.join(where)} ORDER BY close_time_utc DESC",
            tuple(params),
        )
        if result_filter == "WIN":
            rows = [r for r in rows if float(r["net_pnl"]) > 1e-6]
        elif result_filter == "LOSS":
            rows = [r for r in rows if float(r["net_pnl"]) < -1e-6]
        elif result_filter == "FLAT":
            rows = [r for r in rows if abs(float(r["net_pnl"])) <= 1e-6]

        # Movimientos monetarios (deals) contabilizados estrictamente dentro del período
        deal_where = ["deal_time_utc >= ?", "deal_time_utc < ?"]
        deal_params: list[Any] = [start_utc, end_utc]
        if symbol:
            deal_where.append("symbol = ?")
            deal_params.append(symbol)
        if modality:
            deal_where.append("modality = ?")
            deal_params.append(modality)
        deals = self.db.query_all(
            f"SELECT * FROM deals WHERE {' AND '.join(deal_where)} ORDER BY deal_time_utc DESC",
            tuple(deal_params),
        )
        cashflow_net = round(sum(float(d["net_pnl"]) for d in deals), 2)

        # Curva acumulada y resultado por jornada Argentina
        daily: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"date": "", "closed_count": 0, "positions_net_usd": 0.0, "cashflow_net_usd": 0.0}
        )
        for p in rows:
            d_arg = datetime.fromtimestamp(int(p["close_time_utc"]), tz=UTC).astimezone(TZ_ARG).date().isoformat()
            daily[d_arg]["date"] = d_arg
            daily[d_arg]["closed_count"] += 1
            daily[d_arg]["positions_net_usd"] = round(daily[d_arg]["positions_net_usd"] + float(p["net_pnl"]), 2)
        for d in deals:
            d_arg = datetime.fromtimestamp(int(d["deal_time_utc"]), tz=UTC).astimezone(TZ_ARG).date().isoformat()
            daily[d_arg]["date"] = d_arg
            daily[d_arg]["cashflow_net_usd"] = round(daily[d_arg]["cashflow_net_usd"] + float(d["net_pnl"]), 2)

        curve: list[dict[str, Any]] = []
        acc_pos = 0.0
        for p in sorted(rows, key=lambda x: (int(x["close_time_utc"]), int(x["position_id"]))):
            acc_pos = round(acc_pos + float(p["net_pnl"]), 2)
            curve.append(
                {
                    "time_utc": int(p["close_time_utc"]),
                    "time_arg": datetime.fromtimestamp(int(p["close_time_utc"]), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M"),
                    "position_id": p["position_id"],
                    "modality": p["modality"],
                    "net_pnl": float(p["net_pnl"]),
                    "cumulative_usd": acc_pos,
                }
            )

        summary = self.compute_metrics(rows)
        summary["net_cashflow_period_usd"] = cashflow_net

        return {
            "preset": preset,
            "date_from": date_from,
            "date_to": date_to,
            "start_utc": start_utc,
            "end_utc": end_utc,
            "summary": summary,
            "positions": rows,
            "deals": deals,
            "daily": [daily[k] for k in sorted(daily.keys())],
            "curve": curve,
        }

    def get_comparisons_report(self, preset: str = "all", custom_from: str = "", custom_to: str = "", now_utc: int | None = None) -> dict[str, Any]:
        """Genera comparativas auditables entre modalidades, direcciones, sesiones, horarios y filtro H1."""
        start_utc, end_utc, date_from, date_to = resolve_period_bounds(preset, custom_from, custom_to, now_utc)
        closed = self.db.query_all(
            "SELECT * FROM positions WHERE status='CLOSED' AND close_time_utc >= ? AND close_time_utc < ?",
            (start_utc, end_utc),
        )

        start_iso = datetime.fromtimestamp(start_utc, tz=UTC).isoformat()
        end_iso = datetime.fromtimestamp(end_utc, tz=UTC).isoformat()
        signals = self.db.query_all(
            "SELECT * FROM signals WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc DESC",
            (start_iso, end_iso),
        )

        def group_stats(items: list[dict[str, Any]], key_fn: Any) -> list[dict[str, Any]]:
            buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for item in items:
                buckets[str(key_fn(item))].append(item)
            out = []
            for k in sorted(buckets.keys()):
                out.append({"key": k, **self.compute_metrics(buckets[k])})
            return out

        by_modality = []
        for m in ModalityId:
            m_pos = [p for p in closed if p["modality"] == m.value]
            m_sig = [s for s in signals if s["modality"] == m.value]
            by_modality.append(
                {
                    "modality": m.value,
                    "signals_detected": len(m_sig),
                    "signals_accepted": sum(1 for s in m_sig if int(s["accepted"]) == 1),
                    "signals_rejected": sum(1 for s in m_sig if int(s["accepted"]) == 0),
                    **self.compute_metrics(m_pos),
                }
            )

        by_direction = group_stats(closed, lambda p: p["direction"])
        by_session = group_stats(closed, lambda p: p.get("session_name") or "SIN_CLASIFICAR")
        weekday_names = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
        by_weekday = group_stats(
            closed,
            lambda p: weekday_names[datetime.fromtimestamp(int(p["open_time_utc"]), tz=UTC).astimezone(TZ_ARG).weekday()],
        )
        by_hour_arg = group_stats(
            closed,
            lambda p: f"{datetime.fromtimestamp(int(p['open_time_utc']), tz=UTC).astimezone(TZ_ARG).hour:02d}:00 ART",
        )
        by_level = group_stats(
            closed,
            lambda p: (self._extract_level_type(p) or "ORB / SIN_NIVEL"),
        )

        # Señales comunes entre V1 y V2 y señales rechazadas exclusivamente por sesgo H1
        v1_keys = {s["shared_key"]: s for s in signals if s["modality"] == ModalityId.GOLD_LIQUIDITY_TREND.value and s["shared_key"]}
        v2_keys = {s["shared_key"]: s for s in signals if s["modality"] == ModalityId.GOLD_LIQUIDITY_FREE.value and s["shared_key"]}
        common_keys = sorted(set(v1_keys.keys()) & set(v2_keys.keys()))
        rejected_h1_only = [s for s in signals if s["modality"] == ModalityId.GOLD_LIQUIDITY_TREND.value and int(s.get("rejected_only_by_h1") or 0) == 1]

        return {
            "date_from": date_from,
            "date_to": date_to,
            "by_modality": by_modality,
            "by_direction": by_direction,
            "by_session": by_session,
            "by_weekday": by_weekday,
            "by_hour_arg": by_hour_arg,
            "by_liquidity_level": by_level,
            "v1_v2_common_signals": {
                "common_count": len(common_keys),
                "v1_accepted_common": sum(1 for k in common_keys if int(v1_keys[k]["accepted"]) == 1),
                "v2_accepted_common": sum(1 for k in common_keys if int(v2_keys[k]["accepted"]) == 1),
                "rejected_only_by_h1_count": len(rejected_h1_only),
                "rejected_only_by_h1_samples": rejected_h1_only[:30],
            },
        }

    @staticmethod
    def _extract_level_type(pos: dict[str, Any]) -> str:
        import json

        try:
            snap = json.loads(pos.get("context_snapshot_json") or "{}")
            return str(snap.get("source_level_type") or "")
        except Exception:
            return ""

    @staticmethod
    def compute_excursion_audit(positions: list[dict[str, Any]]) -> dict[str, Any]:
        """Calcula tabla de hitos 0.5R..4R, MFE/MAE, tiempos, cierres < 1 min y distancias SL sin inflar denominadores."""
        import json
        import statistics

        total_closed = len(positions)
        milestones_keys = ["0.5R", "1.0R", "1.5R", "2.0R", "2.5R", "3.0R", "3.5R", "4.0R"]
        verified_rows: list[dict[str, Any]] = []
        legacy_or_unverified: list[dict[str, Any]] = []

        for p in positions:
            cov = str(p.get("excursion_coverage") or "")
            qual = str(p.get("excursion_quality") or "")
            samp = int(p.get("excursion_samples") or 0)
            m_json = p.get("milestone_times_json") or "{}"
            try:
                m_dict = json.loads(m_json) if isinstance(m_json, str) else dict(m_json)
            except Exception:
                m_dict = {}
            is_verified = (cov == "VERIFICADA_TICK") or (qual in ("COMPLETA", "PARCIAL") and samp > 0) or bool(m_dict)
            if is_verified:
                verified_rows.append(p)
            else:
                legacy_or_unverified.append(p)

        verified_n = len(verified_rows)

        def _stats(vals: list[float]) -> dict[str, float | None]:
            if not vals:
                return {"mean": None, "median": None, "count": 0}
            return {
                "mean": round(sum(vals) / len(vals), 3),
                "median": round(float(statistics.median(vals)), 3),
                "count": len(vals),
            }

        mfe_rs = [float(p.get("mfe_r") or 0.0) for p in verified_rows]
        mae_rs = [float(p.get("mae_r") or 0.0) for p in verified_rows]

        t_mfe: list[float] = []
        t_mae: list[float] = []
        t_tp: list[float] = []
        t_sl: list[float] = []
        under_60s = 0
        planned_rrs: list[float] = []
        effective_rrs: list[float] = []
        sl_dists_by_sym: dict[str, list[float]] = defaultdict(list)

        milestone_stats: list[dict[str, Any]] = []
        milestone_times: dict[str, list[float]] = {k: [] for k in milestones_keys}
        milestone_hits: dict[str, int] = {k: 0 for k in milestones_keys}

        for p in positions:
            open_ms = int(p.get("fill_time_msc") or ((int(p.get("open_time_utc") or 0)) * 1000))
            close_ms = int(p.get("close_time_msc") or ((int(p.get("close_time_utc") or 0)) * 1000))
            open_s = open_ms / 1000.0
            dur_s = float(max(0, close_ms - open_ms)) / 1000.0 if close_ms >= open_ms else float(p.get("duration_seconds") or 0)
            if int(p.get("closed_under_60s") or 0) == 1 or dur_s < 60.0:
                under_60s += 1

            cr = str(p.get("close_reason") or "")
            if cr == CloseReason.TP.value:
                val = p.get("time_to_tp_seconds")
                t_tp.append(float(val) if val is not None else dur_s)
            elif cr == CloseReason.SL.value:
                val = p.get("time_to_sl_seconds")
                t_sl.append(float(val) if val is not None else dur_s)

            risk_u = float(p.get("risk_usd") or 0.0)
            planned_rrs.append(float(p.get("expected_rr") or p.get("fill_rr") or 0.0))
            if risk_u > 0:
                effective_rrs.append(float(p.get("net_pnl") or 0.0) / risk_u)
            if p.get("entry_price") is not None and p.get("sl_initial") is not None:
                sl_dists_by_sym[str(p.get("symbol") or "")].append(abs(float(p["entry_price"]) - float(p["sl_initial"])))

        for p in verified_rows:
            open_s = float(p.get("fill_time_msc") or ((int(p.get("open_time_utc") or 0)) * 1000)) / 1000.0
            if p.get("mfe_ts_utc") is not None and float(p["mfe_ts_utc"]) >= open_s:
                t_mfe.append(float(p["mfe_ts_utc"]) - open_s)
            if p.get("mae_ts_utc") is not None and float(p["mae_ts_utc"]) >= open_s:
                t_mae.append(float(p["mae_ts_utc"]) - open_s)

            m_raw = p.get("milestone_times_json") or "{}"
            try:
                m_dict = json.loads(m_raw) if isinstance(m_raw, str) else dict(m_raw)
            except Exception:
                m_dict = {}
            mfe_r_val = float(p.get("mfe_r") or 0.0)
            for km in milestones_keys:
                thr = float(km.removesuffix("R"))
                if km in m_dict and isinstance(m_dict[km], dict):
                    milestone_hits[km] += 1
                    ts_m = m_dict[km].get("ts_utc")
                    if ts_m is not None and float(ts_m) >= open_s:
                        milestone_times[km].append(float(ts_m) - open_s)
                elif mfe_r_val >= thr - 1e-6:
                    milestone_hits[km] += 1

        for km in milestones_keys:
            ts_list = milestone_times[km]
            cnt = milestone_hits[km]
            milestone_stats.append(
                {
                    "milestone": km,
                    "reached_count": cnt,
                    "pct_of_verified": round(100.0 * cnt / verified_n, 2) if verified_n > 0 else None,
                    "pct_of_total": round(100.0 * cnt / total_closed, 2) if total_closed > 0 else None,
                    "mean_time_seconds": round(sum(ts_list) / len(ts_list), 1) if ts_list else None,
                    "median_time_seconds": round(float(statistics.median(ts_list)), 1) if ts_list else None,
                }
            )

        return {
            "total_closed": total_closed,
            "verified_sample_count": verified_n,
            "unverified_or_legacy_count": len(legacy_or_unverified),
            "denominator_note": "Los porcentajes de hitos MFE/MAE se calculan exclusivamente sobre operaciones con excursión tick/OHLC verificada.",
            "milestones": milestone_stats,
            "mfe_r": _stats(mfe_rs),
            "mae_r": _stats(mae_rs),
            "time_to_mfe_seconds": _stats(t_mfe),
            "time_to_mae_seconds": _stats(t_mae),
            "time_to_tp_seconds": _stats(t_tp),
            "time_to_sl_seconds": _stats(t_sl),
            "closed_under_60s_count": under_60s,
            "closed_under_60s_pct": round(100.0 * under_60s / total_closed, 2) if total_closed > 0 else 0.0,
            "sl_distance_by_symbol": {sym: _stats(vals) for sym, vals in sorted(sl_dists_by_sym.items()) if sym},
            "planned_rr": _stats(planned_rrs),
            "effective_rr": _stats(effective_rrs),
        }

    @staticmethod
    def infer_rejection_code(reason: str, explicit_code: str = "") -> str:
        if explicit_code:
            return "LEVEL_ALREADY_CONSUMED" if explicit_code == "ALREADY_CONSUMED" else explicit_code
        txt = (reason or "").lower()
        if "modalidad" in txt and "deshabilitada" in txt:
            return "MODALITY_DISABLED"
        if "precio limit" in txt and "ya cruzado" in txt:
            return "LIMIT_PRICE_ALREADY_CROSSED"
        if "mecha" in txt:
            return "REJECTION_WICK_TOO_SMALL"
        if "nivel venc" in txt or "expiró" in txt and "nivel" in txt:
            return "LEVEL_EXPIRED"
        if "no hay" in txt or "sin nivel objetivo" in txt:
            return "NO_VALID_TARGET"
        if "rr neto" in txt or "inferior a 4" in txt:
            return "RR_BELOW_4"
        if "espacio insuficiente" in txt or "margen técnico" in txt or "alcanzó el objetivo" in txt:
            return "INSUFFICIENT_TARGET_SPACE"
        if "h1" in txt or "estructura h1" in txt:
            return "H1_DIRECTION_REJECTED"
        if "recuperación" in txt or "reclaim" in txt:
            return "RECLAIM_TIMEOUT"
        if "extremo del barrido" in txt or "extremo estructural" in txt:
            return "SETUP_EXTREME_INVALIDATED"
        if "ventana de 15" in txt or "retes" in txt or "expirado" in txt or "confirmación" in txt or "mss" in txt:
            return "CONFIRMATION_TIMEOUT"
        if "spread" in txt:
            return "SPREAD_TOO_HIGH"
        if "volumen mínimo" in txt:
            return "MINIMUM_VOLUME_EXCEEDS_RISK"
        if "noticia" in txt:
            return "NEWS_BLOCKED"
        if "presupuesto" in txt or "exposición" in txt or "límite global" in txt or "ya tiene 1" in txt or "margen libre" in txt:
            return "RISK_BUDGET_EXHAUSTED"
        if "cerrado" in txt or "cierre semanal" in txt or "feriado" in txt:
            return "MARKET_CLOSED"
        if "stale" in txt or "antig" in txt or "feed" in txt:
            return "FEED_STALE"
        if "incomplet" in txt or "sin datos" in txt:
            return "DATA_INCOMPLETE"
        return "EXECUTION_ERROR"

    @staticmethod
    def compute_extended_breakdowns(
        positions: list[dict[str, Any]],
        setups: list[dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Genera desgloses estadísticos V1.2 por setup_type, dirección, nivel, hora NY, día, contexto, duración y distancia SL."""
        import json

        setup_by_id = {str(s["setup_id"]): s for s in (setups or []) if s.get("setup_id")}
        closed = [p for p in positions if str(p.get("status") or "CLOSED") == "CLOSED"]

        def _summarize_bucket(rows: list[dict[str, Any]], setups_n: int | None = None) -> dict[str, Any]:
            m = AccountingService.compute_metrics(rows)
            mfe_vals = [float(r["mfe_r"]) for r in rows if r.get("mfe_r") is not None]
            mae_vals = [float(r["mae_r"]) for r in rows if r.get("mae_r") is not None]
            n = len(rows)
            m["mfe_r_mean"] = round(sum(mfe_vals) / len(mfe_vals), 3) if mfe_vals else None
            m["mae_r_mean"] = round(sum(mae_vals) / len(mae_vals), 3) if mae_vals else None
            m["sample_size"] = n
            m["unique_setups"] = setups_n if setups_n is not None else len({str(r.get("setup_id") or r.get("position_id")) for r in rows})
            m["sample_sufficient"] = n >= 10
            m["sample_note"] = "" if n >= 10 else "Muestra < 10 operaciones: no concluir superioridad estadística"
            return m

        buckets: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for p in closed:
            sid = str(p.get("setup_id") or "")
            st = setup_by_id.get(sid) or {}
            snap_raw = p.get("context_snapshot_json") or "{}"
            try:
                snap = json.loads(snap_raw) if isinstance(snap_raw, str) else dict(snap_raw)
            except Exception:
                snap = {}

            stype = str(p.get("setup_type") or snap.get("setup_type") or st.get("setup_type") or st.get("setup_family") or "SIN_CLASIFICAR")
            buckets["by_setup_type"][stype].append(p)
            buckets["by_direction"][str(p.get("direction") or "")].append(p)
            buckets["by_symbol"][str(p.get("symbol") or "")].append(p)
            buckets["by_modality"][str(p.get("modality") or "")].append(p)
            ltype = str(snap.get("source_level_type") or st.get("source_level_type") or "DESCONOCIDO")
            buckets["by_liquidity_type"][ltype].append(p)
            buckets["by_session"][str(p.get("session_name") or "OTRA")].append(p)
            h1_b = str(snap.get("h1_bias") or st.get("h1_bias") or "NO_REGISTRADO")
            buckets["by_h1_bias"][h1_b].append(p)
            m15_b = str(snap.get("m15_bias") or "NO_REGISTRADO")
            buckets["by_m15_bias"][m15_b].append(p)

            ot = int(p.get("open_time_utc") or 0)
            if ot > 0:
                dt_ny = datetime.fromtimestamp(ot, tz=UTC).astimezone(TZ_NY)
                buckets["by_entry_hour_ny"][f"{dt_ny.hour:02d}:00 NY"].append(p)
                buckets["by_weekday"][dt_ny.strftime("%A")].append(p)

            dur_s = int(p.get("duration_seconds") or 0)
            dur_lbl = "< 1 min" if dur_s < 60 else ("1-15 min" if dur_s < 900 else ("15-60 min" if dur_s < 3600 else "> 60 min"))
            buckets["by_duration"][dur_lbl].append(p)

            ep = p.get("entry_price")
            slp = p.get("sl_initial")
            if ep is not None and slp is not None:
                dist = abs(float(ep) - float(slp))
                sym = str(p.get("symbol") or "")
                if sym == "XAUUSD":
                    sl_lbl = "< 2 USD" if dist < 2.0 else ("2-5 USD" if dist < 5.0 else "> 5 USD")
                else:
                    sl_lbl = "< 20 pts" if dist < 20.0 else ("20-50 pts" if dist < 50.0 else "> 50 pts")
                buckets["by_sl_distance"][sl_lbl].append(p)

        return {
            dim: {k: _summarize_bucket(rows) for k, rows in sorted(groups.items())}
            for dim, groups in buckets.items()
        }

    @classmethod
    def compute_funnel_report(
        cls,
        db: Database,
        *,
        engine_version: str = "1.2.0",
        filters: dict[str, Any] | None = None,
        active_start_utc: int | None = None,
    ) -> dict[str, Any]:
        """Construye embudo estratégico dual (setups únicos y eventos) separado por oro/NASDAQ y calentamiento."""
        flt = filters or {}
        f_sym = str(flt.get("symbol") or "").strip().upper()
        f_mod = str(flt.get("modality") or "").strip()
        f_dir = str(flt.get("direction") or "").strip().upper()
        f_ses = str(flt.get("session") or "").strip()
        f_lvl = str(flt.get("liquidity_type") or "").strip().upper()
        f_stype = str(flt.get("setup_type") or "").strip().upper()
        f_rej = str(flt.get("rejection_code") or "").strip().upper()
        f_from = str(flt.get("from_date") or "").strip()
        f_to = str(flt.get("to_date") or "").strip()
        include_warmup = str(flt.get("include_warmup") or "").lower() in ("1", "true", "yes")

        def _date_ok_ts(ts_utc: int | None, iso_str: str | None) -> bool:
            # Parse ISO timestamps even with no explicit date filter; otherwise
            # warmup signals, attempts and orders leak into active-period totals.
            event_ts: float | None = None
            if ts_utc is not None and ts_utc > 0:
                event_ts = float(ts_utc)
            elif iso_str:
                try:
                    parsed = datetime.fromisoformat(str(iso_str))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=UTC)
                    event_ts = parsed.timestamp()
                except (ValueError, TypeError):
                    pass
            if active_start_utc is not None and not include_warmup and event_ts is not None and event_ts < active_start_utc:
                return False
            if event_ts is None or (not f_from and not f_to):
                return True
            d_arg = datetime.fromtimestamp(event_ts, tz=UTC).astimezone(TZ_ARG).date().isoformat()
            return not ((f_from and d_arg < f_from) or (f_to and d_arg > f_to))

        levels = db.query_all("SELECT * FROM liquidity_levels")
        setups = db.query_all("SELECT * FROM setups")
        transitions = db.query_all("SELECT * FROM setup_transitions ORDER BY id ASC")
        signals = db.query_all("SELECT * FROM signals ORDER BY rowid ASC")
        attempts = db.query_all("SELECT * FROM execution_attempts ORDER BY rowid ASC")
        orders_rows = db.query_all("SELECT * FROM orders ORDER BY rowid ASC")
        positions = db.query_all("SELECT * FROM positions")
        ors = db.query_all("SELECT * FROM opening_ranges")
        try:
            smc_zones_rows = db.query_all("SELECT * FROM smc_zones")
            smc_events_rows = db.query_all("SELECT * FROM smc_events")
        except Exception:
            smc_zones_rows = []
            smc_events_rows = []

        setup_by_id = {str(s["setup_id"]): s for s in setups}
        sig_by_setup: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for sg in signals:
            sig_by_setup[str(sg["setup_id"])].append(sg)

        def _setup_matches(s: dict[str, Any]) -> bool:
            if f_sym and str(s.get("symbol") or "").upper() != f_sym:
                return False
            if f_dir and str(s.get("direction") or "").upper() != f_dir:
                return False
            if f_lvl and f_lvl not in str(s.get("source_level_type") or "").upper():
                return False
            st_val = str(s.get("setup_type") or s.get("setup_family") or "").upper()
            if f_stype and st_val != f_stype:
                return False
            s_ts = s.get("sweep_bar_time") or s.get("mss_bar_time") or s.get("trigger_bar_time")
            if not _date_ok_ts(int(s_ts) if s_ts else None, s.get("created_utc")):
                return False
            s_sigs = sig_by_setup.get(str(s["setup_id"])) or []
            if f_mod:
                if str(s.get("modality") or "") != f_mod and not any(str(g.get("modality")) == f_mod for g in s_sigs):
                    return False
            if f_ses:
                if not any(f_ses.lower() in str(g.get("session_name") or "").lower() for g in s_sigs):
                    return False
            if f_rej:
                rc = cls.infer_rejection_code(str(s.get("reason") or ""), str(s.get("rejection_code") or ""))
                sig_rcs = [cls.infer_rejection_code(str(g.get("decision_reason") or ""), str(g.get("rejection_code") or "")) for g in s_sigs if int(g.get("accepted") or 0) == 0]
                if rc != f_rej and f_rej not in sig_rcs:
                    return False
            return True

        filtered_setups = [s for s in setups if _setup_matches(s)]
        filtered_setup_ids = {str(s["setup_id"]) for s in filtered_setups}

        filtered_levels = [
            l
            for l in levels
            if (not f_sym or str(l.get("symbol") or "").upper() == f_sym)
            and (not f_lvl or f_lvl in str(l.get("level_type") or "").upper())
            and _date_ok_ts(l.get("available_from_utc"), None)
        ]

        filtered_signals = []
        for g in signals:
            if f_sym and str(g.get("symbol") or "").upper() != f_sym:
                continue
            if f_mod and str(g.get("modality") or "") != f_mod:
                continue
            if f_dir and str(g.get("direction") or "").upper() != f_dir:
                continue
            if f_ses and f_ses.lower() not in str(g.get("session_name") or "").lower():
                continue
            if f_stype and str(g.get("setup_type") or "").upper() != f_stype:
                continue
            if not _date_ok_ts(None, g.get("ts_utc")):
                continue
            if f_rej:
                rc = cls.infer_rejection_code(str(g.get("decision_reason") or ""), str(g.get("rejection_code") or ""))
                if int(g.get("accepted") or 0) == 1 or rc != f_rej:
                    continue
            filtered_signals.append(g)

        filtered_attempts = [
            a
            for a in attempts
            if (not f_sym or str(a.get("symbol") or "").upper() == f_sym)
            and (not f_mod or str(a.get("modality") or "") == f_mod)
            and (not f_dir or str(a.get("direction") or "").upper() == f_dir)
            and _date_ok_ts(None, a.get("ts_utc"))
            and (str(a.get("setup_id")) in filtered_setup_ids or (not f_lvl and not f_stype))
        ]

        filtered_positions = [
            p
            for p in positions
            if (not f_sym or str(p.get("symbol") or "").upper() == f_sym)
            and (not f_mod or str(p.get("modality") or "") == f_mod)
            and (not f_dir or str(p.get("direction") or "").upper() == f_dir)
            and (not f_ses or f_ses.lower() in str(p.get("session_name") or "").lower())
            and (not f_stype or str(p.get("setup_type") or "").upper() == f_stype)
            and _date_ok_ts(p.get("open_time_utc"), None)
        ]

        tr_by_setup: dict[str, set[str]] = defaultdict(set)
        for t in transitions:
            if str(t.get("setup_id")) in filtered_setup_ids:
                tr_by_setup[str(t["setup_id"])].add(str(t.get("to_state") or ""))

        unique_sweeps = sum(1 for sid in filtered_setup_ids if "SWEEP_DETECTED" in tr_by_setup[sid] or (setup_by_id[sid].get("engine_type") == "MOTOR_A_LIQUIDITY" and str(setup_by_id[sid].get("setup_type") or "") != "LIQUIDITY_REJECTION" and setup_by_id[sid].get("sweep_bar_time")))
        unique_rejections = sum(1 for sid in filtered_setup_ids if "REJECTION_DETECTED" in tr_by_setup[sid] or str(setup_by_id[sid].get("setup_type") or "") == "LIQUIDITY_REJECTION")
        unique_reclaims = sum(1 for sid in filtered_setup_ids if "RECLAIM_CONFIRMED" in tr_by_setup[sid] or setup_by_id[sid].get("reclaim_bar_time"))
        unique_confirms = sum(
            1
            for sid in filtered_setup_ids
            if any(st in tr_by_setup[sid] for st in ("CONFIRMATION_DETECTED", "MSS_CONFIRMED", "VALIDATING_TRADE"))
            or setup_by_id[sid].get("trigger_bar_time")
        )
        unique_orb_breaks = sum(1 for sid in filtered_setup_ids if setup_by_id[sid].get("engine_type") == "MOTOR_B_ORB")
        unique_orb_retests = sum(1 for sid in filtered_setup_ids if setup_by_id[sid].get("engine_type") == "MOTOR_B_ORB" and ("RETEST_DETECTED" in tr_by_setup[sid] or "WAITING_TRIGGER" in tr_by_setup[sid] or "VALIDATING_TRADE" in tr_by_setup[sid]))

        accepted_sigs = [g for g in filtered_signals if int(g.get("accepted") or 0) == 1]
        rejected_sigs = [g for g in filtered_signals if int(g.get("accepted") or 0) == 0]

        filled_attempts = [a for a in filtered_attempts if str(a.get("state") or "") in ("FILLED", "FILLED_AND_CLOSED")]
        closed_pos = [p for p in filtered_positions if str(p.get("status") or "") == "CLOSED"]
        win_pos = [p for p in closed_pos if float(p.get("net_pnl") or 0.0) > 1e-6]
        tp_pos = [p for p in closed_pos if str(p.get("close_reason") or "") == CloseReason.TP.value]
        sl_pos = [p for p in closed_pos if str(p.get("close_reason") or "") == CloseReason.SL.value]

        valid_or_days = sum(1 for r in ors if int(r.get("integrity_ok") or 0) == 1 and _date_ok_ts(r.get("start_utc"), None))

        # Métricas dedicadas del embudo SMC V1.3 (separando setups únicos, órdenes limit y posiciones)
        smc_setups = [s for s in filtered_setups if str(s.get("engine_type") or "") == "MOTOR_SMC"]
        smc_setup_ids = {str(s["setup_id"]) for s in smc_setups}
        smc_orders = [
            o for o in orders_rows
            if str(o.get("order_kind") or "") == "LIMIT"
            and (not f_sym or str(o.get("symbol") or "").upper() == f_sym)
            and (not f_mod or str(o.get("modality") or "") == f_mod)
            and (not f_dir or str(o.get("direction") or "").upper() == f_dir)
            and _date_ok_ts(None, o.get("created_utc"))
            and (str(o.get("setup_id") or "") in smc_setup_ids or not (f_lvl or f_stype))
        ]
        smc_zones_flt = [
            z for z in smc_zones_rows
            if (not f_sym or str(z.get("symbol") or "").upper() == f_sym)
            and (not f_dir or str(z.get("direction") or "").upper() == f_dir)
            and _date_ok_ts(z.get("available_from_utc"), None)
        ]
        smc_ev_flt = [
            e for e in smc_events_rows
            if (not f_sym or str(e.get("symbol") or "").upper() == f_sym)
            and (not f_dir or str(e.get("direction") or "").upper() == f_dir)
            and _date_ok_ts(e.get("confirmed_at_utc"), None)
        ]
        smc_pos_closed = [p for p in closed_pos if str(p.get("modality") or "") in ("XAUUSD_SMC_REVERSAL", "XAUUSD_SMC_CONTINUATION", "NAS100_SMC_REVERSAL", "NAS100_SMC_CONTINUATION")]
        smc_safety_closes = sum(
            1 for p in smc_pos_closed
            if str(p.get("close_reason") or "") not in (CloseReason.TP.value, CloseReason.SL.value)
        )
        smc_funnel = {
            "sweeps_detected": sum(1 for sid in smc_setup_ids if "SWEEP_DETECTED" in tr_by_setup[sid]),
            "bos_events": sum(1 for e in smc_ev_flt if str(e.get("kind")) == "BOS" and str(e.get("timeframe")) == "M5"),
            "choch_events": sum(1 for e in smc_ev_flt if str(e.get("kind")) == "CHOCH" and str(e.get("timeframe")) == "M5"),
            "mss_events": sum(1 for e in smc_ev_flt if str(e.get("kind")) == "MSS" and str(e.get("timeframe")) == "M5"),
            "displacements": sum(1 for e in smc_ev_flt if int(e.get("is_displacement") or 0) == 1 and str(e.get("timeframe")) == "M5"),
            "fvgs_valid": sum(1 for z in smc_zones_flt if str(z.get("zone_kind")) == "FVG"),
            "obs_valid": sum(1 for z in smc_zones_flt if str(z.get("zone_kind")) == "OB"),
            "setups_unique": len(smc_setups),
            "orders_pending_total": len(smc_orders),
            "orders_active_now": sum(1 for o in smc_orders if str(o.get("state")) == "PLACED"),
            "orders_filled": sum(1 for o in smc_orders if str(o.get("state")) == "FILLED"),
            "orders_expired": sum(1 for o in smc_orders if str(o.get("state")) == "EXPIRED"),
            "orders_cancelled": sum(1 for o in smc_orders if str(o.get("state")) == "CANCELLED"),
            "positions_closed": len(smc_pos_closed),
            "tp": sum(1 for p in smc_pos_closed if str(p.get("close_reason") or "") == CloseReason.TP.value),
            "sl": sum(1 for p in smc_pos_closed if str(p.get("close_reason") or "") == CloseReason.SL.value),
            "safety_closes": smc_safety_closes,
        }

        # Distribución de rechazos deduplicada por setup/evento
        rej_counts: dict[str, int] = defaultdict(int)
        rej_sources: dict[str, dict[str, int]] = defaultdict(lambda: {"setups": 0, "signals": 0, "execution": 0})
        seen_setup_rej: set[tuple[str, str]] = set()
        for s in filtered_setups:
            if s.get("state") in ("SETUP_INVALIDATED", "SETUP_EXPIRED"):
                code = cls.infer_rejection_code(str(s.get("reason") or ""), str(s.get("rejection_code") or ""))
                rk = (str(s["setup_id"]), code)
                if rk not in seen_setup_rej:
                    seen_setup_rej.add(rk)
                    rej_counts[code] += 1
                    rej_sources[code]["setups"] += 1
        for g in rejected_sigs:
            code = cls.infer_rejection_code(str(g.get("decision_reason") or ""), str(g.get("rejection_code") or ""))
            rej_counts[code] += 1
            rej_sources[code]["signals"] += 1
        for a in filtered_attempts:
            if str(a.get("state") or "") in ("REJECTED", "REJECTED_CHECK"):
                code = cls.infer_rejection_code(str(a.get("error_message") or ""), str(a.get("rejection_code") or ""))
                rej_counts[code] += 1
                rej_sources[code]["execution"] += 1

        rejection_breakdown = [
            {
                "rejection_code": code,
                "total": cnt,
                "setups": rej_sources[code]["setups"],
                "signals": rej_sources[code]["signals"],
                "execution": rej_sources[code]["execution"],
            }
            for code, cnt in sorted(rej_counts.items(), key=lambda x: (-x[1], x[0]))
        ]

        return {
            "engine_version": engine_version,
            "warmup_excluded": bool(active_start_utc is not None and not include_warmup),
            "filters_applied": flt,
            "levels_summary": {
                "total": len(filtered_levels),
                "available": sum(1 for l in filtered_levels if l.get("status") == "AVAILABLE"),
                "touched": sum(1 for l in filtered_levels if l.get("status") in ("TOUCHED", "REACHED")),
                "swept": sum(1 for l in filtered_levels if l.get("status") == "SWEPT"),
                "consumed": sum(1 for l in filtered_levels if l.get("status") == "CONSUMED"),
                "invalidated": sum(1 for l in filtered_levels if l.get("status") in ("INVALIDATED", "EXPIRED")),
            },
            "gold_funnel": {
                "levels_available": sum(1 for l in filtered_levels if str(l.get("symbol")) == "XAUUSD"),
                "sweeps_detected": unique_sweeps,
                "rejections_detected": unique_rejections,
                "reclaims_confirmed": unique_reclaims,
                "confirmations_m1": sum(1 for sid in filtered_setup_ids if setup_by_id[sid].get("engine_type") == "MOTOR_A_LIQUIDITY" and (setup_by_id[sid].get("trigger_bar_time") or "CONFIRMATION_DETECTED" in tr_by_setup[sid])),
                "trades_closed": sum(1 for p in closed_pos if str(p.get("symbol")) == "XAUUSD"),
                "tp": sum(1 for p in tp_pos if str(p.get("symbol")) == "XAUUSD"),
                "sl": sum(1 for p in sl_pos if str(p.get("symbol")) == "XAUUSD"),
            },
            "nasdaq_funnel": {
                "valid_or_days": valid_or_days,
                "orb_breakouts": unique_orb_breaks,
                "retests_detected": unique_orb_retests,
                "confirmations": sum(1 for sid in filtered_setup_ids if setup_by_id[sid].get("engine_type") == "MOTOR_B_ORB" and setup_by_id[sid].get("trigger_bar_time")),
                "trades_closed": sum(1 for p in closed_pos if str(p.get("symbol")) == "NAS100"),
                "tp": sum(1 for p in tp_pos if str(p.get("symbol")) == "NAS100"),
                "sl": sum(1 for p in sl_pos if str(p.get("symbol")) == "NAS100"),
            },
            "unique_setups_funnel": {
                "setups_total": len(filtered_setups),
                "gold_sweeps_detected": unique_sweeps,
                "gold_rejections_detected": unique_rejections,
                "gold_reclaims_confirmed": unique_reclaims,
                "orb_breakouts_detected": unique_orb_breaks,
                "structural_confirmations": unique_confirms,
                "setups_with_accepted_signal": len({str(g["setup_id"]) for g in accepted_sigs}),
                "setups_executed": len({str(p.get("setup_id")) for p in filtered_positions if p.get("setup_id")}),
                "trades_closed": len(closed_pos),
                "trades_won": len(win_pos),
            },
            "events_funnel": {
                "transitions_recorded": sum(1 for t in transitions if str(t.get("setup_id")) in filtered_setup_ids),
                "signals_total": len(filtered_signals),
                "signals_accepted": len(accepted_sigs),
                "signals_rejected": len(rejected_sigs),
                "orders_attempted": len(filtered_attempts),
                "orders_filled": len(filled_attempts),
                "positions_closed": len(closed_pos),
                "positions_won": len(win_pos),
            },
            "smc_funnel": smc_funnel,
            "rejection_breakdown": rejection_breakdown,
            "recent_setups": [
                {
                    "setup_id": s["setup_id"],
                    "symbol": s["symbol"],
                    "modality": s["modality"],
                    "setup_type": s.get("setup_type") or s.get("setup_family") or "",
                    "wick_ratio": s.get("wick_ratio"),
                    "direction": s.get("direction"),
                    "state": s.get("state"),
                    "source_level_type": s.get("source_level_type"),
                    "source_level_price": s.get("source_level_price"),
                    "rejection_code": cls.infer_rejection_code(str(s.get("reason") or ""), str(s.get("rejection_code") or ""))
                    if s.get("state") in ("SETUP_INVALIDATED", "SETUP_EXPIRED")
                    else str(s.get("rejection_code") or ""),
                    "reason": s.get("reason"),
                    "created_utc": s.get("created_utc"),
                }
                for s in sorted(filtered_setups, key=lambda x: str(x.get("created_utc") or ""), reverse=True)[:150]
            ],
        }

    @classmethod
    def get_setup_detail(cls, db: Database, setup_id: str) -> dict[str, Any] | None:
        setup = db.query_one("SELECT * FROM setups WHERE setup_id=?", (setup_id,))
        if setup is None:
            return None
        transitions = db.query_all("SELECT * FROM setup_transitions WHERE setup_id=? ORDER BY id ASC", (setup_id,))
        signals = db.query_all("SELECT * FROM signals WHERE setup_id=? ORDER BY rowid ASC", (setup_id,))
        attempts = db.query_all("SELECT * FROM execution_attempts WHERE setup_id=? ORDER BY rowid ASC", (setup_id,))
        positions = db.query_all("SELECT * FROM positions WHERE setup_id=? ORDER BY open_time_utc ASC", (setup_id,))
        level = None
        if setup.get("source_level_id"):
            level = db.query_one("SELECT * FROM liquidity_levels WHERE level_id=?", (setup["source_level_id"],))
        return {
            "setup": setup,
            "source_level": level,
            "transitions": transitions,
            "signals": signals,
            "execution_attempts": attempts,
            "positions": positions,
        }
