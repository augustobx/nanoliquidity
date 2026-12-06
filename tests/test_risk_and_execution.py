"""Pruebas obligatorias de riesgo, noticias, cierre semanal, MT5 y reconciliación."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from nanoliquidity.calendar_service import EconomicCalendarService, parse_calendar_events_faireconomy
from nanoliquidity.db import Database
from nanoliquidity.engine import NanoLiquidityEngine
from nanoliquidity.execution import ExecutionManager, resolve_effective_weekly_close
from nanoliquidity.models import CloseReason, LiquidityLevel, ModalityId, QuoteTick, Side
from nanoliquidity.risk import RiskBudgetManager, evaluate_trade_plan
from nanoliquidity.time_utils import TZ_ARG, TZ_NY, UTC, utc_to_mt5_server_dt
from tests.conftest import FakeMT5Gateway, default_nas_spec, default_xau_spec, make_bar


def test_lot_rounding_min_lot_margin_and_slippage_repair(temp_env):
    _, cfg_path, cfg, gw = temp_env
    db = Database(cfg["db_path"])
    budget_mgr = RiskBudgetManager(db, cfg)
    exec_mgr = ExecutionManager(gw, db, cfg, budget_mgr)
    now_u = int(datetime(2026, 12, 4, 12, 0, tzinfo=UTC).timestamp())
    gw.now_utc = now_u

    lvls = [LiquidityLevel("T1", "XAUUSD", "PDH", "HIGH", 3760.0, now_u - 3600, now_u - 3600, "PREV", "2026-12-03")]
    q = QuoteTick("XAUUSD", now_u, now_u * 1000, 3704.8, 3705.0)
    gw.ticks["XAUUSD"] = q

    # 1) Con swap previsible V1.1 (predictable_swap_days=1), 0.04 superaría USD 25 -> redondeo estricto hacia abajo a 0.03
    plan = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, 3699.0, lvls, 10000.0, 25.0, now_u)
    assert plan.approved is True
    assert plan.volume == 0.03
    assert plan.reserved_risk_usd <= 25.0
    assert plan.estimated_swap_usd > 0

    # Sin swap previsible (0 días), 0.04 cuesta ~USD 24.41 <= 25.00
    cfg_noswap = {**cfg, "execution": {**cfg["execution"], "predictable_swap_days": 0}}
    plan_ns = evaluate_trade_plan(gw, cfg_noswap, default_xau_spec(), q, Side.BUY, 3699.0, lvls, 10000.0, 25.0, now_u)
    assert plan_ns.approved is True and plan_ns.volume == 0.04

    # 2) Volumen mínimo incompatible cuando SL es demasiado ancho (> USD 25 para 0.01 lot)
    plan_wide = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, 3670.0, lvls, 10000.0, 25.0, now_u)
    assert plan_wide.approved is False
    assert "Volumen mínimo" in plan_wide.reason

    # 3) Margen insuficiente
    plan_nomargin = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, 3699.0, lvls, 1.0, 25.0, now_u)
    assert plan_nomargin.approved is False
    assert "Margen libre insuficiente" in plan_nomargin.reason

    # 4) Slippage adverso post-fill que rompe RR < 4R -> cierre correctivo obligatorio sin ampliar SL ni inventar TP
    gw.fill_slippage_delta = 6.0  # entrada real 3711 -> riesgo mayor y RR cae debajo de 4R
    ok, msg, pid = exec_mgr.execute_trade_plan("GOLD_LIQUIDITY_TREND", "S1", plan, default_xau_spec(), "NUEVA_YORK", "test", {}, 10000.0, now_u)
    assert ok is False
    assert "Cierre correctivo" in msg
    assert len(gw.positions) == 0  # verificamos que fue cerrada en MT5

    # 5) Fallo al colocar SL/TP -> cierre correctivo obligatorio
    gw.fill_slippage_delta = 0.0
    gw.omit_sl_tp_on_open = True
    gw.next_sltp_fail = True
    ok2, msg2, _ = exec_mgr.execute_trade_plan("GOLD_LIQUIDITY_FREE", "S2", plan, default_xau_spec(), "NUEVA_YORK", "test", {}, 10000.0, now_u)
    assert ok2 is False
    assert "SL/TP" in msg2
    assert len(gw.positions) == 0


def test_daily_budget_overnight_correlation_and_alternating_priority(temp_env):
    _, _, cfg, gw = temp_env
    db = Database(cfg["db_path"])
    mgr = RiskBudgetManager(db, cfg)
    now_u = int(datetime(2026, 12, 4, 15, 0, tzinfo=UTC).timestamp())
    yesterday_u = now_u - 86400

    # Insertar: 1 pérdida cerrada hoy de -50 USD y 1 ganancia cerrada hoy de +100 USD
    # Las ganancias NO restablecen el presupuesto consumido por pérdidas!
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO positions(position_id, ticket, modality, magic, symbol, direction, volume, open_time_utc, close_time_utc, requested_entry, entry_price, sl_initial, tp_initial, sl_current, tp_current, expected_rr, fill_rr, risk_usd, net_pnl, status, close_reason, updated_utc)
            VALUES (1, 1, 'GOLD_LIQUIDITY_TREND', 26120101, 'XAUUSD', 'BUY', 0.03, ?, ?, 3700, 3700, 3693, 3730, 3693, 3730, 4.2, 4.2, 25.0, -50.0, 'CLOSED', 'SL', '2026-12-04T12:00:00Z'),
                   (2, 2, 'NASDAQ_OPENING_RANGE', 26120103, 'NAS100', 'BUY', 0.2, ?, ?, 27000, 27000, 26900, 27400, 26900, 27400, 4.0, 4.0, 25.0, 100.0, 'CLOSED', 'TP', '2026-12-04T14:00:00Z'),
                   (3, 3, 'GOLD_LIQUIDITY_FREE', 26120102, 'XAUUSD', 'SELL', 0.03, ?, NULL, 3720, 3720, 3727, 3690, 3727, 3690, 4.2, 4.2, 25.0, 0.0, 'OPEN', '', '2026-12-04T14:30:00Z')
            """,
            (now_u - 7200, now_u - 3600, now_u - 5400, now_u - 1800, yesterday_u),
        )

    snap = mgr.get_budget_snapshot(now_u)
    assert snap.realized_losses_today_usd == 50.0
    assert snap.open_reserved_risk_usd == 25.0  # posición mantenida entre jornadas conserva su reserva
    assert snap.budget_remaining_usd == 25.0
    assert snap.correlated_gold_exposure_usd == 25.0

    # Reserva atómica: primera toma los 25 restantes, segunda queda bloqueada
    ok1, r1, _ = mgr.try_reserve_atomic("GOLD_LIQUIDITY_TREND", "SA", "XAUUSD", 25.0, 10000.0, now_u)
    ok2, r2, _ = mgr.try_reserve_atomic("NASDAQ_OPENING_RANGE", "SB", "NAS100", 25.0, 10000.0, now_u)
    assert ok1 is True and r1 is not None
    assert ok2 is False and r2 is None

    # Prioridad alternada V1 -> V2 -> V1
    p1 = mgr.order_gold_modalities_by_priority([ModalityId.GOLD_LIQUIDITY_TREND, ModalityId.GOLD_LIQUIDITY_FREE])
    p2 = mgr.order_gold_modalities_by_priority([ModalityId.GOLD_LIQUIDITY_TREND, ModalityId.GOLD_LIQUIDITY_FREE])
    assert p1[0] == ModalityId.GOLD_LIQUIDITY_TREND
    assert p2[0] == ModalityId.GOLD_LIQUIDITY_FREE


def test_news_blocking_and_calendar_health(temp_env):
    _, _, cfg, _ = temp_env
    db = Database(cfg["db_path"])
    cal = EconomicCalendarService(db, cfg)

    ev_dt = datetime(2026, 12, 4, 8, 30, tzinfo=TZ_NY)
    ev_utc = int(ev_dt.astimezone(UTC).timestamp())

    # Sin calendario cargado -> bloquea nuevas entradas
    res_empty = cal.evaluate_block(ev_utc - 3600)
    assert res_empty.blocked is True

    # Cargar evento real USD High impact en DB
    parsed = parse_calendar_events_faireconomy(
        [{"title": "Non-Farm Employment Change", "country": "USD", "impact": "High", "date": ev_dt.isoformat()}],
        15,
        15,
        "FAIRECONOMY_FF_JSON",
    )
    with db.transaction(immediate=True) as conn:
        e = parsed[0]
        conn.execute(
            "INSERT INTO news_events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (e["event_id"], e["title"], e["currency"], e["impact"], e["event_utc"], e["block_start_utc"], e["block_end_utc"], e["source"], "", "", datetime.now(tz=UTC).isoformat()),
        )
        conn.execute(
            "INSERT OR REPLACE INTO news_health VALUES(1,'FAIRECONOMY_FF_JSON','OK',?,?,?,?,'1','OK')",
            (datetime.fromtimestamp(ev_utc, tz=UTC).isoformat(), datetime.fromtimestamp(ev_utc, tz=UTC).isoformat(), ev_utc - 86400, ev_utc + 86400),
        )

    assert cal.evaluate_block(ev_utc - 10 * 60).blocked is True   # 10 min antes -> bloqueado
    assert cal.evaluate_block(ev_utc + 10 * 60).blocked is True   # 10 min después -> bloqueado
    assert cal.evaluate_block(ev_utc - 20 * 60).blocked is False  # 20 min antes -> libre
    assert cal.evaluate_block(ev_utc + 20 * 60).blocked is False  # 20 min después -> libre


def test_account_guards_uncertain_partial_fill_and_weekly_close(temp_env):
    _, cfg_path, cfg, gw = temp_env
    db = Database(cfg["db_path"])
    budget_mgr = RiskBudgetManager(db, cfg)
    exec_mgr = ExecutionManager(gw, db, cfg, budget_mgr)

    # 1) Cuenta REAL rechazada, Cuenta NETTING rechazada
    gw.account = gw.account.__class__(**{**gw.account.__dict__, "trade_mode": 2})
    assert gw.validate_account("Pepperstone", True, True, True, False).ok is False
    gw.account = gw.account.__class__(**{**gw.account.__dict__, "trade_mode": 0, "margin_mode": 0})
    assert gw.validate_account("Pepperstone", True, True, True, False).ok is False
    gw.account = gw.account.__class__(**{**gw.account.__dict__, "margin_mode": 2})

    # 2) Resultado incierto (order_send -> None pero abrió en MT5) + Magic ajeno protegido
    now_u = int(datetime(2026, 12, 4, 15, 0, tzinfo=UTC).timestamp())
    gw.now_utc = now_u
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", now_u, now_u * 1000, 3704.8, 3705.0)
    lvls = [LiquidityLevel("T1", "XAUUSD", "PDH", "HIGH", 3760.0, now_u - 3600, now_u - 3600, "PREV", "2026-12-03")]
    plan = evaluate_trade_plan(gw, cfg, default_xau_spec(), gw.ticks["XAUUSD"], Side.BUY, 3699.0, lvls, 10000.0, 25.0, now_u)

    # Posición ajena (NanoMachineGun magic 26012034)
    gw.positions.append(SimpleNamespace(ticket=999, identifier=999, symbol="XAUUSD", magic=26012034, type=0, volume=0.05, price_open=3700.0, price_current=3705.0, sl=3690.0, tp=3720.0, profit=25.0, swap=0.0, time=now_u, comment="NMG"))

    def simulate_uncertain(fake_gw, req):
        fake_gw.order_send_real = FakeMT5Gateway.order_send.__get__(fake_gw, FakeMT5Gateway)
        fake_gw.order_send_real(req)
        return None  # simula timeout / respuesta incierta

    gw.next_order_send_override = simulate_uncertain
    ok_u, msg_u, pid_u = exec_mgr.execute_trade_plan("GOLD_LIQUIDITY_TREND", "SU", plan, default_xau_spec(), "NUEVA_YORK", "test", {}, 10000.0, now_u)
    assert ok_u is True and pid_u is not None
    # Intento duplicado sobre mismo setup es bloqueado
    ok_dup, _, _ = exec_mgr.execute_trade_plan("GOLD_LIQUIDITY_TREND", "SU", plan, default_xau_spec(), "NUEVA_YORK", "test", {}, 10000.0, now_u)
    assert ok_dup is False

    # 3) Fill parcial
    gw.partial_fill_ratio = 0.5
    ok_p, _, pid_p = exec_mgr.execute_trade_plan("GOLD_LIQUIDITY_FREE", "SP", plan, default_xau_spec(), "NUEVA_YORK", "test", {}, 10000.0, now_u)
    assert ok_p is True
    pos_p = next(x for x in gw.positions if x.identifier == pid_p)
    assert pos_p.volume < plan.volume

    # 4) Cierre semanal anticipado (Black Friday 2026-11-27: NAS100 cierra 13:15 NY, XAUUSD 14:45 NY)
    bf_nas = int(datetime(2026, 11, 27, 13, 2, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    wc_nas = resolve_effective_weekly_close(cfg, "NAS100", default_nas_spec(), bf_nas)
    wc_xau = resolve_effective_weekly_close(cfg, "XAUUSD", default_xau_spec(), bf_nas)
    assert wc_nas.force_close_active is True
    assert wc_xau.force_close_active is False  # XAUUSD cierra 1h30 después!

    # 5) Cierre semanal fallido genera alerta crítica y no marca cerrada la posición; cierre total respeta posición ajena
    gw.next_close_fail = True
    ok_cf, _ = exec_mgr.close_position_verified(pid_u, CloseReason.WEEKLY_CLOSE, now_u, max_retries=2)
    assert ok_cf is False
    crit = db.query_all("SELECT * FROM audit_events WHERE category='CLOSE_FAILED' AND level='CRITICAL'")
    assert len(crit) >= 1

    gw.next_close_fail = False
    res_all = exec_mgr.close_all_nanoliquidity_positions(CloseReason.WEEKLY_CLOSE, now_u)
    assert all(r["closed"] for r in res_all)
    # La posición ajena (999) permanece intacta!
    assert len(gw.positions) == 1 and gw.positions[0].identifier == 999
