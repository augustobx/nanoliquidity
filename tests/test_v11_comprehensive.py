"""Pruebas exhaustivas de regresión y validación integral para NanoLiquidity V1.1."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from nanoliquidity.accounting import AccountingService
from nanoliquidity.backtest import BacktestRunConfig, BacktestRunner, BacktestStore, load_backtest_report
from nanoliquidity.chart_export import build_visual_audit_zip
from nanoliquidity.clock import VirtualClock
from nanoliquidity.dashboard_api import create_app, hash_password
from nanoliquidity.db import Database
from nanoliquidity.execution import ExecutionManager
from nanoliquidity.history_downloader import HistoryWarehouse
from nanoliquidity.liquidity import classify_h1_structure
from nanoliquidity.models import ENGINE_VERSION, LevelStatus, LiquidityLevel, QuoteTick, RejectionCode, SetupState, Side
from nanoliquidity.risk import RiskBudgetManager, evaluate_trade_plan
from nanoliquidity.strategy_liquidity import LiquidityHunterEngine
from nanoliquidity.strategy_orb import NasdaqORBEngine
from nanoliquidity.time_utils import TZ_NY, UTC
from nanoliquidity.virtual_broker import VirtualBrokerConfig, VirtualBrokerGateway
from tests.conftest import default_nas_spec, default_xau_spec, make_bar


def test_virtual_broker_causality_ms_latency_pending_checkpoint_and_subminute_excursions():
    """Verifica causalidad en ms, cola de latencia, checkpoint con pendiente en tránsito y hitos MFE/MAE sub-minuto."""
    t0 = int(datetime(2026, 12, 3, 14, 0, tzinfo=UTC).timestamp())
    clock = VirtualClock(float(t0))
    specs = {"XAUUSD": default_xau_spec()}

    # Ticks:
    # t0 + 0.100s -> ANTES del fill (no debe tocar SL ni MAE!)
    # t0 + 0.400s -> momento exacto de fill (broker_arrival_time_msc), Ask=3700.20, Bid=3700.00
    # t0 + 0.400s (mismo ms) -> nunca debe disparar SL
    # t0 + 5.0s -> cae brevemente a -0.5R (MAE real)
    # t0 + 15.0s -> sube a +1.0R
    # t0 + 25.0s -> sube a +2.5R
    # t0 + 40.0s -> toca TP exacto (+4.0R neto) dentro del mismo minuto!
    ticks_xau = {
        "time_msc": np.array(
            [
                t0 * 1000,
                t0 * 1000 + 100,   # spike adverso pre-fill (Bid=3680) -> DEBE IGNORARSE
                t0 * 1000 + 400,   # tick exacto de llegada al broker (3700.00 / 3700.20)
                t0 * 1000 + 5000,  # drawdown MAE (-3 USD)
                t0 * 1000 + 15000, # sube a 3707.0
                t0 * 1000 + 25000, # sube a 3716.0
                t0 * 1000 + 40000, # toca TP = 3726.0 dentro de 40 segundos (<1 min)
            ],
            dtype=np.int64,
        ),
        "bid": np.array([3700.00, 3680.00, 3700.00, 3697.50, 3707.00, 3716.00, 3726.00], dtype=np.float64),
        "ask": np.array([3700.20, 3680.20, 3700.20, 3697.70, 3707.20, 3716.20, 3726.20], dtype=np.float64),
    }

    vb = VirtualBrokerGateway(
        clock=clock,
        specs=specs,
        bars_by_sym_tf={("XAUUSD", "M1"): [make_bar("XAUUSD", "M1", t0 - 60, 3700.0, 3701.0, 3699.5, 3700.0)]},
        ticks_by_sym={"XAUUSD": ticks_xau},
        vb_cfg=VirtualBrokerConfig(latency_ms=400, extra_slippage_ticks=0, commission_round_trip_per_lot={"XAUUSD": 7.34, "NAS100": 0.0}),
    )

    res = vb.order_send(
        {
            "action": 1,
            "symbol": "XAUUSD",
            "volume": 0.04,
            "type": 0,
            "price": 3700.20,
            "sl": 3694.20,
            "tp": 3725.00,
            "magic": 26120101,
            "risk_usd": 24.30,
        }
    )
    assert res.retcode == 10008 and res.pending is True
    assert len(vb.positions) == 0

    # Avanzar solo 200ms (atraviesa el spike pre-fill de t0+100ms): NO debe llenarse ni perder!
    vb.advance_to(t0 + 0.200)
    assert len(vb.positions) == 0 and len(vb.pending_orders) == 1

    # Guardar y restaurar checkpoint con orden pendiente en tránsito
    saved_state = vb.export_state()
    clock_r = VirtualClock(t0 + 0.200)
    vb2 = VirtualBrokerGateway(clock_r, specs, {("XAUUSD", "M1"): []}, {"XAUUSD": ticks_xau}, vb_cfg=vb.vb_cfg)
    vb2.restore_state(saved_state)
    assert len(vb2.pending_orders) == 1

    # Avanzar a t0 + 0.400s -> la orden se llena usando exactamente Bid/Ask de t0+400ms
    vb2.advance_to(t0 + 0.400)
    assert len(vb2.pending_orders) == 0
    assert len(vb2.positions) == 1
    pos = vb2.positions[0]
    assert pos.fill_time_msc == t0 * 1000 + 400
    assert pos.sl_tp_active_from_msc == t0 * 1000 + 400
    assert pos.price_open == 3700.20

    # Avanzar hasta t0 + 60s -> cierra por TP a los 40s con MFE/MAE exactos (NO MFE=0!)
    vb2.advance_to(float(t0 + 60))
    assert len(vb2.positions) == 0
    exc = vb2.get_position_excursion(int(pos.identifier))
    assert exc is not None
    assert exc["coverage"] == "VERIFICADA_TICK"
    assert exc["mfe_usd"] > 90.0
    assert exc["mae_usd"] < 0.0 and exc["mae_usd"] > -20.0  # Jamás vio el spike 3680 pre-fill!
    assert "0.5R" in exc["milestones"] and "1.0R" in exc["milestones"] and "2.0R" in exc["milestones"] and "4.0R" in exc["milestones"]


def test_fixed_4r_tp_swaps_and_post_fill_tp_adjustment_within_liquidity(temp_env):
    """Verifica TP fijo 4R neto, descuento de swaps configurados y ajuste TP post-fill sin ampliar SL."""
    _, _, cfg, gw = temp_env
    cfg["execution"]["predictable_swap_days"] = 1
    db = Database(cfg["db_path"])
    budget_mgr = RiskBudgetManager(db, cfg)
    exec_mgr = ExecutionManager(gw, db, cfg, budget_mgr)

    now_u = int(datetime(2026, 12, 4, 12, 0, tzinfo=UTC).timestamp())
    gw.now_utc = now_u
    spec = default_xau_spec()
    # Swap negativo verificable en el spec
    spec = spec.__class__(**{**spec.__dict__, "swap_long": -12.0, "swap_mode": 1})
    gw.specs_override = {"XAUUSD": spec} if hasattr(gw, "specs_override") else None

    lvls = [LiquidityLevel("FAR_PDH", "XAUUSD", "PDH", "HIGH", 3800.0, now_u - 3600, now_u - 3600, "PREV", "2026-12-03")]
    q = QuoteTick("XAUUSD", now_u, now_u * 1000, 3704.9, 3705.0)
    gw.ticks["XAUUSD"] = q

    plan = evaluate_trade_plan(gw, cfg, spec, q, Side.BUY, 3699.0, lvls, 10000.0, 20.0, now_u)
    assert plan.approved is True
    assert plan.tp_method == "FIXED_4R"
    assert 4.0 <= plan.expected_rr <= 4.15  # Estrictamente ~4R neto, nunca 15R hacia 3800
    assert plan.available_liquidity_rr > 12.0
    assert plan.swap_is_estimate is True and plan.estimated_swap_usd > 0

    # Slippage adverso moderado (+0.15 USD): el RR cae por debajo de 4.0R respecto al TP inicial,
    # mantiene riesgo <= USD 25.00 y HAY espacio hasta 3800!
    # Debe ajustar TP dentro de la liquidez validada para preservar 4.0R neto SIN mover SL.
    gw.fill_slippage_delta = 0.15
    ok, msg, pid = exec_mgr.execute_trade_plan("GOLD_LIQUIDITY_TREND", "S_ADJ", plan, spec, "NUEVA_YORK", "test adj", {}, 10000.0, now_u)
    assert ok is True and pid is not None
    pos_row = db.query_one("SELECT * FROM positions WHERE position_id=?", (pid,))
    assert pos_row is not None and pos_row["post_fill_adjusted"] == 1
    assert pos_row["sl_current"] == plan.sl_price  # SL inamovible!
    assert pos_row["tp_current"] > plan.tp_price and pos_row["tp_current"] < 3800.0
    assert pos_row["fill_rr"] >= 4.0

    # Slippage adverso severo (+2.50 USD): excede riesgo USD 25 -> cierre correctivo obligatorio sin ampliar SL
    gw.fill_slippage_delta = 2.50
    ok_breach, msg_breach, _ = exec_mgr.execute_trade_plan("GOLD_LIQUIDITY_FREE", "S_BREACH", plan, spec, "NUEVA_YORK", "test risk breach", {}, 10000.0, now_u + 10)
    assert ok_breach is False and "riesgo post-fill" in msg_breach.lower()


def test_gold_v11_rejects_retroactive_m1_pivot_already_broken_before_reclaim(temp_env):
    """Un pivote M1 ya roto ANTES del reclaim M5 no puede usarse retroactivamente para confirmar."""
    _, _, cfg, _ = temp_env
    eng = LiquidityHunterEngine(cfg)
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    lvls = [LiquidityLevel("L_RET", "XAUUSD", "ASIA_LOW", "LOW", 3700.0, t_base - 3600, t_base - 3600, "ASIA", "2026-12-04")]
    h1_t0 = t_base - 20 * 3600
    h1_bars = [make_bar("XAUUSD", "H1", h1_t0 + i * 3600, 3700 + i, 3705 + i, 3699 + i, 3704 + i) for i in range(18)]

    m5 = [make_bar("XAUUSD", "M5", t_base + i * 300, 3701.0, 3702.0, 3700.5, 3701.2) for i in range(5)]
    eng.process_closed_bars(m5, [], h1_bars, lvls, 0.01, m5[-1].close_time)

    # Vela 5 barre debajo de 3700 y recupera al cierre (reclaim_bar.close_time = t_base + 6*300)
    b_sw = make_bar("XAUUSD", "M5", t_base + 5 * 300, 3701.0, 3704.0, 3698.5, 3703.5)
    m5.append(b_sw)

    # Dentro de b_sw (antes de b_sw.close_time), M1 hace un pico bajo en 3701.0 y lo rompe a 3703.5 ANTES del cierre M5!
    # Luego pasan 15 min sin formar otro pivote M1 válido posterior.
    m1 = [
        make_bar("XAUUSD", "M1", b_sw.open_time + 0 * 60, 3701.0, 3701.1, 3698.5, 3699.2),
        make_bar("XAUUSD", "M1", b_sw.open_time + 1 * 60, 3699.2, 3701.2, 3699.0, 3700.5),
        make_bar("XAUUSD", "M1", b_sw.open_time + 2 * 60, 3700.5, 3700.8, 3699.8, 3700.2),
        make_bar("XAUUSD", "M1", b_sw.open_time + 3 * 60, 3700.2, 3700.4, 3699.9, 3700.1),
        make_bar("XAUUSD", "M1", b_sw.open_time + 4 * 60, 3700.1, 3704.0, 3700.0, 3703.5),  # Ya rompió 3701.2 ANTES de reclaim M5 close!
        make_bar("XAUUSD", "M1", b_sw.close_time + 60, 3703.5, 3703.8, 3703.1, 3703.6),
    ]
    sigs, _, _ = eng.process_closed_bars(m5, m1, h1_bars, lvls, 0.01, m1[-1].close_time)
    assert sigs == []  # No debe entrar retroactivamente por la ruptura ocurrida en +4m!


def test_nasdaq_orb_v11_full_retest_structural_sl_audit_and_level_lifecycle(temp_env):
    """Verifica NAS100 V1.1: retesteo completo multi-vela, SL estructural auditado con pivote M5 y ciclo de vida de niveles."""
    _, _, cfg, _ = temp_env
    eng = NasdaqORBEngine(cfg)
    ny_or = int(datetime(2026, 12, 3, 9, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())

    # Crear pivote M5 2+2 en 21005.0 (LOW) dentro del Opening Range 09:30..09:45 (3 velas M5) + contexto previo 09:20..09:30
    m5 = [
        make_bar("NAS100", "M5", ny_or - 2 * 300, 21018.0, 21024.0, 21012.0, 21016.0),
        make_bar("NAS100", "M5", ny_or - 1 * 300, 21016.0, 21022.0, 21010.0, 21015.0),
        make_bar("NAS100", "M5", ny_or + 0 * 300, 21015.0, 21026.0, 21005.0, 21020.0),  # Swing Low M5 2+2 = 21005.0 (< M1 retest!)
        make_bar("NAS100", "M5", ny_or + 1 * 300, 21020.0, 21030.0, 21014.0, 21022.0),
        make_bar("NAS100", "M5", ny_or + 2 * 300, 21022.0, 21028.0, 21018.0, 21025.0),  # Fin OR 09:45 (ORH=21030.0, ORL=21005.0)
    ]
    # OR 09:30..09:45 completo: highs up to 21030.0, lows down to 21005.0
    m1 = [make_bar("NAS100", "M1", ny_or + i * 60, 21015.0, 21030.0 if i == 1 else 21022.0, 21005.0 if i == 10 else 21012.0, 21020.0) for i in range(15)]

    lvl_far = LiquidityLevel("N_PDH", "NAS100", "PDH", "HIGH", 21300.0, ny_or - 3600, ny_or - 3600, "PREV", "2026-12-02")
    lvl_touched = LiquidityLevel("N_ONH", "NAS100", "OVERNIGHT_HIGH", "HIGH", 21042.0, ny_or, ny_or, "OVERNIGHT", "2026-12-03")
    lvls = [lvl_touched, lvl_far]

    # Rompimiento M5 en 09:45-09:50 (m5 bar cierra > 21030 y consume lvl_touched=21042!)
    bo = make_bar("NAS100", "M5", ny_or + 15 * 60, 21025.0, 21046.0, 21024.0, 21044.0)
    m5.append(bo)
    # Necesitamos otra barra M5 para confirmar pivote si hubiera sido posterior, aquí el pivote 21005 (bar 2) ya confirmó en bar 4 (09:50..09:55 close)!
    bo2 = make_bar("NAS100", "M5", ny_or + 20 * 60, 21044.0, 21045.0, 21031.0, 21036.0)
    m5.append(bo2)

    eng.process_closed_bars(m5[:-1], m1, lvls, 0.01, bo.close_time)
    assert lvl_touched.status == LevelStatus.CONSUMED  # Consumido por M5 close >= 21042!

    # Secuencia multi-vela de retesteo M1 (toca 21029.0 luego cierra alcista 21035.0 sobre ORH=21030.0)
    m1.extend([
        make_bar("NAS100", "M1", bo.close_time + 0 * 60, 21044.0, 21044.5, 21032.0, 21033.0),
        make_bar("NAS100", "M1", bo.close_time + 1 * 60, 21033.0, 21034.0, 21028.0, 21029.5),  # Retest toca y hace extremo 21028.0
        make_bar("NAS100", "M1", bo.close_time + 2 * 60, 21029.5, 21036.0, 21029.0, 21035.0),  # Gatillo alcista sobre ORH=21030
    ])
    or_state, sigs, _ = eng.process_closed_bars(m5, m1, lvls, 0.01, bo.close_time + 300)
    assert len(sigs) == 1
    sig = sigs[0]
    assert sig.retest_extreme == 21028.0
    # V1.2: pivote M5 21005.0 previo al breakout es excluido obligatoriamente (PRE_BREAKOUT_REJECTED)
    assert sig.structural_pivot_used is None
    assert sig.sl_before_margin == 21028.0
    assert any(c["price"] == 21005.0 and c["reason"] == "PRE_BREAKOUT_REJECTED" for c in sig.sl_audit["candidate_pivots_evaluated"])
    assert sig.sl_audit["sl_distance_pts"] == pytest.approx(21035.0 - sig.sl_price, abs=1e-4)


def test_funnel_excursion_audit_versioning_and_visual_audit_zip(temp_env):
    """Verifica embudo estratégico, tabla 0.5R..4R, convivencia V1.0/V1.1, endpoints API y ZIP completo sin secretos."""
    tmp_path, cfg_path, cfg, gw = temp_env
    wh = HistoryWarehouse(cfg_path.parent / "data" / "history")
    store = BacktestStore(cfg_path.parent / "data" / "backtests")

    # 1) Simular corrida legacy V1.0 existente sin campos V1.1 -> debe leer como 1.0.0 sin modificarse
    legacy_dir = store.root / "bt_legacy_v10"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_db = Database(legacy_dir / "run.sqlite3")
    with legacy_db.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO positions(position_id, ticket, modality, magic, symbol, direction, volume, open_time_utc, close_time_utc, requested_entry, entry_price, exit_price, sl_initial, tp_initial, sl_current, tp_current, expected_rr, fill_rr, risk_usd, net_pnl, status, close_reason, duration_seconds, updated_utc)
            VALUES (5001, 5001, 'NASDAQ_OPENING_RANGE', 26120103, 'NAS100', 'BUY', 0.2, 1796000000, 1796000600, 25000, 25000, 24970, 24970, 25200, 24970, 25200, 7.82, 7.82, 25.0, -25.0, 'CLOSED', 'SL', 600, '2026-12-01T15:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO signals(
                signal_id, ts_utc, setup_id, modality, symbol, direction, accepted, decision_reason,
                rejected_only_by_h1, shared_key, entry_est, sl_price, tp_price, expected_rr, risk_usd,
                session_name, payload_json, tp_method, available_liquidity_rr, engine_version
            ) VALUES(
                's_old', '2026-12-01T14:55:00Z', 'setup_old', 'NASDAQ_OPENING_RANGE', 'NAS100', 'BUY', 0,
                'RR neto insuficiente (3.10R < 4.00R)', 0, 'k1', 25000, 24970, 25100, 3.1, 25.0,
                'NY', '{}', 'FIXED_4R', NULL, '1.0.0'
            )
            """
        )
    legacy_report = {
        "summary": {"run_id": "bt_legacy_v10", "closed_count": 1, "net_usd": -25.0},
        "config": {"start_utc": 1796000000, "end_utc": 1796003600},
        "trades": legacy_db.query_all("SELECT * FROM positions"),
    }
    (legacy_dir / "report.json").write_text(json.dumps(legacy_report), encoding="utf-8")
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO backtest_runs(run_id, status, phase, created_utc, updated_utc, start_utc, end_utc, warmup_start_utc, config_json, code_manifest_json, metrics_json, db_path, report_path) VALUES('bt_legacy_v10', 'COMPLETED', 'COMPLETADO', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 1796000000, 1796003600, 1795900000, '{}', '{}', ?, ?, ?)",
            (json.dumps(legacy_report["summary"]), str(legacy_dir / "run.sqlite3"), str(legacy_dir / "report.json")),
        )
    legacy_db.close()

    loaded_legacy = load_backtest_report(store, "bt_legacy_v10")
    assert loaded_legacy["engine_version"] == "1.0.0"
    assert loaded_legacy["funnel"]["events_funnel"]["signals_rejected"] == 1
    assert loaded_legacy["funnel"]["rejection_breakdown"][0]["rejection_code"] == "RR_BELOW_4"
    assert loaded_legacy["excursion_audit"]["verified_sample_count"] == 0

    # 2) Probar endpoints FastAPI + auth + ZIP de auditoría visual V1.1
    live_db = Database(cfg["db_path"])
    with live_db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO auth_users VALUES('operador', ?, 'OWNER', '2026-12-06T00:00:00Z', '2026-12-06T00:00:00Z')",
            (hash_password("NanoV11Audit!"),),
        )
    app = create_app(cfg_path, gw_factory=lambda: gw)
    client = TestClient(app)
    login = client.post("/api/auth/login", json={"username": "operador", "password": "NanoV11Audit!"})
    assert login.status_code == 200

    ov = client.get("/api/overview").json()
    assert ov["engine_version"] == ENGINE_VERSION == "1.3.1"

    runs = client.get("/api/backtest/runs").json()["runs"]
    assert any(r["run_id"] == "bt_legacy_v10" and r["engine_version"] == "1.0.0" for r in runs)

    f_resp = client.get("/api/backtest/runs/bt_legacy_v10/funnel?rejection_code=RR_BELOW_4")
    assert f_resp.status_code == 200 and f_resp.json()["events_funnel"]["signals_rejected"] == 1

    e_resp = client.get("/api/backtest/runs/bt_legacy_v10/excursions")
    assert e_resp.status_code == 200 and len(e_resp.json()["milestones"]) == 8

    # Verificar ZIP de auditoría visual completo sin credenciales
    _, zip_raw = build_visual_audit_zip(wh, store, "bt_legacy_v10")
    with zipfile.ZipFile(io.BytesIO(zip_raw)) as zf:
        names = set(zf.namelist())
        for req_name in (
            "operaciones.csv",
            "deals.csv",
            "setups.json",
            "senales_y_decisiones.json",
            "embudo_estrategico.json",
            "rechazos_y_motivos.json",
            "auditoria_excursiones.json",
            "resumen_estadistico.json",
            "configuracion.json",
            "metadatos_auditoria.json",
        ):
            assert req_name in names
        meta_txt = zf.read("metadatos_auditoria.json").decode("utf-8")
        assert "NanoV11Audit!" not in meta_txt and "pbkdf2_sha256" not in meta_txt
