"""Contabilidad exclusiva de NanoLiquidity, MFE/MAE, historial y comparativas auditables."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from .db import Database
from .models import CloseReason, ModalityId, QuoteTick
from .time_utils import TZ_ARG, UTC, arg_date_bounds, arg_day_bounds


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
        """Actualiza MFE y MAE para posiciones abiertas con cotizaciones frescas."""
        from .config import utc_iso_now

        open_rows = self.db.query_all("SELECT * FROM positions WHERE status='OPEN'")
        if not open_rows:
            return
        with self.db.transaction(immediate=True) as conn:
            for row in open_rows:
                sym = str(row["symbol"])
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
                mfe_usd = max(float(row["mfe_usd"]), max(0.0, pnl_mark))
                mae_usd = min(float(row["mae_usd"]), min(0.0, pnl_mark))
                mfe_r = round(mfe_usd / risk_usd, 3) if risk_usd > 0 else 0.0
                mae_r = round(mae_usd / risk_usd, 3) if risk_usd > 0 else 0.0
                samples = int(row["excursion_samples"]) + 1
                quality = "COMPLETA" if samples >= 5 else "PARCIAL"
                conn.execute(
                    """
                    UPDATE positions
                    SET mfe_usd=?, mae_usd=?, mfe_r=?, mae_r=?, excursion_samples=?, excursion_quality=?, updated_utc=?
                    WHERE position_id=?
                    """,
                    (round(mfe_usd, 4), round(mae_usd, 4), mfe_r, mae_r, samples, quality, utc_iso_now(), int(row["position_id"])),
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
